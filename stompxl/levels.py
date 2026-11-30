"""Even out loudness across the songs of a set list.

Two ways to know how loud a song is:

- An estimate from the preset's own settings, with no playing: every level
  control on its signal path (block Levels, the volume boost, compressor
  makeup, amp Channel Volume and Drive, the NAM block's Output) plus the
  overall tilt of its EQs and cuts on a typical guitar spectrum. It is a
  guide: it can't hear the guitar, the capture or how hard you play, but it
  explains *why* a preset is loud or soft, which a meter can't.
- A measurement: the browser records the pedal's own USB audio (USB 1/2, what
  the main outputs play) while you play the part you play most in each
  song, and works out its loudness the way broadcast meters do (BS.1770, K-weighted and
  gated). That one is the truth; see static/levels.js.

Either way the fix is the same, and small: one change to each song's Output
block level, so every snapshot moves together and the set plays at one
mixer gain. Snapshots in this app are on/off with shared values, so one
Output level holds across the whole song.

A song's level is its snapshots averaged, leaving out solos (they're meant
to jump out). Measuring, you play the part you play most, usually the chorus.
"""

from __future__ import annotations

import contextlib
import itertools
import math
import re
from typing import Any

from stompxl.helixgen.dataset import ModelCatalog, ModelCatalogError, ModelDefinition

from . import engine, live, xl

#: Changes smaller than this aren't worth a new version: about what an ear
#: notices between songs in a live mix.
MIN_CHANGE_DB = 1.0
#: The Output block's range in this app (xl.IO_PARAMS).
OUTPUT_RANGE = (-60.0, 6.0)
#: A non-solo snapshot this much louder than another is worth a note.
UNEVEN_DB = 3.0
#: A gate threshold above this chops sustain: notes die early and the song
#: sounds softer than its settings say.
HARD_GATE_DB = -40.0

_SOLO = re.compile(r"\b(solo|lead|boost)\b", re.IGNORECASE)

# A typical guitar-through-cab spectrum in octave bands, already weighted the
# way loudness meters weight it (K-weighting: lows count less, upper mids and
# highs a little more). Fractions of the loudness each band carries.
_BANDS = (63, 125, 250, 500, 1000, 2000, 4000, 8000, 16000)
_WEIGHTS = (0.02, 0.07, 0.15, 0.21, 0.21, 0.18, 0.11, 0.04, 0.01)

#: Where Simple EQ's fixed shelves sit (Hz).
_SIMPLE_LOW_SHELF, _SIMPLE_HIGH_SHELF = 150.0, 4000.0
#: Graphic EQ bands by parameter name.
_GRAPHIC = {"31p25Hz": 31.25, "62p5Hz": 62.5, "16kHz": 16000.0}


def _hz(name: str) -> float | None:
    if name in _GRAPHIC:
        return _GRAPHIC[name]
    m = re.fullmatch(r"(\d+(?:p\d+)?)(k?)Hz", name)
    if not m:
        return None
    return float(m.group(1).replace("p", ".")) * (1000.0 if m.group(2) else 1.0)


def _bell(gain: float, f0: float, q: float = 1.0):
    # Width in octaves from Q, as a Gaussian on a log-frequency axis.
    q = max(0.1, q)
    octaves = 2.0 / math.log(2) * math.asinh(1.0 / (2.0 * q))
    sigma = max(0.15, octaves / 2.0)
    return lambda f: gain * math.exp(-(math.log2(f / f0) ** 2) / (2 * sigma ** 2))


def _low_shelf(gain: float, fc: float):
    return lambda f: gain / (1.0 + (f / fc) ** 2)


def _high_shelf(gain: float, fc: float):
    return lambda f: gain * (f / fc) ** 2 / (1.0 + (f / fc) ** 2)


def _low_cut(fc: float):
    return lambda f: -10.0 * math.log10(1.0 + (fc / f) ** 4)


def _high_cut(fc: float):
    return lambda f: -10.0 * math.log10(1.0 + (f / fc) ** 4)


def _nam_high_cut(knob: float | None) -> float:
    """The NAM block's High Cut knob (Sensitivity): 10 is off; lower closes it
    down towards about 2 kHz, on a log scale."""
    k = 1.0 if knob is None else max(0.0, min(1.0, knob))
    return 2000.0 * (20000.0 / 2000.0) ** k


