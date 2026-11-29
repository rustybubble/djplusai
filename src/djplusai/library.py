"""Access to the Mixxx track library (mixxxdb.sqlite): read-only, except for adding downloads."""

from __future__ import annotations

import os
import re
import sqlite3
import unicodedata
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from rapidfuzz import fuzz

from . import music


@dataclass
class Track:
    id: int
    artist: str
    title: str
    location: str = ""
    album: str = ""
    genre: str = ""
    bpm: float = 0.0
    key: str = ""  # Camelot notation when known, e.g. "8A"
    duration: float = 0.0
    samplerate: int = 44100
    # Mixxx's "Date Added" (library.datetime_added); orders the Tracks view for loading.
    added: str = ""
    # Simulation only: seconds from the file start to the first beat.
    first_beat: float = 0.0

    @property
    def display(self) -> str:
        return f"{self.artist} - {self.title}" if self.artist else self.title

    def brief(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "artist": self.artist,
            "title": self.title,
            "bpm": round(self.bpm, 2),
            "key": self.key,
            "genre": self.genre,
            "duration_s": round(self.duration, 1),
        }

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


_FEAT = re.compile(r"\b(feat\.?|ft\.?|featuring|with|x|and|&|vs\.?)\b", re.I)


def normalize(text: str) -> str:
    text = unicodedata.normalize("NFKD", text)
    text = "".join(c for c in text if not unicodedata.combining(c))
    text = text.lower().replace("'", "").replace("’", "")
    text = _FEAT.sub(" ", text)
    text = re.sub(r"[^a-z0-9$]+", " ", text)
    return " ".join(text.split())


def score(query: str, track: Track) -> float:
    q = normalize(query)
    if not q:
        return 0.0
    hay = normalize(f"{track.artist} {track.title} {track.album}")
    title = normalize(track.title)
    s = max(
        fuzz.token_set_ratio(q, hay),
        0.9 * fuzz.partial_ratio(q, hay),
        # Title-only queries ("play Rollie") should match the title strongly.
        fuzz.ratio(q, title) if title else 0.0,
    )
    # Reward queries whose words all appear in the track's metadata.
    words = q.split()
    if words and all(w in hay.split() for w in words):
        s += 5
    return min(s, 100.0)


class Library:
    """Base library: an in-memory list of tracks with fuzzy search."""

    def __init__(self, tracks: Iterable[Track] = ()) -> None:
        self._tracks = {t.id: t for t in tracks}

    def all(self) -> list[Track]:
        return list(self._tracks.values())

    def get(self, track_id: int) -> Track | None:
        return self._tracks.get(track_id)

    def find_by_location(self, path: str | Path) -> Track | None:
        """The library track stored at ``path``, if any."""
        path = os.path.expanduser(str(path))
        targets = {_path_key(path), _path_key(os.path.realpath(path))}
        for t in self.all():
            if t.location and _path_key(t.location) in targets:
                return t
        return None

    def add_file(self, path: str | Path, artist: str, title: str, duration: float = 0.0) -> Track | None:
        """Make a new audio file loadable. An in-memory library can take it directly."""
        track = Track(
            id=max(self._tracks, default=0) + 1,
            artist=artist,
            title=title,
            location=str(path),
            duration=duration,
        )
        self._tracks[track.id] = track
        return track

    def search(self, query: str, limit: int = 10, min_score: float = 55.0) -> list[tuple[Track, float]]:
        scored = [(t, score(query, t)) for t in self.all()]
        scored = [x for x in scored if x[1] >= min_score]
        scored.sort(key=lambda x: (-x[1], x[0].artist, x[0].title))
        return scored[:limit]

    def filter(
        self,
        bpm_min: float | None = None,
        bpm_max: float | None = None,
        genre: str | None = None,
    ) -> list[Track]:
        out = []
        g = normalize(genre) if genre else None
        for t in self.all():
            if bpm_min is not None and t.bpm and t.bpm < bpm_min:
                continue
            if bpm_max is not None and t.bpm and t.bpm > bpm_max:
                continue
            if g and g not in normalize(t.genre):
                continue
            out.append(t)
        return out


