from __future__ import annotations

import time

from djplusai.panel import MAX_CARDS, UNTIMED_TTL_S, Bridge, IdeaBoard, deck_line, fmt_time


def idea(iid, in_s=None, artist="Drake", title="Rich Flex"):
    return {"id": iid, "name": "Title drop", "why": "sings the title", "in_s": in_s,
            "incoming": {"artist": artist, "title": title}}


def test_fmt_time():
    assert fmt_time(0) == "0:00"
    assert fmt_time(125.9) == "2:05"
    assert fmt_time(None) == "-:--"


def test_deck_line_shows_track_position_and_loop():
    deck = {"deck": 2, "loaded": True, "playing": True, "position_s": 63, "remaining_s": 120, "bpm": 126.0,
            "track": {"artist": "Avicii", "title": "Levels", "bpm": 0.0}, "loop": {"enabled": True}}
    line = deck_line(deck)
    assert line.startswith("D2 ▶ Avicii - Levels")
    assert "1:03 / -2:00 · 126 BPM · loop" in line


def test_deck_line_skips_empty_decks():
    assert deck_line({"deck": 3, "loaded": False, "track": None}) is None


def test_board_counts_down_and_expires_timed_ideas():
    board = IdeaBoard()
    board.add(idea("a", in_s=10), now=100.0)
    [card] = board.live(105.0)
    assert card.countdown(105.0) == "in 5s"
    assert card.countdown(110.2) == "now"
    assert board.live(113.0) == []


def test_board_keeps_untimed_ideas_for_a_while_newest_first():
    board = IdeaBoard()
    board.add(idea("a"), now=0.0)
    board.add(idea("b", artist=""), now=1.0)
    cards = board.live(2.0)
    assert [c.id for c in cards] == ["b", "a"]
    assert cards[0].incoming == "Rich Flex" and cards[0].countdown(2.0) == ""
    assert board.live(UNTIMED_TTL_S + 0.5) == [board.cards["b"]]


def test_board_dedupes_and_caps():
    board = IdeaBoard()
    for i in range(MAX_CARDS + 3):
        board.add(idea(str(i)), now=0.0)
    board.add(idea("0"), now=0.0)  # re-added: moves to the top instead of duplicating
    live = board.live(1.0)
    assert len(live) == MAX_CARDS and live[0].id == "0"
    board.remove("0")
    assert "0" not in board.cards


def test_bridge_runs_tools_and_streams_status_in_the_simulator():
    bridge = Bridge({"backend": "sim"}, model=None, effort=None)
    bridge.start()
    results = []
    try:
        bridge.call("load_track", {"deck": 1, "query": "Gold Watch", "play": True}, results.append)
        deadline = time.monotonic() + 10
        seen_status = None
        while time.monotonic() < deadline and not (results and seen_status):
            kind, payload = bridge.events.get(timeout=deadline - time.monotonic())
            if kind == "callback":
                fn, res = payload
                fn(res)
            elif kind == "status" and results:
                seen_status = payload
        assert results and results[0].get("ok"), results
        assert seen_status and deck_line(seen_status["decks"][0]).startswith("D1 ▶ Demo MC - Gold Watch")
    finally:
        bridge.close()
