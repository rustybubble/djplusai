"""Mashup controls against the simulated Mixxx: key shift, linked tempo, effects, recording."""

from __future__ import annotations

import math

import pytest

from djplusai import effects, music
from djplusai.backends.sim import SimBackend
from djplusai.controller import DJ
from djplusai.library import Library, Track
from djplusai.tools import DJTools

SPEED = 25.0

# The pair from the reference mashup: a vocal in F over an instrumental in E, 1 BPM apart.
INSTRUMENTAL = Track(1, "Avicii", "Levels", bpm=126.0, key="12B", duration=198.0, first_beat=0.2)
VOCAL = Track(2, "Alesso", "Heroes (Acapella)", bpm=127.0, key="7B", duration=213.0, first_beat=0.1)
NO_KEY = Track(3, "Someone", "Mystery Vocal", bpm=100.0, key="", duration=180.0)
NO_BPM = Track(4, "Someone", "Spoken Word", bpm=0.0, key="8B", duration=60.0)


@pytest.fixture
async def tools():
    be = SimBackend(time_scale=SPEED)
    await be.start()
    dj = DJ(be, Library([INSTRUMENTAL, VOCAL, NO_KEY, NO_BPM]))
    yield DJTools(dj)
    await be.close()


async def call(tools, name, **args):
    res = await tools.call(name, args)
    assert "error" not in res, res
    return res


# ------------------------------------------------------------------ key maths
def test_key_shift_finds_the_smallest_move_onto_the_same_key():
    assert music.key_shift("7B", "12B") == (-1, "12B")  # F major -> E major
    assert music.key_shift("12B", "7B") == (1, "7B")
    assert music.key_shift("8B", "8B") == (0, "8B")
    assert music.key_shift("8A", "8B") == (0, "8A")  # relative minor already fits


def test_key_shift_prefers_a_compatible_neighbour_over_a_big_move():
    # C major -> G major: a fifth apart is already compatible, the exact key would need 5 semitones.
    assert music.key_shift("8B", "9B") == (0, "8B")


def test_key_shift_gives_up_when_keys_are_unknown_or_too_far():
    assert music.key_shift("", "8B") is None
    assert music.key_shift("8B", "5B", max_semitones=1) is None  # C -> Eb needs 3 semitones


def test_shift_key_walks_the_camelot_wheel():
    assert music.shift_key("8B", 1) == "3B"  # C -> C#
    assert music.shift_key("7B", -1) == "12B"
    assert music.shift_key("", 1) is None


# ------------------------------------------------------------------- set_key
async def test_set_key_matches_another_deck(tools):
    await call(tools, "load_track", deck=1, query="Levels")
    await call(tools, "load_track", deck=2, query="Heroes")
    res = await call(tools, "set_key", deck=2, match_deck=1)
    assert res["semitones"] == -1 and res["sounds_in"] == "12B"
    status = await call(tools, "get_status")
    assert status["decks"][1]["key_shift_semitones"] == -1
    res = await call(tools, "set_key", deck=2, reset=True)
    assert res["semitones"] == 0


async def test_set_key_needs_known_keys_to_match(tools):
    await call(tools, "load_track", deck=1, query="Levels")
    await call(tools, "load_track", deck=2, query="Mystery Vocal")
    res = await tools.call("set_key", {"deck": 2, "match_deck": 1})
    assert "unknown" in res["error"]


async def test_loading_a_track_clears_the_key_shift(tools):
    await call(tools, "load_track", deck=1, query="Levels")
    await call(tools, "set_key", deck=1, semitones=2)
    await call(tools, "load_track", deck=1, query="Heroes")
    assert tools.dj.backend.decks[1].pitch_adjust == 0


# ----------------------------------------------------------------- set_tempo
async def test_tempo_beyond_the_slider_range_widens_it(tools):
    await call(tools, "load_track", deck=1, query="Levels")
    be = tools.dj.backend
    assert be.decks[1].rate_range == pytest.approx(0.08)
    res = await call(tools, "set_tempo", deck=1, percent=-15)
    assert res["bpm"] == pytest.approx(107.1)
    assert be.decks[1].rate_range == pytest.approx(0.16)


async def test_sim_clamps_tempo_to_the_slider_range_like_mixxx(tools):
    await call(tools, "load_track", deck=1, query="Levels")
    be = tools.dj.backend
    assert await be.set("[Channel1]", "bpm", 60.0) == pytest.approx(126.0 * 0.92)


async def test_keep_sync_moves_synced_decks_together(tools):
    await call(tools, "load_track", deck=1, query="Levels")
    await call(tools, "load_track", deck=2, query="Heroes")
    await call(tools, "set_tempo", deck=2, sync=True, sync_to=1)
    await call(tools, "set_tempo", deck=1, percent=-15, keep_sync=True)
    status = await call(tools, "get_status")
    d1, d2 = status["decks"][0], status["decks"][1]
    assert d1["sync"] and d2["sync"]
    assert d1["bpm"] == pytest.approx(107.1) and d2["bpm"] == pytest.approx(107.1)
    assert tools.dj.backend.decks[2].rate_range >= 0.16  # the follower's range was widened too


