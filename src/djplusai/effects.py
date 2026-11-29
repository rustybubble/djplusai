"""Mixxx effect units: which effects exist and where they sit in Mixxx's effect list.

Controllers load an effect into a slot by its *index* in Mixxx's list of visible effects
(``[EffectRack1_EffectUnitN_EffectM],loaded_effect``; 0 is the empty slot). Mixxx does not tell
scripts the name of a loaded effect, so djplusai reads the list from ``effects.xml`` in the
Mixxx settings folder and checks the result by the number of parameters the slot reports.
"""

from __future__ import annotations

import logging
import xml.etree.ElementTree as ET
from pathlib import Path

log = logging.getLogger(__name__)

PREFIX = "org.mixxx.effects."

# Effects djplusai offers by name -> (Mixxx effect id, parameter counts Mixxx may report).
# Mixxx counts knob and button parameters separately in some versions, so several counts can be right.
KNOWN: dict[str, tuple[str, frozenset[int]]] = {
    "reverb": (PREFIX + "reverb", frozenset({4})),
    "echo": (PREFIX + "echo", frozenset({4, 6})),
    "flanger": (PREFIX + "flanger", frozenset()),
    "phaser": (PREFIX + "phaser", frozenset()),
    "bitcrusher": (PREFIX + "bitcrusher", frozenset()),
    "distortion": (PREFIX + "distortion", frozenset()),
    "tremolo": (PREFIX + "tremolo", frozenset()),
    "autopan": (PREFIX + "autopan", frozenset()),
    "filter": (PREFIX + "filter", frozenset()),
    "glitch": (PREFIX + "glitch", frozenset()),
    "pitchshift": (PREFIX + "pitchshift", frozenset()),
}

# What a fresh Mixxx 2.5 writes to effects.xml; used when the file can't be read.
DEFAULT_VISIBLE = [
    PREFIX + name
    for name in (
        "whitenoise", "tremolo", "reverb", "pitchshift", "phaser", "parametriceq", "moogladder4filter",
        "metronome", "linkwitzrileyeq", "loudnesscontour", "graphiceq", "glitch", "flanger", "filter",
        "echo", "distortion", "compressor", "biquadfullkilleq", "threebandbiquadeq", "bitcrusher",
        "bessel8lvmixeq", "bessel4lvmixeq", "balance", "autopan",
    )
]


def visible_effects(settings_dir: Path | str | None) -> list[str]:
    """Effect ids in the order ``effects.xml`` lists them (empty when the file is missing)."""
    if not settings_dir:
        return []
    path = Path(settings_dir) / "effects.xml"
    try:
        root = ET.parse(path).getroot()
    except (OSError, ET.ParseError) as exc:
        log.info("could not read %s: %s", path, exc)
        return []
    node = root.find("VisibleEffects")
    if node is None:
        return []
    return [e.findtext("Id", "").strip() for e in node.findall("Effect") if e.findtext("Id")]


def candidate_indexes(effect_id: str, visible: list[str]) -> list[int]:
    """Slot indexes to try for ``effect_id``, most likely first.

    Mixxx's selector shows the effects in the reverse of the order effects.xml stores them, so
    that index comes first; the stored order is the fallback. Index 0 is the empty slot.
    """
    if effect_id not in visible:
        return []
    i = visible.index(effect_id)
    out = [len(visible) - i, i + 1]
    return list(dict.fromkeys(out))