class MixxxLibrary(Library):
    """Tracks from Mixxx's own database, opened read-only so Mixxx is never disturbed."""

    QUERY = """
        SELECT library.id, library.artist, library.title, library.album, library.genre,
               library.bpm, library.key, library.key_id, library.duration, library.samplerate,
               library.datetime_added, track_locations.location
        FROM library JOIN track_locations ON library.location = track_locations.id
        WHERE COALESCE(library.mixxx_deleted, 0) = 0 AND COALESCE(track_locations.fs_deleted, 0) = 0
    """

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path).expanduser()
        super().__init__()
        self.reload()

    def add_file(self, path: str | Path, artist: str, title: str, duration: float = 0.0) -> Track | None:
        """Add a new file to Mixxx's library database, so it loads without a library rescan.

        The rows mirror what Mixxx's scanner writes. ``header_parsed = 0`` makes Mixxx read the
        file's tags and analyse it on first load. The database is backed up first. Set
        DJPLUSAI_DB_WRITE=0 to turn this off (then new files need Library > Rescan Library).
        """
        if os.environ.get("DJPLUSAI_DB_WRITE", "1") in ("0", "false"):
            return None
        p = Path(path).expanduser().resolve()
        if not p.is_file():
            return None
        self.backup()
        location = p.as_posix()
        added = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        with sqlite3.connect(self.db_path, timeout=10) as conn:
            row = conn.execute("SELECT id FROM track_locations WHERE location = ?", (location,)).fetchone()
            if row:
                loc_id = row[0]
                conn.execute("UPDATE track_locations SET fs_deleted = 0 WHERE id = ?", (loc_id,))
            else:
                loc_id = conn.execute(
                    "INSERT INTO track_locations (location, filename, directory, filesize, fs_deleted, needs_verification)"
                    " VALUES (?, ?, ?, ?, 0, 0)",
                    (location, p.name, p.parent.as_posix(), p.stat().st_size),
                ).lastrowid
            if conn.execute("SELECT id FROM library WHERE location = ?", (loc_id,)).fetchone() is None:
                conn.execute(
                    "INSERT INTO library (artist, title, location, duration, datetime_added, mixxx_deleted, played,"
                    " header_parsed, filetype, timesplayed, rating, bpm) VALUES (?, ?, ?, ?, ?, 0, 0, 0, ?, 0, 0, 0)",
                    (artist, title, loc_id, float(duration or 0.0), added, p.suffix.lstrip(".").lower() or "?"),
                )
        self.reload()
        return self.find_by_location(p)

    def backup(self) -> Path:
        """Copy the database (safely, while Mixxx has it open) into djplusai's cache folder."""
        folder = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "djplusai" / "db-backups"
        folder.mkdir(parents=True, exist_ok=True)
        dst = folder / f"mixxxdb-{datetime.now().strftime('%Y%m%d-%H%M%S')}.sqlite"
        with sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True, timeout=10) as src, sqlite3.connect(dst) as out:
            src.backup(out)
        for old in sorted(folder.glob("mixxxdb-*.sqlite"))[:-10]:  # keep the last 10
            old.unlink(missing_ok=True)
        return dst

    def reload(self) -> None:
        uri = f"file:{self.db_path}?mode=ro"
        with sqlite3.connect(uri, uri=True, timeout=5) as conn:
            conn.row_factory = sqlite3.Row
            cols = {r[1] for r in conn.execute("PRAGMA table_info(library)")}
            query = self.QUERY if "key_id" in cols else self.QUERY.replace("library.key_id,", "0 AS key_id,")
            if "datetime_added" not in cols:
                query = query.replace("library.datetime_added,", "'' AS datetime_added,")
            rows = conn.execute(query).fetchall()
        tracks = []
        for r in rows:
            key = music.to_camelot_from_id(r["key_id"]) or music.to_camelot(r["key"] or "") or (r["key"] or "")
            tracks.append(
                Track(
                    id=r["id"],
                    artist=r["artist"] or "",
                    title=r["title"] or Path(r["location"]).stem,
                    location=r["location"],
                    album=r["album"] or "",
                    genre=r["genre"] or "",
                    bpm=float(r["bpm"] or 0.0),
                    key=key,
                    duration=float(r["duration"] or 0.0),
                    samplerate=int(r["samplerate"] or 44100),
                    added=str(r["datetime_added"] or ""),
                )
            )
        self._tracks = {t.id: t for t in tracks}


def _path_key(path: str) -> str:
    return os.path.normcase(os.path.normpath(path))