async def test_without_keep_sync_the_deck_leaves_the_group(tools):
    await call(tools, "load_track", deck=1, query="Levels")
    await call(tools, "load_track", deck=2, query="Heroes")
    await call(tools, "set_tempo", deck=2, sync=True, sync_to=1)
    await call(tools, "set_tempo", deck=1, bpm=120)
    status = await call(tools, "get_status")
    assert not status["decks"][0]["sync"]
    assert status["decks"][0]["bpm"] == pytest.approx(120.0)


# ---------------------------------------------------------------- set_effect
def test_effect_indexes_try_the_reversed_list_first():
    visible = effects.DEFAULT_VISIBLE
    i = visible.index(effects.PREFIX + "reverb")
    assert effects.candidate_indexes(effects.PREFIX + "reverb", visible) == [len(visible) - i, i + 1]
    assert effects.candidate_indexes(effects.PREFIX + "nope", visible) == []


def test_visible_effects_reads_effects_xml(tmp_path):
    (tmp_path / "effects.xml").write_text(
        "<MixxxEffects><VisibleEffects>"
        "<Effect><Id>org.mixxx.effects.reverb</Id></Effect>"
        "<Effect><Id>org.mixxx.effects.echo</Id></Effect>"
        "</VisibleEffects></MixxxEffects>"
    )
    assert effects.visible_effects(tmp_path) == ["org.mixxx.effects.reverb", "org.mixxx.effects.echo"]
    assert effects.visible_effects(tmp_path / "missing") == []
    assert effects.visible_effects(None) == []


async def test_reverb_on_the_master(tools):
    res = await call(tools, "set_effect", effect="reverb", amount=0.4)
    assert res == {"unit": 1, "target": "master", "amount": 0.4, "effect": "reverb", "verified": True, "on": True}
    be = tools.dj.backend
    unit, slot = "[EffectRack1_EffectUnit1]", "[EffectRack1_EffectUnit1_Effect1]"
    assert be._effect_in(slot) == "reverb"
    assert await be.get(unit, "mix") == pytest.approx(0.4)
    assert await be.get(unit, "group_[Master]_enable") == 1 and await be.get(unit, "enabled") == 1

    res = await call(tools, "set_effect", amount=0)
    assert res["on"] is False
    assert await be.get(unit, "group_[Master]_enable") == 0


async def test_effect_falls_back_to_the_stored_order(tools):
    # A Mixxx whose selector follows effects.xml order: the first guess loads the wrong effect,
    # the parameter count gives it away and the second guess is right.
    be = tools.dj.backend
    be.visible_effects = list(reversed(effects.DEFAULT_VISIBLE))
    tools.dj.visible_effects = lambda: effects.DEFAULT_VISIBLE
    res = await call(tools, "set_effect", effect="reverb", target=2, unit=2)
    assert res["verified"] is True
    assert be._effect_in("[EffectRack1_EffectUnit2_Effect1]") == "reverb"
    assert await be.get("[EffectRack1_EffectUnit2]", "group_[Channel2]_enable") == 1


async def test_effect_reports_when_it_cannot_be_confirmed(tools):
    be = tools.dj.backend
    be.visible_effects = [effects.PREFIX + "echo", effects.PREFIX + "bessel4lvmixeq"]
    tools.dj.visible_effects = lambda: effects.DEFAULT_VISIBLE
    res = await tools.call("set_effect", {"effect": "reverb"})
    assert "could not load reverb" in res["error"]
    assert await be.get("[EffectRack1_EffectUnit1_Effect1]", "loaded") == 0


async def test_reusing_a_loaded_effect_needs_one(tools):
    res = await tools.call("set_effect", {"amount": 0.5})
    assert "no effect is loaded" in res["error"]


# -------------------------------------------------------------------- record
async def test_record_start_and_stop(tools):
    assert (await call(tools, "record", action="status"))["recording"] is False
    assert (await call(tools, "record", action="start"))["recording"] is True
    assert (await call(tools, "record", action="start"))["recording"] is True  # already on: no toggle
    assert (await call(tools, "record", action="stop"))["recording"] is False


def test_recordings_dir_comes_from_mixxx_cfg(tmp_path):
    dj = DJ(SimBackend(), Library([]))
    assert dj.recordings_dir() is None
    folder = tmp_path / "Recordings"
    folder.mkdir()
    (tmp_path / "mixxx.cfg").write_text(f"[Master]\nDirectory nope\n[Recording]\nDirectory {folder}\n")
    dj.settings_dir = tmp_path
    assert dj.recordings_dir() == folder