def _loudness_change(curves: list[Any]) -> float:
    """How much louder (dB) a set of EQ curves makes the typical spectrum."""
    if not curves:
        return 0.0
    total = 0.0
    for f, w in zip(_BANDS, _WEIGHTS, strict=True):
        db = sum(c(f) for c in curves)
        total += w * 10 ** (db / 10.0)
    return 10.0 * math.log10(total / sum(_WEIGHTS))


def _num(values: dict[str, Any], name: str, model: ModelDefinition) -> float | None:
    raw = values.get(name)
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        definition = model.parameters.get(name)
        raw = definition.default if definition else None
    return float(raw) if isinstance(raw, (int, float)) and not isinstance(raw, bool) else None


def _default(model: ModelDefinition, name: str) -> float | None:
    d = model.parameters.get(name)
    return float(d.default) if d and isinstance(d.default, (int, float)) else None


def _ratio_db(value: float | None, default: float | None, damp: float = 1.0,
              cap: tuple[float, float] = (-12.0, 8.0)) -> float:
    """A knob against its model's own default, as dB. Line 6's defaults are
    level-matched, so the default is the neutral point."""
    if value is None or not default:
        return 0.0
    return max(cap[0], min(cap[1], damp * 20.0 * math.log10(max(value, 0.02) / default)))


def _eq_curves(model: ModelDefinition, v: dict[str, Any]) -> list[Any]:
    name = model.display_name
    g = lambda p: _num(v, p, model) or 0.0  # noqa: E731
    curves: list[Any] = []
    if name == "Simple EQ":
        curves += [_low_shelf(g("LowGain"), _SIMPLE_LOW_SHELF),
                   _bell(g("MidGain"), _num(v, "MidFreq", model) or 600, 1.0),
                   _high_shelf(g("HighGain"), _SIMPLE_HIGH_SHELF)]
    elif name == "Parametric":
        curves += [_bell(g("LowGain"), _num(v, "LowFreq", model) or 110, _num(v, "LowQ", model) or 0.7),
                   _bell(g("MidGain"), _num(v, "MidFreq", model) or 2000, _num(v, "MidQ", model) or 0.7),
                   _bell(g("HighGain"), _num(v, "HighFreq", model) or 8000, _num(v, "HighQ", model) or 0.7)]
    elif name == "Low/High Shelf":
        curves += [_low_shelf(g("LowGain"), _num(v, "LowFreq", model) or 300),
                   _high_shelf(g("HighGain"), _num(v, "HighFreq", model) or 3000)]
    else:
        for p, d in model.parameters.items():
            if d.display_type == "volume_eq" and (hz := _hz(p)) is not None:
                curves.append(_bell(g(p), hz, 1.4))
    return curves


def _cuts(model: ModelDefinition, v: dict[str, Any]) -> list[Any]:
    """Low and high cuts, against the model's defaults (a cab's own 80 Hz /
    15 kHz are where every song starts, so they count as zero)."""
    curves: list[Any] = []
    for param, make in (("LowCut", _low_cut), ("HighCut", _high_cut)):
        if param not in model.parameters:
            continue
        now, base = _num(v, param, model), _default(model, param)
        if now is None or base is None or abs(now - base) < 1:
            continue
        a, b = make(now), make(base)
        curves.append(lambda f, a=a, b=b: a(f) - b(f))
    return curves


#: A guitar's typical level into a compressor (dBFS) and how much of the
#: static gain reduction counts on average (peaks get squeezed, sustain less).
_COMP_IN_DB, _COMP_AVERAGE = -18.0, 0.4


def _squeeze(model: ModelDefinition, v: dict[str, Any]) -> float:
    """Rough average gain reduction (dB) of a compressor's Threshold and Ratio."""
    thr = _num(v, "Threshold", model) if "Threshold" in model.parameters else None
    if thr is None or "Ratio" not in model.parameters:
        return 0.0
    d = model.parameters["Ratio"]
    raw = v.get("Ratio", d.default)
    ratio = None
    if d.forward_map and str(int(raw)) in d.forward_map:
        with contextlib.suppress(ValueError):
            ratio = float(str(d.forward_map[str(int(raw))]).split(":")[0])
    elif isinstance(raw, (int, float)):
        ratio = float(raw)
    if not ratio or ratio <= 1:
        return 0.0
    mix = _num(v, "Mix", model) if "Mix" in model.parameters else 1.0
    return max(0.0, _COMP_IN_DB - thr) * (1 - 1 / ratio) * _COMP_AVERAGE * (mix or 0.0)


