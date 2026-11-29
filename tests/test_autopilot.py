from __future__ import annotations

from types import SimpleNamespace

from djplusai.autopilot import choose, schedule
from djplusai.runtime import build_runtime


def idea(tid, at_s=None, plan=None):
    return SimpleNamespace(incoming=SimpleNamespace(id=tid), at_s=at_s, plan=plan or [])


def test_choose_skips_played_tracks_and_moments_already_gone():
    ideas = [idea(1), idea(2, at_s=50.0), idea(3, at_s=150.0), idea(4)]
    assert choose(ideas, played={1}, position=100.0, duration=200.0).incoming.id == 3  # 2's moment passed
    assert choose(ideas, played={1, 3}, position=100.0, duration=200.0).incoming.id == 4
    assert choose([idea(1)], played={1}, position=0, duration=200).incoming.id == 1  # repeat beats silence


def test_schedule_waits_for_the_end_only_for_untimed_moves():
    load = {"tool": "load_track", "args": {"deck": 2, "track_id": 9}}
    go = {"tool": "transition", "args": {"from_deck": 1, "to_deck": 2}}
    assert schedule(idea(9, plan=[load, go]), 1, 30) == [load, {"wait": {"deck": 1, "remaining_s": 30}}, go]
    assert schedule(idea(9, at_s=80.0, plan=[load, go]), 1, 30) == [load, go]


async def test_autopilot_picks_loads_and_mixes_the_next_track():
    rt = build_runtime(backend="sim", time_scale=40.0, watch=False)
    await rt.start()
    t = rt.tools
    try:
        await t.call("load_track", {"deck": 1, "query": "Warehouse Sunrise", "play": True})
        await t.call("transport", {"deck": 1, "action": "seek", "position_s": 250})  # 110 s left
        res = await t.call("autopilot", {"on": True, "lead_s": 20})
        assert res["on"] is True
        said: list[str] = []
        t.autopilot.listeners.append(said.append)
        t.autopilot.pick_s = 120
        dj = t.dj

        async def next_on_air() -> bool:
            track = dj.deck_track(2)
            return bool(said) and dj.deck_state(2).playing and track is not None

        assert await dj.backend.wait_until(next_on_air, timeout=200, poll=0.5), said
        assert said[0].startswith("Up next:")
        assert dj.deck_track(2).id != dj.deck_track(1).id
        assert (await t.call("autopilot", {"on": False}))["on"] is False
    finally:
        await rt.close()