# -------------------------------------------------------------------- mashup
async def test_mashup_syncs_keys_and_lines_up_the_bars(tools):
    res = await call(tools, "mashup", vocal="Heroes", instrumental="Levels", vocal_start_s=9.5)
    assert res["bpm"] == pytest.approx(126.0)
    assert res["key"]["vocal_shift_semitones"] == -1 and res["key"]["vocal_sounds_in"] == "12B"
    assert res["keylock"] is True and res["key"]["fine_tune_semitones"] == 0
    be = tools.dj.backend
    d1, d2 = be.decks[1], be.decks[2]
    assert d1.playing and d2.playing and d1.sync and d2.sync
    assert d2.file_bpm * d2.speed == pytest.approx(126.0)
    assert d2.pitch_adjust == -1
    # The vocal starts on the bar that holds 9.5 s: bars are 4 * 60/127 s long from the first beat.
    bar = 4 * 60 / 127
    assert res["vocal"]["from_s"] == pytest.approx(0.1 + math.floor((9.5 - 0.1) / bar) * bar, abs=0.01)
    assert res["instrumental"]["from_s"] == pytest.approx(0.2, abs=0.01)
    await be.sleep(3.0)
    assert d1.beat_distance() == pytest.approx(d2.beat_distance(), abs=0.03)
    # Whole bars apart: the vocal is ahead by its start bar, nothing else.
    beats1 = (d1.pos - 0.2) / d1.period
    beats2 = (d2.pos - 0.1) / d2.period
    assert (beats2 - beats1) % 4 == pytest.approx(0.0, abs=0.1) or (beats2 - beats1) % 4 == pytest.approx(4.0, abs=0.1)
    assert be.master["crossfader"] == 0


async def test_slowed_and_reverb_mashup(tools):
    res = await call(tools, "mashup", vocal="Heroes", instrumental="Levels", speed_percent=-15, reverb=0.4)
    be = tools.dj.backend
    d1, d2 = be.decks[1], be.decks[2]
    assert res["bpm"] == pytest.approx(107.1) and res["keylock"] is False
    assert not d1.keylock and not d2.keylock
    assert d1.file_bpm * d1.speed == pytest.approx(107.1)
    assert d2.file_bpm * d2.speed == pytest.approx(107.1)
    # With key lock off each deck's pitch follows its own speed; the vocal runs 126/127 slower
    # than the instrumental, so that small detune is tuned out on top of the -1 semitone shift.
    fine = -12 * math.log2(126 / 127)
    assert res["key"]["fine_tune_semitones"] == pytest.approx(fine, abs=0.001)
    assert d2.pitch_adjust == pytest.approx(-1 + fine, abs=0.001)
    assert res["reverb"]["on"] is True and be._effect_in("[EffectRack1_EffectUnit1_Effect1]") == "reverb"
    assert res["warnings"] == ["could not listen to the vocal track, so it starts from its beginning"]


async def test_mashup_brings_the_vocal_in_after_an_intro(tools):
    res = await call(tools, "mashup", vocal="Heroes", instrumental="Levels", intro_bars=2, vocal_start_s=0)
    be = tools.dj.backend
    assert be.decks[1].playing and not be.decks[2].playing
    assert res["vocal"]["enters_after_bars"] == 2
    await tools.jobs.wait(res["job_id"])
    d1, d2 = be.decks[1], be.decks[2]
    assert d2.playing
    # Two bars in (the fast-forwarded test clock is coarse, so allow a beat), and on the beat.
    assert (d1.pos - 0.2) / d1.period == pytest.approx(8.0, abs=1.5)
    assert d1.beat_distance() == pytest.approx(d2.beat_distance(), abs=0.05)


async def test_mashup_can_cue_without_playing_and_shift_the_vocal(tools):
    res = await call(
        tools, "mashup", vocal="Heroes", instrumental="Levels", play=False, vocal_start_s=0,
        vocal_shift_beats=4, instrumental_start_s=30.0, match_key=False, key_shift=2, vocal_volume=0.8,
    )
    be = tools.dj.backend
    assert not be.decks[1].playing and not be.decks[2].playing
    assert res["vocal"]["from_s"] == pytest.approx(0.1 + 4 * 60 / 127, abs=0.01)
    bar = 4 * 60 / 126
    assert res["instrumental"]["from_s"] == pytest.approx(0.2 + round((30.0 - 0.2) / bar) * bar, abs=0.01)
    assert be.decks[2].pitch_adjust == 2 and be.decks[2].volume == pytest.approx(0.8)


async def test_mashup_warns_when_a_key_is_unknown(tools):
    res = await call(tools, "mashup", vocal="Mystery Vocal", instrumental="Levels", vocal_start_s=0)
    assert res["key"]["vocal_shift_semitones"] == 0
    assert any("key is unknown" in w for w in res["warnings"])


async def test_mashup_refuses_tracks_without_bpm_or_a_playing_deck(tools):
    res = await tools.call("mashup", {"vocal": "Spoken Word", "instrumental": "Levels"})
    assert "no BPM" in res["error"]
    await call(tools, "load_track", deck=1, query="Levels", play=True)
    res = await tools.call("mashup", {"vocal_deck": 2, "instrumental_deck": 1})
    assert "error" in res
    res = await tools.call("mashup", {"vocal_deck": 1, "instrumental_deck": 1})
    assert "two different decks" in res["error"]