def _block_parts(index: int, spec: dict[str, Any], model: ModelDefinition,
                 v: dict[str, Any]) -> tuple[list[tuple[str, float]], list[Any]]:
    """What one switched-on block adds: named dB parts, and EQ curves."""
    parts: list[tuple[str, float]] = []
    curves: list[Any] = []
    cat = model.category or ""
    name = model.display_name
    title = xl.NAM_TITLE if spec.get("nam") else name

    def level_param(p: str) -> None:
        d = model.parameters.get(p)
        if d is None:
            return
        now, base = _num(v, p, model), _default(model, p)
        if now is None:
            return
        if d.display_type in ("volume", "volume_eq"):
            delta = now - (base or 0.0)
        else:  # a 0-10 knob
            delta = _ratio_db(now, base, damp=0.5, cap=(-8.0, 6.0))
        if abs(delta) >= 0.25:
            parts.append((f"{title} {'Output' if spec.get('nam') else 'Level'}", delta))

    if spec.get("nam"):
        # NAM A2 Lite: Gain is Input, Level is Output; 5.0 is the capture's own
        # (already loudness-normalised) level.
        level_param("Level")
        drive = _num(v, "Gain", model)
        if drive is not None and abs(drive - 0.5) >= 0.05:
            parts.append((f"{title} Input", max(-4.0, min(4.0, 8.0 * (drive - 0.5)))))
        tone = [_low_shelf(12 * ((_num(v, "OscLevel", model) or 0.5) - 0.5), 200),
                _bell(12 * ((_num(v, "OscTone", model) or 0.5) - 0.5),
                      _num(v, "MaxFreq", model) or 650, 0.7),
                _high_shelf(12 * ((_num(v, "Tone", model) or 0.5) - 0.5), 3000),
                _high_cut(_nam_high_cut(_num(v, "Sensitivity", model)))]
        curves += tone
        return parts, curves
    if name == xl.BOOST_MODEL:
        gain = _num(v, "Gain", model) or 0.0
        if abs(gain) >= 0.25:
            parts.append(("Gain block", gain))
        return parts, curves
    if cat == "Amp":
        parts_amp = [
            ("Ch Vol", _ratio_db(_num(v, "ChVol", model), _default(model, "ChVol"))),
            ("Master", _ratio_db(_num(v, "Master", model), _default(model, "Master"), damp=0.5)),
        ]
        drive, base = _num(v, "Drive", model), _default(model, "Drive")
        if drive is not None and base is not None:
            parts_amp.append(("Drive", max(-4.0, min(3.0, 6.0 * (drive - base)))))
        mid, mbase = _num(v, "Mid", model), _default(model, "Mid")
        if mid is not None and mbase is not None:
            parts_amp.append(("Mid", max(-3.0, min(3.0, 4.0 * (mid - mbase)))))
        total = sum(d for _, d in parts_amp)
        if abs(total) >= 0.25:
            detail = ", ".join(f"{n} {d:+.1f}" for n, d in parts_amp if abs(d) >= 0.25)
            parts.append((f"{name} ({detail})", total))
        return parts, curves
    if cat == "Distortion":
        parts.append((f"{name} on", 1.0))
        level_param("Level")
        return parts, curves
    if cat == "Dynamics":
        if "Gate" in name:
            return parts, curves
        level_param("Level")
        squeeze = _squeeze(model, v) - _squeeze(model, {})
        if abs(squeeze) >= 0.25:
            # Less compression than the model's default leaves more level.
            parts.append((f"{name} threshold and ratio", -squeeze))
        if "Level" not in model.parameters and "Gain" in model.parameters:
            makeup = _ratio_db(_num(v, "Gain", model), _default(model, "Gain"), damp=0.5)
            if abs(makeup) >= 0.25:
                parts.append((f"{name} makeup gain", makeup))
        return parts, curves
    if cat == "EQ":
        curves += _eq_curves(model, v)
        curves += _cuts(model, v)
        level_param("Level")
        return parts, curves
    if cat == "Cab":
        curves += _cuts(model, v)
        level_param("Level")
        return parts, curves
    # Everything else (delay, reverb, modulation, wah, pitch): its Level only.
    level_param("Level")
    return parts, curves


