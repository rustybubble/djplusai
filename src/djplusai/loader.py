"""Loading a specific library track into a Mixxx deck.

Stock Mixxx has no control for "load file X into deck N" - controllers can only
load the track *selected in the library view*. There are two loaders:

``LibraryIndexLoader`` (the default) never touches the keyboard or window focus.
It clears the search, sorts the Tracks view by Date Added (an order djplusai can
rebuild from Mixxx's database), moves the selection to the track's row with
``[Playlist],SelectTrackKnob`` and presses ``[ChannelN],LoadSelectedTrack``. All of
these controls work while Mixxx is in the background.

``LibrarySearchLoader`` is the older approach:

1. focus Mixxx's library search box (``[Library],focused_widget = 1``, via MIDI),
2. type a precise search query with OS-level keystrokes (xdotool / osascript /
   pynput),
3. focus the track table, select the first result and press
   ``[ChannelN],LoadSelectedTrack``,
4. verify the loaded track (title/artist from ``engine.getPlayer`` on newer Mixxx,
   otherwise duration and BPM) and step through further results if needed.
"""

from __future__ import annotations

import asyncio
import logging
import shutil
import subprocess
import sys

from .backends.base import Backend, LoadResult, deck_group
from .library import Library, Track, normalize

log = logging.getLogger(__name__)

FOCUS_SEARCH = 1
FOCUS_TRACKS = 3
SORT_DATE_ADDED = 17  # TrackModel::SortColumnId::DateTimeAdded


def library_order(tracks: list[Track]) -> list[Track]:
    """Tracks in the order of Mixxx's Tracks view sorted by Date Added, oldest first."""
    return sorted(tracks, key=lambda t: (t.added, t.id))


def identify(deck_title: str, deck_artist: str, duration: float, file_bpm: float, order: list[Track],
             near: int | None = None) -> int | None:
    """The row in ``order`` of the track a deck reports, or None when it can't be told apart."""
    if deck_title:
        title = normalize(deck_title)
        rows = [i for i, t in enumerate(order) if normalize(t.title) == title]
        if len(rows) > 1 and deck_artist:
            artist = normalize(deck_artist)
            rows = [i for i in rows if normalize(order[i].artist) == artist] or rows
    elif duration > 0:
        rows = [
            i for i, t in enumerate(order)
            if t.duration and abs(t.duration - duration) < 1.0
            and (not t.bpm or not file_bpm or abs(t.bpm - file_bpm) < 0.5)
        ]
    else:
        return None
    if len(rows) == 1:
        return rows[0]
    if rows and near is not None:
        return min(rows, key=lambda i: abs(i - near))
    return None


class LibraryIndexLoader:
    """Loads a track by its row in the Date Added order, without keystrokes or focus changes.

    Mixxx doesn't report which row is selected, so each load is checked: if the deck got a
    different track, that track's row tells us where the selection really is and the next
    attempt corrects for it.
    """

    def __init__(self, backend: Backend, library: Library, max_attempts: int = 3) -> None:
        self.backend = backend
        self.library = library
        self.max_attempts = max_attempts
        self._row: int | None = None  # selected row after our last load, if known
        self._shown: set[int] = set()  # track ids the table held the last time we refreshed it

    async def _prepare(self, ids: set[int]) -> None:
        b = self.backend
        await b.press("[Library]", "clear_search")
        if round(await b.get("[Library]", "sort_column")) != SORT_DATE_ADDED:
            await b.set("[Library]", "sort_column", SORT_DATE_ADDED)
            self._row = None
        elif ids != self._shown:
            # Tracks were added (e.g. a download): re-sorting makes Mixxx re-query the table.
            await b.set("[Library]", "sort_order", 1)
            await b.sleep(0.2)
            self._row = None
        if await b.get("[Library]", "sort_order") != 0:
            await b.set("[Library]", "sort_order", 0)
            self._row = None
        self._shown = ids
        await b.sleep(0.3)  # let the table re-query

    async def load(self, deck: int, track: Track) -> LoadResult:
        b = self.backend
        g = deck_group(deck)
        if await b.get(g, "play") > 0.5:
            return LoadResult(False, deck, track, f"deck {deck} is playing; pause it or pick another deck")
        order = library_order(self.library.all())
        target = next((i for i, t in enumerate(order) if t.id == track.id), None)
        if target is None:
            return LoadResult(False, deck, track, "track is not in Mixxx's library; rescan the library in Mixxx")
        await self._prepare({t.id for t in order})
        for _ in range(self.max_attempts):
            delta = target + 1 if self._row is None else target - self._row  # +1: first step selects row 0
            if delta:
                await b.set("[Playlist]", "SelectTrackKnob", delta)
            guess = (target if self._row is None else self._row + delta) % len(order)
            await self._load_selected(deck)
            d = b.state.deck(deck)
            self._row = identify(d.title, d.artist, d.duration, d.v("file_bpm"), order, near=guess)
            if self._row == target:
                d.track = track
                return LoadResult(True, deck, track, "loaded and verified", verified=True)
            if self._row is None:
                break
        self._row = None
        return LoadResult(False, deck, track, "could not select this track in Mixxx's library view")

    async def _load_selected(self, deck: int) -> None:
        b = self.backend
        g = deck_group(deck)
        before = b.state.deck(deck).duration
        await b.press(g, "LoadSelectedTrack")

        async def changed() -> bool:
            dur = await b.get(g, "duration")
            return dur > 0 and abs(dur - before) > 0.01

        await b.wait_until(changed, timeout=3.0, poll=0.1)  # times out when reloading the same track
        await b.sleep(0.3)  # let metadata arrive with the next state push
        await b.refresh()


