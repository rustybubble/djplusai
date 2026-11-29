"""High-level DJ operations on top of a backend. Everything agents do goes through here."""

from __future__ import annotations

import asyncio
import math
from pathlib import Path
from typing import Any
from urllib.parse import quote_plus

from . import effects, music
from .backends.base import Backend, MixxxError, deck_group, eq_group, quick_effect_group
from .library import Library, Track, normalize
from .loader import identify
from .lyrics import LyricHit, LyricsProvider, find_phrase, refine_with_whisper

EQ_BANDS = {"low": 1, "mid": 2, "high": 3}
# Tempo-slider ranges Mixxx offers in its preferences; the smallest one that fits is used.
RATE_RANGES = (0.08, 0.10, 0.16, 0.24, 0.50, 0.90)
MAX_KEY_SHIFT = 3  # semitones, the range of Mixxx's pitch_adjust control
RECORDING_SUFFIXES = {".wav", ".mp3", ".flac", ".ogg", ".opus", ".aiff", ".aif"}


class TrackNotFound(MixxxError):
    """The requested song is not in the user's Mixxx library."""

    def __init__(self, query: str) -> None:
        self.query = query
        super().__init__(
            f"'{query}' is not in your Mixxx library. Add the file to one of Mixxx's library folders, "
            "run Library > Rescan in Mixxx, then call reload_library."
        )

    def where_to_get_it(self) -> dict[str, str]:
        q = quote_plus(self.query)
        return {
            "bandcamp": f"https://bandcamp.com/search?q={q}",
            "beatport": f"https://www.beatport.com/search?q={q}",
            "apple_music": f"https://music.apple.com/us/search?term={q}",
            "amazon_music": f"https://www.amazon.com/s?k={q}&i=digital-music",
            "spotify": f"https://open.spotify.com/search/{quote_plus(self.query).replace('+', '%20')}",
        }