def _snapshot_names(tone: dict[str, Any]) -> list[tuple[int, str]]:
    out = []
    for n in range(xl.SNAPSHOT_COUNT):
        snap = tone.get(f"snapshot{n}")
        if isinstance(snap, dict) and snap.get("@valid", True):
            out.append((n, snap.get("@name") or f"Snapshot {n + 1}"))
    return out or [(0, "Snapshot 1")]


def estimate(chain: dict[str, Any], preset: dict[str, Any],
             cat: ModelCatalog | None = None) -> dict[str, Any]:
    """How loud this preset is, in dB against a neutral preset, and why.

    ``{"db", "loudest", "loudest_name", "output_db", "snapshots": [{index,
    name, db, solo, parts: [{what, db}]}], "notes": [str]}``. ``db`` is the
    song's level (its non-solo snapshots averaged as power) and includes the
    Output block.
    """
    cat = cat or engine.catalog()
    tone = preset.get("data", {}).get("tone", {})
    dsp0 = tone.get("dsp0") or {}
    specs = chain.get("blocks") or []
    output_db = float((dsp0.get("outputA") or {}).get("gain", xl.IO_DEFAULTS["output"]["gain"]))
    gate = {**xl.IO_DEFAULTS["input"], **(dsp0.get("inputA") or {})}

    snapshots = []
    for number, snap_name in _snapshot_names(tone):
        values = live._values(preset, number)
        parts: list[tuple[str, float]] = []
        curves: list[Any] = []
        eq_names: list[str] = []
        bands: list[tuple[float, float]] = []
        for key, v in values.items():
            dsp, _, block = key.partition(".")
            if dsp != "dsp0" or not block[5:].isdigit():
                continue
            index = int(block[5:])
            on = v.get(live.ON_KEY, (dsp0.get(block) or {}).get("@enabled", True))
            if on is False:
                continue
            try:
                model = cat.get(specs[index]["model"] if index < len(specs) else v["@model"])
            except (ModelCatalogError, KeyError):
                continue
            spec = specs[index] if index < len(specs) else {}
            v = {**v, live.ON_KEY: True}
            p, c = _block_parts(index, spec, model, v)
            parts += p
            if (model.category or "") == "EQ":
                bands += _cut_bands(model, v)
            if c:
                curves += c
                eq_names.append(xl.NAM_TITLE if spec.get("nam") else model.display_name)
        eq = _loudness_change(curves)
        if abs(eq) >= 0.25:
            parts.append((f"EQ and cuts ({', '.join(dict.fromkeys(eq_names))})", eq))
        if abs(output_db) >= 0.25:
            parts.append(("Output block", output_db))
        total = sum(d for _, d in parts)
        snapshots.append({
            "index": number, "name": snap_name, "db": round(total, 1),
            "solo": bool(_SOLO.search(snap_name)),
            "doubled": _doubled(bands),
            "parts": [{"what": w, "db": round(d, 1)} for w, d in
                      sorted(parts, key=lambda x: -abs(x[1]))],
        })

    regular = [s for s in snapshots if not s["solo"]] or snapshots
    loudest = max(regular, key=lambda s: s["db"])
    quietest = min(regular, key=lambda s: s["db"])
    # The song's level: its regular snapshots averaged as power, so a loud
    # verse counts as much as a loud chorus and one odd bridge doesn't rule.
    song_db = 10 * math.log10(sum(10 ** (s["db"] / 10) for s in regular) / len(regular))
    notes = []
    boosted = [s["name"] for s in regular
               if any(p["what"] == "Gain block" and p["db"] > 0 for p in s["parts"])]
    if boosted:
        notes.append(f"The volume boost (Gain block) is on in {_names(boosted)}. It's meant "
                     "for solos; on there it makes the song hot.")
    if loudest["db"] - quietest["db"] >= UNEVEN_DB:
        notes.append(f"{loudest['name']} is about {loudest['db'] - quietest['db']:.0f} dB louder "
                     f"than {quietest['name']}: check what switches on there.")
    if gate.get("noiseGate") and float(gate.get("threshold", -96)) > HARD_GATE_DB:
        notes.append(f"The input gate at {float(gate['threshold']):g} dB chops sustain, so this "
                     "song sounds softer than its settings say. Try about -55 dB.")
    doubled = sorted({d for s in regular for d in s.pop("doubled", [])})
    for s in snapshots:
        s.pop("doubled", None)
    notes += doubled
    eq_cut = next((p["db"] for p in loudest["parts"] if p["what"].startswith("EQ and cuts")), 0.0)
    if eq_cut <= -4 and not doubled:
        notes.append(f"The EQ takes about {-eq_cut:.0f} dB off overall with nothing added back: "
                     "raise its Level, or let leveling do it.")
    return {"db": round(song_db, 1), "loudest": loudest["index"], "loudest_name": loudest["name"],
            "output_db": output_db, "snapshots": snapshots, "notes": notes}


