"""Autopilot: keeps the set going by picking, loading and mixing into the next track on its own.

Once the track on air gets within ``pick_s`` of its end, the autopilot asks the recommender for
the best next moves (tempo, key, genre and lyric links such as title drops), skips tracks already
played this set, and runs the winning idea as a background mix plan. Ideas tied to a lyric moment
start right away (their plan waits for the moment); the others wait until ``lead_s`` before the
end. It stays out of the way while any other job is running or two decks are playing.
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Any, Callable

if TYPE_CHECKING:
    from .recommend import Idea
    from .tools import DJTools

log = logging.getLogger(__name__)


def choose(ideas: list[Idea], played: set[int], position: float, duration: float) -> Idea | None:
    """The best idea into a fresh track whose moment (if it has one) is still ahead."""
    fresh = [i for i in ideas if i.incoming.id not in played] or ideas
    for idea in fresh:
        if idea.at_s is None or position + 4.0 < idea.at_s < duration - 6.0:
            return idea
    return None


def schedule(idea: Idea, on_air: int, lead_s: float) -> list[dict[str, Any]]:
    """The idea's plan; untimed moves first wait until ``lead_s`` before the outgoing track ends."""
    plan = list(idea.plan)
    if idea.at_s is not None:
        return plan
    loads = 0
    while loads < len(plan) and plan[loads].get("tool") == "load_track":
        loads += 1
    return plan[:loads] + [{"wait": {"deck": on_air, "remaining_s": lead_s}}] + plan[loads:]


class Autopilot:
    def __init__(self, tools: DJTools, pick_s: float = 100.0, lead_s: float = 35.0, interval: float = 2.0) -> None:
        self.tools = tools
        self.pick_s = pick_s
        self.lead_s = lead_s
        self.interval = interval
        self.played: set[int] = set()
        self.listeners: list[Callable[[str], None]] = []
        self.last: str = ""
        self._handled: tuple[int, int] | None = None  # (deck, track id) we already planned for
        self._job_id: int | None = None
        self._task: asyncio.Task[None] | None = None

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    def start(self) -> None:
        if not self.running:
            self._handled = None
            self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        if self._job_id is not None:
            self.tools.jobs.cancel(self._job_id)
            self._job_id = None

    def _say(self, text: str) -> None:
        self.last = text
        for fn in self.listeners:
            try:
                fn(text)
            except Exception:  # a listener must never stop the autopilot
                pass

    async def _run(self) -> None:
        while True:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # keep going; Mixxx may be busy or restarting
                log.warning("autopilot tick failed: %s", exc)
            await self.tools.dj.backend.sleep(self.interval)

    async def tick(self) -> None:
        dj = self.tools.dj
        b = dj.backend
        await b.refresh()
        now = b.now()
        playing = [n for n in range(1, dj.num_decks + 1) if b.state.deck(n).playing]
        for n in playing:
            if (t := dj.deck_track(n)) is not None:
                self.played.add(t.id)
        if len(playing) != 1 or self.tools.jobs.list(include_finished=False):
            return  # mid-transition, nothing on air, or another plan is running
        on_air = playing[0]
        current = dj.deck_track(on_air)
        if current is None or self._handled == (on_air, current.id):
            return
        d = b.state.deck(on_air)
        pos = d.position(now)
        if d.duration - pos > self.pick_s:
            return
        self._handled = (on_air, current.id)
        ideas = await self.tools.rec.next_moves(on_air, limit=12)
        idea = choose(ideas, self.played, pos, d.duration)
        if idea is None:
            self._say(f"No good next track after {current.display}; add more music or pick one.")
            return
        res = await self.tools.call(
            "run_mix_plan",
            {"steps": schedule(idea, on_air, self.lead_s),
             "description": f"autopilot: {idea.name} into {idea.incoming.display}"},
        )
        if "error" in res:
            self._say(f"Couldn't plan {idea.name} into {idea.incoming.display}: {res['error']}")
            return
        self._job_id = res.get("job_id")
        self.played.add(idea.incoming.id)
        self._say(f"Up next: {idea.incoming.display} via {idea.name}. {idea.why}")