class DJ:
    def __init__(
        self,
        backend: Backend,
        library: Library,
        lyrics: LyricsProvider | None = None,
        use_whisper: bool = False,
    ) -> None:
        self.backend = backend
        self.library = library
        self.lyrics = lyrics or LyricsProvider()
        self.use_whisper = use_whisper
        self.settings_dir: Path | None = None  # Mixxx's settings folder, when driving a real Mixxx

    # ------------------------------------------------------------ Mixxx files
    def visible_effects(self) -> list[str]:
        """Effect ids in Mixxx's effect list order (from the backend, or effects.xml)."""
        listed = getattr(self.backend, "visible_effects", None)
        return list(listed) if listed else effects.visible_effects(self.settings_dir)

    def recordings_dir(self) -> Path | None:
        """Where Mixxx writes recordings ([Recording] Directory in mixxx.cfg)."""
        if self.settings_dir is None:
            return None
        try:
            lines = (self.settings_dir / "mixxx.cfg").read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return None
        section = ""
        for line in lines:
            if line.startswith("["):
                section = line.strip()
            elif section == "[Recording]" and line.startswith("Directory "):
                folder = Path(line[len("Directory "):].strip())
                return folder if folder.is_dir() else None
        return None

    # ------------------------------------------------------------------ utils
    @property
    def num_decks(self) -> int:
        return self.backend.num_decks

    def check_deck(self, deck: int) -> int:
        deck = int(deck)
        if not 1 <= deck <= self.num_decks:
            raise MixxxError(f"deck must be between 1 and {self.num_decks}")
        return deck

    def deck_state(self, deck: int):
        return self.backend.state.deck(self.check_deck(deck))

    def deck_track(self, deck: int) -> Track | None:
        """The library track on ``deck`` - from our own load, or by matching Mixxx's metadata."""
        d = self.deck_state(deck)
        t = d.track
        same_length = t is None or not t.duration or not d.duration or abs(t.duration - d.duration) < 1.5
        if t is not None and same_length and (not d.title or normalize(d.title) == normalize(t.title)):
            return t
        d.track = None  # loaded by hand in Mixxx, or by another djplusai process, since we last looked
        if d.title:
            for t, _score in self.library.search(f"{d.artist} {d.title}", limit=3, min_score=85):
                if normalize(t.title) == normalize(d.title):
                    d.track = t
                    return t
        elif d.duration > 0:
            # Mixxx versions without track metadata for scripts: match on length and BPM.
            tracks = self.library.all()
            row = identify("", "", d.duration, d.v("file_bpm"), tracks)
            if row is not None:
                d.track = tracks[row]
                return d.track
        return None

    def other_deck(self, deck: int) -> int:
        """A sensible partner deck (1<->2, 3<->4)."""
        return {1: 2, 2: 1, 3: 4, 4: 3}.get(deck, 1)

    # ----------------------------------------------------------------- status
    async def status(self) -> dict[str, Any]:
        b = self.backend
        try:
            await b.refresh()
        except MixxxError as exc:
            return {"connected": False, "backend": b.name, "error": str(exc)}
        now = b.now()
        decks = []
        for n in range(1, self.num_decks + 1):
            self.deck_track(n)
            decks.append(b.state.deck(n).summary(now))
        return {
            "connected": b.connected,
            "backend": b.name,
            "decks": decks,
            "master": {k: round(float(v), 3) for k, v in b.state.master.items()},
        }

    # ---------------------------------------------------------------- library
    def find_tracks(self, query: str, limit: int = 8) -> list[dict[str, Any]]:
        return [{**t.brief(), "match": round(s)} for t, s in self.library.search(query, limit=limit)]

    def resolve(self, query: str | None = None, track_id: int | None = None) -> Track:
        if track_id is not None:
            t = self.library.get(int(track_id))
            if t is None:
                raise MixxxError(f"no track with id {track_id}")
            return t
        if not query:
            raise MixxxError("give a search query or a track_id")
        hits = self.library.search(query, limit=3)
        if not hits:
            raise TrackNotFound(query)
        return hits[0][0]

    def reload_library(self) -> int:
        reload = getattr(self.library, "reload", None)
        if reload is not None:
            reload()
        return len(self.library.all())

    async def lyrics_summary(self, track: Track, wait: float = 3.0) -> str:
        """Fetch lyrics (in the background if slow) and say what we have."""
        task = asyncio.ensure_future(self.lyrics.get(track))
        try:
            lyr = await asyncio.wait_for(asyncio.shield(task), wait)
        except asyncio.TimeoutError:
            return "fetching in the background"
        except Exception:
            return "lookup failed"
        if lyr is None:
            return "none found"
        return f"{'time-synced' if lyr.synced else 'unsynced'} ({len(lyr.lines)} lines, {lyr.source})"

    async def load(self, deck: int, query: str | None = None, track_id: int | None = None, play: bool = False) -> dict[str, Any]:
        deck = self.check_deck(deck)
        track = self.resolve(query, track_id)
        result = await self.backend.load_track(deck, track)
        out = result.as_dict()
        if result.ok:
            g = deck_group(deck)
            # Fresh deck: neutral EQ/filter, loops cleared.
            await self.backend.batch(
                [
                    {"op": "set", "g": eq_group(deck), "k": f"parameter{i}", "v": 1.0}
                    for i in (1, 2, 3)
                ]
                + [{"op": "set", "g": quick_effect_group(deck), "k": "super1", "v": 0.5}]
            )
            if play:
                await self.backend.set(g, "play", 1)
            out["lyrics"] = await self.lyrics_summary(track)
            alternatives = [x for x in self.find_tracks(query or track.display, limit=4) if x["id"] != track.id]
            if alternatives:
                out["other_matches"] = alternatives[:3]
        return out

    def suggest_next(self, deck: int, limit: int = 8, genre: str | None = None) -> list[dict[str, Any]]:
        current = self.deck_track(deck)
        if current is None:
            raise MixxxError(f"no known track on deck {deck}")
        ranked = []
        for t in self.library.all():
            if t.id == current.id:
                continue
            if genre and normalize(genre) not in normalize(t.genre):
                continue
            tm = music.tempo_match(current.bpm, t.bpm)
            tempo_score = 0.5 if tm is None else max(0.0, 1.0 - abs(tm.percent) / 10.0)
            key_score = music.key_compatibility(current.key, t.key)
            genre_score = 1.0 if current.genre and normalize(current.genre) == normalize(t.genre) else 0.5
            total = 0.5 * tempo_score + 0.35 * key_score + 0.15 * genre_score
            ranked.append((total, t, tm, key_score))
        ranked.sort(key=lambda x: -x[0])
        return [
            {
                **t.brief(),
                "score": round(total, 3),
                "tempo_change_percent": None if tm is None else round(tm.percent, 1),
                "key_compatibility": ks,
            }
            for total, t, tm, ks in ranked[:limit]
        ]

    # -------------------------------------------------------------- transport
    async def play(self, deck: int) -> None:
        await self.backend.set(deck_group(self.check_deck(deck)), "play", 1)

    async def pause(self, deck: int) -> None:
        await self.backend.set(deck_group(self.check_deck(deck)), "play", 0)

    async def seek(self, deck: int, seconds: float) -> None:
        deck = self.check_deck(deck)
        await self.backend.refresh()
        dur = self.backend.state.deck(deck).duration
        if dur <= 0:
            raise MixxxError(f"no track loaded on deck {deck}")
        await self.backend.set(deck_group(deck), "playposition", max(0.0, min(1.0, seconds / dur)))

    async def seek_to_lyric(self, deck: int, phrase: str, occurrence: int | None = None, pre_roll: float = 0.5) -> dict[str, Any]:
        hit = await self.lyric_hit(deck, phrase, occurrence, only_future=False)
        await self.seek(deck, max(0.0, hit.time - pre_roll))
        return hit.as_dict()

    async def beatjump(self, deck: int, beats: float) -> None:
        await self.backend.set(deck_group(self.check_deck(deck)), "beatjump", beats)

    async def hotcue(self, deck: int, number: int, action: str = "activate") -> None:
        if action not in ("activate", "set", "goto", "gotoandplay", "clear"):
            raise MixxxError("hotcue action must be activate, set, goto, gotoandplay or clear")
        await self.backend.press(deck_group(self.check_deck(deck)), f"hotcue_{int(number)}_{action}")

    # ------------------------------------------------------------------ mixer
    async def set_volume(self, deck: int, level: float, fade_seconds: float = 0.0) -> None:
        await self._set_or_ramp(deck_group(self.check_deck(deck)), "volume", max(0.0, min(1.0, level)), fade_seconds)

    async def set_master_gain(self, gain: float, fade_seconds: float = 0.0) -> None:
        await self._set_or_ramp("[Master]", "gain", max(0.0, min(5.0, gain)), fade_seconds)

    async def set_crossfader(self, position: float, fade_seconds: float = 0.0) -> None:
        await self._set_or_ramp("[Master]", "crossfader", max(-1.0, min(1.0, position)), fade_seconds)

    async def set_eq(self, deck: int, band: str, value: float, fade_seconds: float = 0.0) -> None:
        if band not in EQ_BANDS:
            raise MixxxError("band must be low, mid or high")
        await self._set_or_ramp(
            eq_group(self.check_deck(deck)), f"parameter{EQ_BANDS[band]}", max(0.0, min(4.0, value)), fade_seconds
        )

    async def set_filter(self, deck: int, value: float, fade_seconds: float = 0.0) -> None:
        """0.5 = off, towards 0 = low-pass (muffled), towards 1 = high-pass (thin)."""
        await self._set_or_ramp(
            quick_effect_group(self.check_deck(deck)), "super1", max(0.0, min(1.0, value)), fade_seconds
        )

    async def _set_or_ramp(self, group: str, key: str, value: float, fade_seconds: float, curve: str = "linear") -> None:
        if fade_seconds and fade_seconds > 0:
            await self.backend.ramp(group, key, value, fade_seconds, curve)
        else:
            await self.backend.set(group, key, value)

    # ------------------------------------------------------------------ tempo
    async def set_tempo(
        self, deck: int, bpm: float | None = None, percent: float | None = None, keep_sync: bool = False
    ) -> float:
        """Set a deck's tempo. With ``keep_sync`` every deck synced to it follows (Mixxx links
        the tempo of all synced decks); without it the deck leaves the sync group first."""
        deck = self.check_deck(deck)
        g = deck_group(deck)
        await self.backend.refresh()
        d = self.backend.state.deck(deck)
        if bpm is None and percent is not None and d.v("file_bpm") > 0:
            bpm = d.v("file_bpm") * (1.0 + percent / 100.0)
        if bpm is None:
            raise MixxxError("give bpm or percent")
        followers = []
        if d.v("sync_enabled"):
            if keep_sync:
                followers = [
                    n for n in range(1, self.num_decks + 1)
                    if n != deck and self.backend.state.deck(n).v("sync_enabled") and self.backend.state.deck(n).loaded
                ]
            else:
                await self.backend.set(g, "sync_enabled", 0)
        await self._widen_rate_range(deck, bpm)
        for n in followers:
            fb = self.backend.state.deck(n).v("file_bpm")
            tm = music.tempo_match(bpm, fb)
            if tm is not None:
                await self._widen_rate_range(n, fb * (1.0 + tm.percent / 100.0))
        return await self.backend.set(g, "bpm", bpm)

    async def _widen_rate_range(self, deck: int, bpm: float) -> None:
        """Raise the deck's tempo-slider range when ``bpm`` is outside it (Mixxx clamps otherwise)."""
        g = deck_group(deck)
        file_bpm = self.backend.state.deck(deck).v("file_bpm")
        if file_bpm <= 0:
            return
        need = abs(bpm / file_bpm - 1.0)
        current = await self.backend.get(g, "rateRange")
        if current <= 0 or need <= current + 1e-6:
            return
        wider = next((r for r in RATE_RANGES if r >= need + 0.005), min(4.0, need + 0.05))
        await self.backend.set(g, "rateRange", wider)

    async def set_sync(self, deck: int, enabled: bool, leader: int | None = None) -> None:
        """Enable sync. With ``leader``, that deck is synced first so it keeps its tempo."""
        if enabled and leader is not None:
            await self.backend.set(deck_group(self.check_deck(leader)), "sync_enabled", 1)
        await self.backend.set(deck_group(self.check_deck(deck)), "quantize", 1)
        await self.backend.set(deck_group(deck), "sync_enabled", 1 if enabled else 0)

    async def set_keylock(self, deck: int, enabled: bool) -> None:
        await self.backend.set(deck_group(self.check_deck(deck)), "keylock", 1 if enabled else 0)

    # -------------------------------------------------------------------- key
    async def set_key(
        self, deck: int, semitones: float | None = None, match_deck: int | None = None, reset: bool = False
    ) -> dict[str, Any]:
        """Pitch-shift a deck without changing its tempo (Mixxx's ``pitch_adjust``, ±3 semitones)."""
        deck = self.check_deck(deck)
        g = deck_group(deck)
        track = self.deck_track(deck)
        out: dict[str, Any] = {"deck": deck, "key": track.key if track else ""}
        if reset:
            semitones = 0.0
        elif match_deck is not None:
            other = self.deck_track(self.check_deck(match_deck))
            if track is None or other is None or not track.key or not other.key:
                raise MixxxError("the key of one of the tracks is unknown; give semitones instead")
            await self.backend.refresh()
            other_shift = round(self.deck_state(match_deck).v("pitch_adjust"))
            target = music.shift_key(other.key, other_shift) or other.key
            found = music.key_shift(track.key, target, MAX_KEY_SHIFT)
            if found is None:
                raise MixxxError(
                    f"{track.key} cannot reach {target} within ±{MAX_KEY_SHIFT} semitones; pick the shift yourself"
                )
            semitones = float(found[0])
            out["matched_to"] = {"deck": match_deck, "key": target}
        if semitones is None:
            raise MixxxError("give semitones, match_deck or reset")
        if abs(semitones) > MAX_KEY_SHIFT + 1e-6:
            raise MixxxError(f"Mixxx shifts the key by at most ±{MAX_KEY_SHIFT} semitones")
        out["semitones"] = round(await self.backend.set(g, "pitch_adjust", float(semitones)), 3)
        if track and track.key:
            out["sounds_in"] = music.shift_key(track.key, round(semitones))
        return out

    # ---------------------------------------------------------------- effects
    async def set_effect(
        self,
        effect: str | None,
        target: int | str = "master",
        amount: float = 0.4,
        unit: int = 1,
        fade_seconds: float = 0.0,
    ) -> dict[str, Any]:
        """Load ``effect`` into an effect unit, route ``target`` (a deck or 'master') through it and
        set the wet/dry mix. ``effect=None`` keeps whatever is loaded; ``amount=0`` switches it off."""
        if not 1 <= int(unit) <= 4:
            raise MixxxError("unit must be between 1 and 4")
        b = self.backend
        ug = f"[EffectRack1_EffectUnit{int(unit)}]"
        sg = f"[EffectRack1_EffectUnit{int(unit)}_Effect1]"
        route = "group_[Master]_enable" if str(target) == "master" else f"group_[Channel{self.check_deck(int(target))}]_enable"
        amount = max(0.0, min(1.0, float(amount)))
        out: dict[str, Any] = {"unit": int(unit), "target": target, "amount": round(amount, 3)}
        if amount <= 0:
            await self._set_or_ramp(ug, "mix", 0.0, fade_seconds)
            await b.set(ug, route, 0)
            out["on"] = False
            return out
        if effect:
            out.update(await self._load_effect(sg, effect))
        elif await b.get(sg, "loaded") < 0.5:
            raise MixxxError(f"no effect is loaded in effect unit {unit}; name one, e.g. reverb")
        await b.batch([
            {"op": "set", "g": sg, "k": "enabled", "v": 1},
            {"op": "set", "g": ug, "k": route, "v": 1},
            {"op": "set", "g": ug, "k": "enabled", "v": 1},
        ])
        await self._set_or_ramp(ug, "mix", amount, fade_seconds)
        out["on"] = True
        return out

    async def _load_effect(self, slot_group: str, effect: str) -> dict[str, Any]:
        name = effect.strip().lower()
        if name not in effects.KNOWN:
            raise MixxxError(f"unknown effect '{effect}'; choose from {', '.join(sorted(effects.KNOWN))}")
        effect_id, counts = effects.KNOWN[name]
        visible = self.visible_effects() or effects.DEFAULT_VISIBLE
        candidates = effects.candidate_indexes(effect_id, visible)
        if not candidates:
            raise MixxxError(f"{name} is hidden in Mixxx; enable it in Preferences > Effects")
        b = self.backend
        for index in candidates:
            await b.set(slot_group, "loaded_effect", index)
            await b.sleep(0.15)  # Mixxx loads the effect on its next engine callback
            if await b.get(slot_group, "loaded") < 0.5:
                continue
            if not counts:
                return {"effect": name, "verified": False}
            if round(await b.get(slot_group, "num_parameters")) in counts:
                return {"effect": name, "verified": True}
        await b.set(slot_group, "loaded_effect", 0)
        raise MixxxError(
            f"could not load {name} into the effect unit. Load it there once by hand in Mixxx, "
            "then call set_effect without an effect name."
        )

    # -------------------------------------------------------------- recording
    async def record(self, action: str = "status") -> dict[str, Any]:
        """Start or stop Mixxx's recording of the main output."""
        b = self.backend
        if action not in ("start", "stop", "status"):
            raise MixxxError("action must be start, stop or status")
        active = await b.get("[Recording]", "status") > 0.5
        if (action == "start" and not active) or (action == "stop" and active):
            await b.press("[Recording]", "toggle_recording")

            async def switched() -> bool:
                return (await b.get("[Recording]", "status") > 0.5) != active

            if not await b.wait_until(switched, timeout=5.0, poll=0.1):
                raise MixxxError(
                    "Mixxx did not start recording; check Preferences > Recording" if action == "start"
                    else "Mixxx did not stop recording"
                )
            active = not active
        out: dict[str, Any] = {"recording": active}
        folder = self.recordings_dir()
        if folder is not None:
            out["folder"] = str(folder)
            if action == "stop":
                files = sorted(
                    (p for p in folder.glob("*") if p.suffix.lower() in RECORDING_SUFFIXES),
                    key=lambda p: p.stat().st_mtime,
                )
                if files:
                    out["file"] = str(files[-1])
        return out

    # ---------------------------------------------------------------- mashups
    def beat_grid(self, deck: int) -> tuple[float, float]:
        """(time of the track's first beat, seconds per beat) in track time."""
        anchor = self.deck_state(deck).beat_anchor()
        if anchor is None:
            raise MixxxError(f"deck {deck} has no beat grid; Mixxx must analyse the track's BPM first")
        last, period = anchor
        return last % period, period

    async def mashup(
        self,
        instrumental_deck: int,
        vocal_deck: int,
        match_key: bool = True,
        key_shift: float | None = None,
        speed_percent: float | None = None,
        keylock: bool | None = None,
        vocal_start_s: float = 0.0,
        instrumental_start_s: float = 0.0,
        intro_bars: int = 0,
        vocal_shift_beats: float = 0.0,
        vocal_volume: float | None = None,
        play: bool = True,
    ) -> dict[str, Any]:
        """Lay the track on ``vocal_deck`` over the one on ``instrumental_deck``.

        Both decks are beat-synced (the vocal follows), the vocal is pitch-shifted into the
        instrumental's key, and both are cued to bar starts so the bars line up. With
        ``speed_percent`` the pair is slowed down or sped up together; key lock is then off by
        default, so the pitch moves with the speed ("slowed", "sped up"). When ``intro_bars`` is
        set the vocal deck is left cued: call :meth:`start_after_bars` to bring it in.
        """
        b = self.backend
        iv, dv = self.check_deck(instrumental_deck), self.check_deck(vocal_deck)
        if iv == dv:
            raise MixxxError("the vocal and the instrumental need two different decks")
        await b.refresh()
        di, dvs = b.state.deck(iv), b.state.deck(dv)
        for n, d in ((iv, di), (dv, dvs)):
            if not d.loaded:
                raise MixxxError(f"no track loaded on deck {n}")
            if d.playing:
                raise MixxxError(f"deck {n} is playing; pause it first")
            if d.v("file_bpm") <= 0:
                raise MixxxError(f"Mixxx has no BPM for the track on deck {n}, so it cannot be beat-synced")
        ti, tv = self.deck_track(iv), self.deck_track(dv)
        warnings: list[str] = []
        if keylock is None:
            keylock = not speed_percent
        gi, gv = deck_group(iv), deck_group(dv)
        await b.batch(
            [{"op": "set", "g": g, "k": k, "v": v}
             for g in (gi, gv) for k, v in (("keylock", 1 if keylock else 0), ("quantize", 1), ("pitch_adjust", 0))]
        )
        await self.set_sync(dv, True, leader=iv)
        bpm = await self.set_tempo(iv, percent=float(speed_percent or 0.0), keep_sync=True)
        await b.sleep(0.2)  # let the follower settle on the new tempo
        await b.refresh()
        tm = music.tempo_match(di.v("bpm"), dvs.v("bpm"))
        if tm is None or abs(tm.percent) > 0.5:
            warnings.append(
                f"the decks are not in time (deck {iv} {di.v('bpm'):.1f} BPM, deck {dv} {dvs.v('bpm'):.1f} BPM); "
                "check that sync is enabled in Mixxx"
            )

        # Key: shift the vocal onto the instrumental. With key lock off both decks drop or rise
        # with their own speed, so the difference between the two speeds is tuned out as well.
        ki, kv = (ti.key if ti else ""), (tv.key if tv else "")
        shift = 0.0
        if key_shift is not None:
            shift = float(key_shift)
        elif match_key:
            found = music.key_shift(kv, ki, MAX_KEY_SHIFT)
            if found is not None:
                shift = float(found[0])
            elif not kv or not ki:
                warnings.append("a track's key is unknown, so the vocal was not key-matched; set key_shift by ear")
            else:
                warnings.append(f"{kv} is too far from {ki} to key-match within ±{MAX_KEY_SHIFT} semitones")
        fine = 0.0
        if not keylock and di.speed > 0 and dvs.speed > 0:
            fine = -12.0 * math.log2(dvs.speed / di.speed)
        adjust = max(-float(MAX_KEY_SHIFT), min(float(MAX_KEY_SHIFT), shift + fine))
        if adjust:
            await b.set(gv, "pitch_adjust", adjust)

        # Alignment: cue both decks to bar starts.
        fi, pi = self.beat_grid(iv)
        fv, pv = self.beat_grid(dv)
        inst_from = fi + max(0, round((instrumental_start_s - fi) / (4 * pi))) * 4 * pi
        vocal_from = fv + max(0, math.floor((vocal_start_s - fv) / (4 * pv) + 1e-6)) * 4 * pv
        vocal_from = max(0.0, vocal_from + float(vocal_shift_beats) * pv)
        await self.seek(iv, inst_from)
        await self.seek(dv, vocal_from)
        await self.set_crossfader(0.0)
        if vocal_volume is not None:
            await self.set_volume(dv, float(vocal_volume))
        intro_bars = max(0, int(intro_bars))
        if play:
            ops = [{"op": "set", "g": gi, "k": "play", "v": 1}]
            if intro_bars == 0:
                ops.append({"op": "set", "g": gv, "k": "play", "v": 1})
            await b.batch(ops)
        return {
            "instrumental": {"deck": iv, "track": ti.brief() if ti else None, "from_s": round(inst_from, 2)},
            "vocal": {
                "deck": dv, "track": tv.brief() if tv else None, "from_s": round(vocal_from, 2),
                "enters_after_bars": intro_bars,
            },
            "bpm": round(bpm, 2),
            "speed_percent": round(float(speed_percent or 0.0), 2),
            "keylock": bool(keylock),
            "key": {
                "instrumental": ki, "vocal": kv, "vocal_shift_semitones": round(shift, 2),
                "vocal_sounds_in": music.shift_key(kv, round(shift)) if kv else None,
                "fine_tune_semitones": round(fine, 3),
            },
            "playing": bool(play),
            "warnings": warnings,
        }

    async def start_after_bars(self, playing_deck: int, waiting_deck: int, bars: int) -> None:
        """Start ``waiting_deck`` once ``playing_deck`` has played ``bars`` more bars.

        The start is sent a tenth of a beat early: with sync and quantize on, Mixxx lines the
        beats up itself, so anything within half a beat of the bar line lands exactly on it.
        """
        d = self.deck_state(playing_deck)
        b = self.backend
        target = d.position(b.now()) + (bars * 4 - 0.1) * d.beat_period
        if not await self.wait_for_position(playing_deck, target, timeout=bars * 4 * d.beat_period * 4 + 30):
            raise MixxxError(f"deck {playing_deck} stopped before the vocal could come in")
        await self.play(waiting_deck)

    # ------------------------------------------------------------------ loops
    async def loop_now(self, deck: int, beats: float = 4.0) -> dict[str, Any]:
        deck = self.check_deck(deck)
        g = deck_group(deck)
        await self.backend.set(g, "beatloop_size", beats)
        await self.backend.press(g, "beatloop_activate")
        await self.backend.refresh()
        return self.backend.state.deck(deck).summary(self.backend.now())["loop"] or {}

    async def loop_off(self, deck: int, keep_loop: bool = False) -> None:
        deck = self.check_deck(deck)
        g = deck_group(deck)
        await self.backend.refresh()
        if self.backend.state.deck(deck).v("loop_enabled") > 0.5:
            await self.backend.press(g, "reloop_toggle")
        if not keep_loop:
            await self.backend.batch(
                [{"op": "set", "g": g, "k": "loop_end_position", "v": -1},
                 {"op": "set", "g": g, "k": "loop_start_position", "v": -1}]
            )

    async def loop_at(self, deck: int, start_s: float, beats: float = 4.0, snap: str = "floor") -> dict[str, Any]:
        """Arm a loop of ``beats`` beats starting at ``start_s`` (track seconds), snapped to the beat grid."""
        deck = self.check_deck(deck)
        await self.backend.refresh()
        d = self.backend.state.deck(deck)
        if not d.loaded:
            raise MixxxError(f"no track loaded on deck {deck}")
        anchor = d.beat_anchor()
        start = start_s
        period = d.beat_period
        if anchor is not None and snap != "none":
            start = music.snap_to_grid(start_s, anchor[0], anchor[1], snap)
            if start < 0:
                start += anchor[1]
        if period <= 0:
            period = 0.5  # unknown BPM: assume 120
        end = start + beats * period
        res = await self.backend.set_loop(
            deck_group(deck), d.seconds_to_samples(start), d.seconds_to_samples(end), enable=True
        )
        now = self.backend.now()
        pos = d.position(now)
        return {
            "deck": deck,
            "loop_start_s": round(start, 3),
            "loop_end_s": round(end, 3),
            "beats": beats,
            "armed": bool(res and len(res) > 2 and res[2]),
            "engages_in_s": round(max(0.0, (start - pos) / max(d.speed, 1e-6)), 2) if d.playing else None,
        }

    # ----------------------------------------------------------------- lyrics
    async def lyric_hits(self, deck: int | None, phrase: str, track: Track | None = None) -> list[LyricHit]:
        if track is None:
            if deck is None:
                raise MixxxError("give a deck or a track")
            track = self.deck_track(deck)
        if track is None:
            raise MixxxError(f"don't know which track is on deck {deck}; load it with djplusai first")
        lyr = await self.lyrics.get(track)
        if lyr is None:
            raise MixxxError(
                f"no time-synced lyrics found for '{track.display}'. Put an .lrc file next to the audio "
                "file, or use a position in seconds instead."
            )
        return find_phrase(lyr, phrase)

    async def lyric_hit(
        self, deck: int, phrase: str, occurrence: int | None = None, only_future: bool = True
    ) -> LyricHit:
        deck = self.check_deck(deck)
        hits = await self.lyric_hits(deck, phrase)
        if not hits:
            raise MixxxError(f"'{phrase}' does not appear in the lyrics")
        if occurrence is not None:
            if not 1 <= occurrence <= len(hits):
                raise MixxxError(f"'{phrase}' is sung {len(hits)} times; occurrence {occurrence} does not exist")
            hit = hits[occurrence - 1]
        else:
            hit = hits[0]
            if only_future:
                await self.backend.refresh()
                pos = self.backend.state.deck(deck).position(self.backend.now())
                future = [h for h in hits if h.time > pos + 0.3]
                if not future:
                    raise MixxxError(f"'{phrase}' is not sung again after {pos:.1f}s on deck {deck}")
                hit = future[0]
        if self.use_whisper:
            track = self.deck_track(deck)
            if track and track.location:
                refined = await asyncio.to_thread(refine_with_whisper, track.location, phrase, hit.time)
                if refined is not None:
                    hit.extra["lrc_estimate_s"] = round(hit.time, 3)
                    hit.end += refined - hit.time
                    hit.time, hit.method = refined, "whisper"
        return hit

    async def loop_at_lyric(
        self, deck: int, phrase: str, beats: float = 4.0, occurrence: int | None = None, snap: str = "floor"
    ) -> dict[str, Any]:
        hit = await self.lyric_hit(deck, phrase, occurrence)
        # Start the loop on the beat at (or just before) the word so the word is inside it.
        loop = await self.loop_at(deck, hit.time - 0.05, beats, snap)
        return {"lyric": hit.as_dict(), **loop}

    # -------------------------------------------------------------- waiting
    async def wait_for_position(self, deck: int, seconds: float, timeout: float = 900) -> bool:
        d = self.deck_state(deck)
        b = self.backend
        return await b.wait_until(lambda: d.position(b.now()) >= seconds, timeout)

    async def wait_for_beats(self, deck: int, beats: float, timeout: float = 900) -> bool:
        """Wait for ``beats`` beats of *played* music on ``deck`` (loops included)."""
        d = self.deck_state(deck)
        b = self.backend
        state = {"last": d.v("beat_distance"), "count": 0.0}

        def tick() -> bool:
            cur = d.v("beat_distance")
            delta = cur - state["last"]
            if delta < -0.5:
                delta += 1.0  # wrapped into the next beat
            if 0 < delta < 0.5:
                state["count"] += delta
            state["last"] = cur
            return state["count"] >= beats - 0.02

        return await b.wait_until(tick, timeout)

    async def wait_for_next_beat(self, deck: int, every: int = 1, timeout: float = 30) -> bool:
        """Wait until the next beat boundary (``every=4``: roughly the next bar)."""
        d = self.deck_state(deck)
        period = d.beat_period / max(d.speed, 1e-6)
        if period <= 0:
            return True
        remaining = (1.0 - d.v("beat_distance")) * period + (every - 1) * period
        await self.backend.sleep(remaining)
        return True

    async def wait_for_next_phrase(self, deck: int, beats: int = 32, timeout: float = 120) -> bool:
        """Wait for the next phrase boundary (``beats`` beats counted from the track's first beat)."""
        d = self.deck_state(deck)
        b = self.backend
        anchor = d.beat_anchor()
        if anchor is None or d.v("loop_enabled") > 0.5:
            return await self.wait_for_next_beat(deck, every=4)
        last_beat, period = anchor
        first = last_beat % period
        target = first + math.ceil((d.position(b.now()) - first) / (beats * period) + 1e-6) * beats * period
        return await b.wait_until(lambda: d.position(b.now()) >= target - 0.01, timeout)

    async def wait_for_loop(self, deck: int, active: bool = True, timeout: float = 900) -> bool:
        d = self.deck_state(deck)
        b = self.backend

        def pred() -> bool:
            if d.v("loop_enabled") < 0.5:
                return not active
            start = d.samples_to_seconds(d.v("loop_start_position"))
            end = d.samples_to_seconds(d.v("loop_end_position"))
            inside = start - 0.02 <= d.position(b.now()) <= end + 0.02
            return inside if active else not inside

        return await b.wait_until(pred, timeout)

    async def wait_for_remaining(self, deck: int, seconds: float, timeout: float = 1800) -> bool:
        d = self.deck_state(deck)
        b = self.backend
        return await b.wait_until(lambda: d.duration > 0 and d.duration - d.position(b.now()) <= seconds, timeout)

    async def wait_for_lyric(self, deck: int, phrase: str, occurrence: int | None = None, lead: float = 0.0, timeout: float = 900) -> dict[str, Any]:
        hit = await self.lyric_hit(deck, phrase, occurrence)
        ok = await self.wait_for_position(deck, hit.time - lead, timeout)
        if not ok:
            raise MixxxError(f"timed out waiting for '{phrase}' on deck {deck}")
        return hit.as_dict()