def _names(items: list[str]) -> str:
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1]


def _cut_bands(model: ModelDefinition, v: dict[str, Any]) -> list[tuple[float, float]]:
    """(frequency, gain) of each EQ band set to cut at least 3 dB."""
    pairs = {"Simple EQ": [("MidFreq", "MidGain")],
             "Parametric": [("LowFreq", "LowGain"), ("MidFreq", "MidGain"), ("HighFreq", "HighGain")],
             "Low/High Shelf": []}.get(model.display_name)
    out = []
    if pairs is None:
        for p, d in model.parameters.items():
            if d.display_type == "volume_eq" and (hz := _hz(p)) is not None:
                pairs = pairs or []
                out.append((hz, _num(v, p, model) or 0.0))
    else:
        out = [(_num(v, f, model) or 0.0, _num(v, g, model) or 0.0) for f, g in pairs]
    return [(f, g) for f, g in out if f > 0 and g <= -3]


def _doubled(bands: list[tuple[float, float]]) -> list[str]:
    """A note for each frequency cut twice (bands within a third of an octave)."""
    notes = []
    bands = sorted(bands)
    for (f1, g1), (f2, g2) in itertools.pairwise(bands):
        if f2 / f1 <= 2 ** (1 / 3):
            notes.append(f"{f1:.0f} Hz is cut twice ({g1:g} and {g2:g} dB, about "
                         f"{g1 + g2:.0f} dB together). One cut of 4-5 dB is usually enough.")
    return notes


def _median(values: list[float]) -> float:
    s = sorted(values)
    n = len(s)
    return s[n // 2] if n % 2 else (s[n // 2 - 1] + s[n // 2]) / 2


def plan(songs: list[dict[str, Any]], *, reference: int | None = None,
         measured: dict[int, float] | None = None) -> dict[str, Any]:
    """What to change on each song's Output so the set plays level.

    ``songs``: ``[{song_id, title, version_id, estimate}]`` in set order.
    ``measured``: song id to measured loudness (LUFS); a song measured wins
    over its estimate, and when two or more are measured only measured songs
    are compared (an estimate and a meter don't share a zero).
    ``reference``: a song id to match; otherwise the middle of the set, which
    keeps every change as small as it can be.
    """
    measured = measured or {}
    use_meter = sum(1 for s in songs if s["song_id"] in measured) >= 2
    rows = []
    for s in songs:
        if use_meter and s["song_id"] in measured:
            level, source = float(measured[s["song_id"]]), "measured"
        elif use_meter:
            level, source = None, "not measured"
        else:
            level, source = float(s["estimate"]["db"]), "estimate"
        rows.append({**s, "level": level, "source": source})
    levels = [r["level"] for r in rows if r["level"] is not None]
    target = None
    if levels:
        ref = next((r for r in rows if r["song_id"] == reference and r["level"] is not None), None)
        target = ref["level"] if ref else _median(levels)
    for r in rows:
        r["offset"] = None if r["level"] is None else round(r["level"] - target, 1)
        r["change"] = 0.0
        if r["offset"] is None or abs(r["offset"]) < MIN_CHANGE_DB:
            continue
        now = float(r["estimate"]["output_db"])
        to = max(OUTPUT_RANGE[0], min(OUTPUT_RANGE[1], round((now - r["offset"]) * 2) / 2))
        r["change"] = round(to - now, 1)
        r["output_to"] = to
        if abs(to - (now - r["offset"])) > 0.3:
            r["short"] = (f"Needs {-r['offset']:+.1f} dB but the Output block stops at "
                          f"{OUTPUT_RANGE[1]:+g} dB: raise a Level inside the preset too.")
    return {"rows": rows, "target": target, "source": "measured" if use_meter else "estimate"}