def search_query(track: Track) -> str:
    """A Mixxx library search that should match exactly this track."""

    def clean(s: str) -> str:
        return s.replace('"', " ").strip()

    parts = []
    if track.title:
        parts.append(f'title:"{clean(track.title)}"')
    if track.artist:
        parts.append(f'artist:"{clean(track.artist)}"')
    return " ".join(parts) or clean(track.display)


class Typist:
    """Types text into Mixxx's focused widget with OS-level keystrokes."""

    def __init__(self, app_name: str = "Mixxx") -> None:
        self.app_name = app_name

    def available(self) -> str | None:
        if sys.platform == "darwin" and shutil.which("osascript"):
            return "osascript"
        if sys.platform.startswith("linux") and shutil.which("xdotool"):
            return "xdotool"
        try:
            import pynput  # noqa: F401  # type: ignore

            return "pynput"
        except ImportError:
            return None

    def _method(self) -> str:
        method = self.available()
        if method is None:
            raise RuntimeError(
                "no keyboard automation available: install xdotool (Linux/X11), "
                "or pip install 'djplusai[keyboard]'"
            )
        return method

    async def activate(self) -> None:
        """Bring the Mixxx window to the front so it receives keystrokes."""
        method = self._method()
        if method == "xdotool":
            cmd = ["xdotool", "search", "--onlyvisible", "--class", self.app_name.lower(), "windowactivate", "--sync"]
        elif method == "osascript":
            cmd = ["osascript", "-e", f'tell application "{self.app_name}" to activate']
        else:
            return  # pynput cannot raise windows; Mixxx must already be in front
        await asyncio.to_thread(subprocess.run, cmd, check=False, capture_output=True, timeout=5)

    async def replace_text(self, text: str) -> None:
        """Select everything in the focused text box and type ``text`` over it."""
        await asyncio.to_thread(getattr(self, f"_type_{self._method()}"), text)

    def _type_xdotool(self, text: str) -> None:
        subprocess.run(["xdotool", "key", "--clearmodifiers", "ctrl+a", "BackSpace"], check=True, timeout=5)
        subprocess.run(["xdotool", "type", "--delay", "4", "--", text], check=True, timeout=30)

    def _type_osascript(self, text: str) -> None:
        escaped = text.replace("\\", "\\\\").replace('"', '\\"')
        script = (
            'tell application "System Events"\n'
            '  keystroke "a" using command down\n'
            "  key code 51\n"
            f'  keystroke "{escaped}"\n'
            "end tell"
        )
        subprocess.run(["osascript", "-e", script], check=True, capture_output=True, timeout=30)

    def _type_pynput(self, text: str) -> None:
        from pynput.keyboard import Controller, Key  # type: ignore

        kb = Controller()
        mod = Key.cmd if sys.platform == "darwin" else Key.ctrl
        with kb.pressed(mod):
            kb.press("a")
            kb.release("a")
        kb.press(Key.backspace)
        kb.release(Key.backspace)
        kb.type(text)


class LibrarySearchLoader:
    def __init__(self, backend: Backend, typist: Typist | None = None, max_candidates: int = 5) -> None:
        self.backend = backend
        self.typist = typist or Typist()
        self.max_candidates = max_candidates

    async def load(self, deck: int, track: Track) -> LoadResult:
        b = self.backend
        g = deck_group(deck)
        if await b.get(g, "play") > 0.5:
            return LoadResult(False, deck, track, f"deck {deck} is playing; pause it or pick another deck")
        try:
            await self.typist.activate()
            await b.set("[Library]", "focused_widget", FOCUS_SEARCH)
            await asyncio.sleep(0.15)
            await self.typist.replace_text(search_query(track))
        except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
            return LoadResult(
                False,
                deck,
                track,
                f"Could not type into Mixxx's search box ({exc}). Load '{track.display}' onto deck {deck} manually.",
            )
        await asyncio.sleep(0.6)  # Mixxx debounces search input
        await b.set("[Library]", "focused_widget", FOCUS_TRACKS)
        await asyncio.sleep(0.1)
        for attempt in range(self.max_candidates):
            await b.press("[Library]", "MoveDown")
            await b.press(g, "LoadSelectedTrack")
            ok, how = await self._verify(deck, track)
            if ok:
                b.state.deck(deck).track = track
                return LoadResult(True, deck, track, f"loaded and verified by {how}", verified=True)
            if attempt == 0 and how == "unverifiable":
                b.state.deck(deck).track = track
                return LoadResult(True, deck, track, "loaded (could not verify metadata)", verified=False)
        return LoadResult(False, deck, track, "the library search did not surface this track")

    async def _verify(self, deck: int, track: Track) -> tuple[bool, str]:
        b = self.backend
        g = deck_group(deck)

        async def loaded() -> bool:
            return await b.get(g, "duration") > 0

        await b.wait_until(loaded, timeout=5.0, poll=0.1)
        await asyncio.sleep(0.3)  # let metadata arrive with the next state push
        await b.refresh()
        d = b.state.deck(deck)
        if d.title:
            same = normalize(d.title) == normalize(track.title) and (
                not track.artist or normalize(track.artist)[:12] in normalize(d.artist) or not d.artist
            )
            return same, "title/artist"
        if track.duration and d.duration:
            close_dur = abs(d.duration - track.duration) < 1.5
            close_bpm = not track.bpm or not d.v("file_bpm") or abs(d.v("file_bpm") - track.bpm) < 0.5
            return close_dur and close_bpm, "duration/bpm"
        return False, "unverifiable"
