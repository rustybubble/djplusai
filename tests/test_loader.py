from __future__ import annotations

from djplusai.backends.sim import SimBackend
from djplusai.library import Track
from djplusai.loader import LibrarySearchLoader, search_query

WANTED = Track(1, "Drake & Future", "Life Is Good", duration=237.0, bpm=142.0)
REMIX = Track(2, "Drake & Future", "Life Is Good (Remix)", duration=250.0, bpm=142.0)


class FakeTypist:
    def __init__(self) -> None:
        self.typed: list[str] = []
        self.activated = 0

    async def activate(self) -> None:
        self.activated += 1

    async def replace_text(self, text: str) -> None:
        self.typed.append(text)


class LibraryUI(SimBackend):
    """Simulated Mixxx library view: a result list, a selection cursor and LoadSelectedTrack."""

    def __init__(self, results: list[Track]) -> None:
        super().__init__()
        self.results = results
        self.row = -1
        self.focus_log: list[float] = []

    def _set(self, group, key, v, log=True):
        if group == "[Library]" and key == "focused_widget":
            self.focus_log.append(v)
        elif group == "[Library]" and key == "MoveDown" and v > 0:
            self.row = (self.row + 1) % len(self.results)
        elif key == "LoadSelectedTrack" and v > 0:
            deck = self.decks[int(group[-2])]
            deck.track, deck.pos = self.results[self.row], 0.0
        else:
            super()._set(group, key, v, log)


def test_search_query_is_precise():
    assert search_query(Track(1, 'A "B"', "C")) == 'title:"C" artist:"A  B"'


async def test_loader_steps_past_wrong_results_and_verifies():
    ui = LibraryUI([REMIX, WANTED])
    typist = FakeTypist()
    res = await LibrarySearchLoader(ui, typist).load(1, WANTED)
    assert res.ok and res.verified, res
    assert typist.activated == 1 and typist.typed == ['title:"Life Is Good" artist:"Drake & Future"']
    assert ui.focus_log == [1, 3]  # search box, then the track table
    assert ui.decks[1].track is WANTED


async def test_loader_refuses_playing_deck():
    ui = LibraryUI([WANTED])
    await ui.load_track(1, REMIX)
    await ui.set("[Channel1]", "play", 1)
    res = await LibrarySearchLoader(ui, FakeTypist()).load(1, WANTED)
    assert not res.ok and "playing" in res.message


async def test_loader_gives_up_when_track_never_appears():
    ui = LibraryUI([REMIX])
    res = await LibrarySearchLoader(ui, FakeTypist(), max_candidates=2).load(2, WANTED)
    assert not res.ok


# ------------------------------------------------------------ index loader
from djplusai.library import Library  # noqa: E402
from djplusai.loader import SORT_DATE_ADDED, LibraryIndexLoader, identify, library_order  # noqa: E402

LIB = [
    Track(10, "Avicii", "Levels", duration=198.4, bpm=126.0, added="2026-09-26T01:54:48.595Z"),
    Track(3, "Alesso", "Heroes", duration=213.4, bpm=127.0, added="2026-09-26T01:54:48.583Z"),
    Track(7, "Travis Scott", "Nightcrawler", duration=321.6, bpm=124.0, added="2026-09-29T00:25:30.804Z"),
    Track(1, "", "I Took A Pill In Ibiza", duration=195.0, bpm=102.0, added="2026-08-27T20:17:05.361Z"),
    Track(8, "Drake", "Hotline Bling", duration=267.4, bpm=135.0, added="2026-09-29T00:37:09.085Z"),
]


class TrackTable(SimBackend):
    """Simulated Mixxx Tracks view driven only by controls: search, sort, SelectTrackKnob, load."""

    def __init__(self, tracks: list[Track], selected: int | None = None, search: str = "", meta: bool = True) -> None:
        super().__init__()
        self.tracks = tracks
        self.search = search
        self.sort = (2, 1)  # Title, descending: not the order we need
        self.selected = selected
        self.meta = meta
        self.knob_moves: list[float] = []

    def rows(self) -> list[Track]:
        rows = [t for t in self.tracks if self.search.lower() in t.title.lower()]
        col, order = self.sort
        key = (lambda t: (t.added, t.id)) if col == SORT_DATE_ADDED else (lambda t: t.title)
        return sorted(rows, key=key, reverse=bool(order))

    def _get(self, group, key):
        if group == "[Library]" and key == "sort_column":
            return float(self.sort[0])
        if group == "[Library]" and key == "sort_order":
            return float(self.sort[1])
        return super()._get(group, key)

    def _set(self, group, key, v, log=True):
        n = len(self.rows())
        if group == "[Library]" and key == "clear_search" and v > 0:
            self.search = ""
        elif group == "[Library]" and key == "sort_column":
            self.sort = (int(v), self.sort[1])
        elif group == "[Library]" and key == "sort_order":
            self.sort = (self.sort[0], int(v))
        elif group == "[Playlist]" and key == "SelectTrackKnob":
            self.knob_moves.append(v)
            steps = int(v)
            if self.selected is None:  # like WTrackTableView::moveSelection
                self.selected = 0 if steps > 0 else n - 1
                steps -= 1 if steps > 0 else -1
            self.selected = (self.selected + steps) % n
        elif key == "LoadSelectedTrack" and v > 0:
            deck = self.decks[int(group[-2])]
            deck.track, deck.pos = self.rows()[self.selected], 0.0
        else:
            super()._set(group, key, v, log)

    def _deck_state(self, d):
        st = super()._deck_state(d)
        if not self.meta:
            st["meta"] = {"artist": "", "title": ""}
        return st


def test_library_order_is_date_added_then_id():
    assert [t.id for t in library_order(LIB)] == [1, 3, 10, 7, 8]


def test_identify_by_title_then_by_duration_and_bpm():
    order = library_order(LIB)
    assert identify("Levels", "Avicii", 0, 0, order) == 2
    assert identify("", "", 267.3, 135.0, order) == 4
    assert identify("", "", 0, 0, order) is None


async def test_index_loader_loads_without_touching_the_keyboard():
    ui = TrackTable(LIB, search="love")
    loader = LibraryIndexLoader(ui, Library(LIB))
    res = await loader.load(1, LIB[0])
    assert res.ok and res.verified, res
    assert ui.search == "" and ui.sort == (SORT_DATE_ADDED, 0)
    assert ui.decks[1].track.id == 10 and ui.knob_moves == [3]
    res = await loader.load(2, LIB[3])  # remembers the selection: two rows back to the oldest
    assert res.ok and ui.decks[2].track.id == 1 and ui.knob_moves[-1] == -2


async def test_index_loader_corrects_an_unknown_starting_selection():
    ui = TrackTable(LIB, selected=1, meta=False)  # verify by duration/BPM only
    ui.sort = (SORT_DATE_ADDED, 0)  # already sorted, so the old selection survives
    res = await LibraryIndexLoader(ui, Library(LIB)).load(1, LIB[4])
    assert res.ok and res.verified, res
    assert ui.decks[1].track.id == 8 and len(ui.knob_moves) == 2


async def test_index_loader_refuses_playing_deck_and_unknown_tracks():
    ui = TrackTable(LIB)
    await ui.load_track(1, LIB[1])
    await ui.set("[Channel1]", "play", 1)
    res = await LibraryIndexLoader(ui, Library(LIB)).load(1, LIB[0])
    assert not res.ok and "playing" in res.message
    res = await LibraryIndexLoader(ui, Library(LIB)).load(2, Track(99, "X", "Not Scanned"))
    assert not res.ok and "rescan" in res.message
