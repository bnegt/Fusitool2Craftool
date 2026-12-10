"""Double-check a written ``.camtools`` file against the Fusion source.

The file is read back from disk and every tool is compared with the Fusion
entry it came from, recomputing the expected values straight from Fusion's
fields (unit scaling included). This catches anything lost or changed
between reading, converting and writing.
"""

from __future__ import annotations

import json
import math
from pathlib import Path

from .convert import INCH, KINDS, MATERIALS, PLUNGE_FED, Conversion, dovetail_flank_meets, is_flat_bottom, presets_of

TOL = 1e-3  # mm / rpm, after rounding to 6 decimals


def verify_file(path: str | Path, conversion: Conversion) -> list[str]:
    """Return a list of problems; empty means the file matches its source."""
    problems: list[str] = []
    try:
        doc = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        return [f"cannot read back {path}: {e}"]

    if doc.get("format") != "camcraft-tools":
        problems.append(f"format is {doc.get('format')!r}, not 'camcraft-tools'")
    if doc.get("units") != "mm":
        problems.append(f"units are {doc.get('units')!r}, not 'mm'")
    tools = doc.get("tools")
    if not isinstance(tools, list):
        return problems + ["no tools list in the file"]

    expected_count = conversion.input_tools - len(conversion.skipped)
    if len(tools) != expected_count:
        problems.append(
            f"file holds {len(tools)} tools, expected {expected_count} "
            f"({conversion.input_tools} in Fusion - {len(conversion.skipped)} skipped)"
        )

    left = [t.get("name") for t in tools if (t.get("definition") or {}).get("cutter_hand") == "left"]
    if left and not (isinstance(doc.get("version"), int) and doc["version"] >= 7):
        # an older reader would drop the key and post the cutter M3 (#41)
        problems.append(f"file says version {doc.get('version')!r}, but '{left[0]}' is a left-hand cutter (needs 7)")

    holes = [t.get("name") for t in tools if (t.get("definition") or {}).get("kind") in ("reamer", "counterbore")]
    if holes and not (isinstance(doc.get("version"), int) and doc["version"] >= 9):
        # an older reader would refuse the kind word, not the version (#9)
        problems.append(f"file says version {doc.get('version')!r}, but '{holes[0]}' is a reamer or counterbore (needs 9)")

    names = [t.get("name") for t in tools]
    for n in {n for n in names if names.count(n) > 1}:
        problems.append(f"tool name '{n}' appears more than once")

    for t in tools:
        name = t.get("name")
        source = conversion.sources.get(name)
        if source is None:
            problems.append(f"'{name}' has no Fusion source tool")
            continue
        problems.extend(f"{name}: {p}" for p in compare(t.get("definition") or {}, source, conversion.options))
    return problems


def compare(d: dict, entry: dict, options=None) -> list[str]:
    """Differences between one written definition and its Fusion entry.

    With the conversion's ``options``, an rpm or feed Fusion does not state
    must be exactly the default those options give; without them, any.
    """
    out: list[str] = []
    unit = INCH if str(entry.get("unit", "")).lower() in ("inches", "inch", "in") else 1.0
    g = entry.get("geometry") or {}
    ftype = str(entry.get("type", "")).lower()
    if ftype.startswith("turning "):
        return _compare_lathe(d, entry, options)

    hand = "left" if g.get("HAND") is False and ftype != "tap left hand" else None
    if d.get("cutter_hand") != hand:
        out.append(f"cutter_hand is {d.get('cutter_hand')!r}, Fusion's HAND says {hand or 'right'} (#41)")

    def check(field: str, expected, fusion_key: str) -> None:
        if expected is None:
            return
        got = d.get(field)
        if not isinstance(got, (int, float)) or not math.isclose(got, expected, abs_tol=TOL, rel_tol=1e-6):
            out.append(f"{field} is {got}, Fusion {fusion_key} gives {round(expected, 6)}")

    def f(key):
        v = g.get(key)
        return float(v) * unit if isinstance(v, (int, float)) and not isinstance(v, bool) else None

    tapered = ftype == "tapered mill" and bool(g.get("TA"))
    formed = ftype in ("form mill", "radius mill") and d.get("kind") == "form_mill"  # #11
    if tapered:
        out.extend(_tapered_problems(d, f, float(g["TA"]), check))
    elif formed:
        out.extend(_form_mill_problems(d, entry, f, check))
    else:
        check("diameter", f("DC"), "DC")
        if d.get("tip_form") or d.get("tip_diameter"):
            out.append(f"tip form {d.get('tip_form')!r} on a Fusion {ftype}")
    flute, flute_key = f("LCF"), "LCF"
    body_end = None
    if ftype in ("slot mill", "lollipop mill", "dovetail mill"):
        # undercut: the neck is the wider of the shaft / shoulder diameters
        necks = [v for v in (f("SFDM"), f("shoulder-diameter")) if v]
        split = _undercut_neck(entry)
        if split:
            # as wide as the head, or a wider shaft: the narrow start of the shaft (#27, #43)
            necks, body_end = [2 * split[0]], split[1]
            check("shank_d", necks[0], "shaft segments")
        elif necks:
            check("shank_d", max(necks), "max(SFDM, shoulder-diameter)")
        if ftype == "lollipop mill" and necks and flute is not None and f("DC"):
            r, sr = f("DC") / 2, max(necks) / 2
            meet = r + math.sqrt(max(r * r - sr * sr, 0.0))  # where the neck leaves the ball
            if flute > meet:
                flute, flute_key = meet, "LCF capped where the neck leaves the ball"
        ta = g.get("TA")
        if ftype == "dovetail mill" and _is_num(ta):
            check("corner_r", f("RE") or 0.0, "RE")  # both at the widest point (NeoTech/Camcraft#4004)
            check("tip_angle", 90.0 - ta, "90 - TA")  # Fusion: off the axis; CamCraft: off the bottom
            if necks and flute is not None and f("DC") and 0 < ta < 90:
                top = dovetail_flank_meets(f("DC"), f("RE") or 0.0, ta, max(necks) / 2)  # flank meets the neck
                if flute > top:
                    flute, flute_key = top, "LCF capped where the flank meets the neck"
    elif ftype != "form mill" and _undercut_neck(entry):
        split = _undercut_neck(entry)
        check("shank_d", 2 * split[0], "shoulder / shaft segments")
        body_end = split[1]
    elif f("SFDM") and ftype != "form mill" and not (ftype == "thread mill" and flute is None):
        check("shank_d", f("SFDM"), "SFDM")
    if ftype == "form mill":
        if not formed:
            out.extend(_form_thread_problems(d, entry, f, check))
        flute = None
    check("flute_len", flute, flute_key)
    body = body_end or f("LB") or f("OAL")
    single = ftype == "thread mill" and flute is None and g.get("NT") == 1
    if single:
        out.extend(_single_form_problems(d, g, f, check, body))
    elif ftype == "slot mill" and body is not None and flute is not None and -1e-6 <= body - flute < 0.001:
        # a bare saw blade (#31): CamCraft needs a neck over 0, so 1 um of it
        if not (_is_num(d.get("shank_len")) and 0 < d["shank_len"] <= 0.001 + 1e-9):
            out.append(f"shank_len is {d.get('shank_len')}, a blade without a shank needs 0.001")
    elif body is not None and flute is not None:
        check("shank_len", max(body - flute, 0.0), f"LB - {flute_key}")

    nof = g.get("NOF")
    if isinstance(nof, (int, float)) and float(nof).is_integer() and 1 <= nof <= 32:
        if d.get("flutes") != int(nof):
            out.append(f"flutes is {d.get('flutes')}, Fusion NOF gives {int(nof)}")

    base_kind = KINDS.get(ftype)
    allowed = {base_kind}
    if base_kind in ("end_mill", "ball_nose", "bull_nose"):
        # a corner radius moves an end mill to bull nose; a rounded ball
        # radius a ball to bull nose; a radius of (about) D/2 makes a ball
        allowed |= {"bull_nose", "ball_nose"}
    if base_kind == "t_slot":
        allowed.add("keyseat")  # named keyseat / Woodruff in the description
    if base_kind == "drill" and _is_num(g.get("SIG")) and is_flat_bottom(float(g["SIG"])):
        allowed = {"end_mill"}  # CamCraft drills need a point (#17)
        if d.get("tip_angle") or d.get("corner_r"):
            out.append("a flat bottom drill must be a flat end mill (tip angle and corner radius 0)")
    if base_kind == "drill" and _is_num(g.get("SIG")) and 0 < round(g["SIG"], 6) <= 60:
        allowed = {"taper"}  # CamCraft drills need a point over 60 degrees (#31)
        check("tip_angle", float(g["SIG"]), "SIG")
    if ftype == "corner chamfer end mill":
        # an inscribed corner radius, or a sharp corner without chamfer numbers (#18)
        w, a = f("chamfer-width"), g.get("chamfer-angle")
        usable = w is not None and w > 0 and _is_num(a) and 0 < a < 90
        allowed = {"bull_nose"} if usable else {"end_mill"}
        legs = (w * math.tan(math.radians(a)), w / math.tan(math.radians(a))) if usable else (0.0,)
        check("corner_r", min(legs), "chamfer (shorter leg)")
    if single:
        allowed = {"thread_mill_single"}
    if ftype == "form mill":
        desc = str(entry.get("description", "")).lower()
        if "thread mill" in desc or "threadmill" in desc:
            allowed = {"thread_mill", "thread_mill_single"}  # a thread mill stored as a form mill (#37, #47)
        else:
            allowed = {"form_mill"}  # #11
    if ftype == "radius mill":
        allowed = {"form_mill"}  # #11
    if tapered:
        allowed = {"taper"}
    elif ftype == "tapered mill":  # no taper angle: a straight cutter (#10)
        re_, dc = f("RE") or 0.0, f("DC") or 0.0
        allowed = {"end_mill"} if not re_ else {"ball_nose"} if re_ >= dc / 2 * (1 - 1e-6) else {"bull_nose"}
        check("corner_r", min(re_, dc / 2), "RE")
    if d.get("kind") not in allowed:
        out.append(f"kind is {d.get('kind')!r}, Fusion type '{ftype}' gives {base_kind!r}")

    if ftype == "chamfer mill" and isinstance(g.get("TA"), (int, float)):
        check("tip_angle", 2 * g["TA"], "2 x TA")
    if ftype == "counter sink" and isinstance(g.get("SIG"), (int, float)):
        check("tip_angle", float(g["SIG"]), "SIG")
    if ftype.startswith("tap"):
        check("pitch", f("TP"), "TP")
        hand = "left" if ftype == "tap left hand" else None
        if d.get("thread_hand") != hand:
            out.append(f"thread_hand is {d.get('thread_hand')!r}, Fusion type says {hand or 'right'}")

    out.extend(_holder_problems(d, entry, options))
    out.extend(_body_problems(d, entry))

    number = (entry.get("post-process") or {}).get("number")
    if isinstance(number, (int, float)) and number > 0 and d.get("number") != int(number):
        out.append(f"number is {d.get('number')}, Fusion tool number is {int(number)}")

    if (presets_of(entry) or options is not None) and _matching_preset(entry, d, options) is None:
        out.append(f"rpm {d.get('rpm')} / feed {d.get('feed')} match no Fusion preset or default")

    rows = d.get("cutting_data") or []
    words = [r.get("material") for r in rows]
    for w in sorted({w for w in words if words.count(w) > 1}):
        out.append(f"cutting data names {w} twice")
    for r in rows:
        if r.get("material") not in MATERIALS + ("unknown",):
            out.append(f"cutting data material {r.get('material')!r} is not a CamCraft material")
        elif _matching_preset(entry, {**d, "rpm": r.get("rpm"), "feed": r.get("feed")}, options) is None:
            out.append(f"cutting data for {r['material']}: rpm {r.get('rpm')} / feed {r.get('feed')} "
                       f"match no Fusion preset")
    return out


def _compare_lathe(d: dict, entry: dict, options=None) -> list[str]:
    """A lathe tool (#2) against its Fusion entry, recomputed from Fusion's fields."""
    out: list[str] = []
    inch = str(entry.get("unit", "")).lower() in ("inches", "inch", "in")
    unit = INCH if inch else 1.0
    g, h, s = entry.get("geometry") or {}, entry.get("holder") or {}, entry.get("setup") or {}
    ftype = str(entry.get("type", "")).lower()

    def f(src, key):
        return float(src[key]) * unit if _is_num(src.get(key)) and src[key] > 0 else 0.0

    def check(field, expected, why):
        if not _close(d.get(field), expected):
            out.append(f"{field} is {d.get(field)}, Fusion {why} gives {round(expected, 6)}")

    kind = {"turning general": "turning", "turning boring": "bore",
            "turning grooving": "groove", "turning threading": "thread"}.get(ftype)
    if d.get("kind") != kind:
        out.append(f"kind is {d.get('kind')!r}, Fusion type '{ftype}' gives {kind!r}")
    shank = max(f(h, "W"), f(h, "H"))
    head, oal = f(h, "LH"), f(h, "OAL")
    if kind == "bore":
        tip = f(h, "CW")  # from the bar's axis
        check("diameter", tip + shank / 2 if tip >= shank / 2 else 2 * tip, "CW + W/2")
        check("shank_d", max(tip + shank / 2, shank), "CW + W/2")
        # whatever the numbers: CamCraft's bar must cover the real one
        a, b = d.get("diameter") or 0, d.get("shank_d") or 0
        if max(b, (a + b) / 2) < tip + shank / 2 - TOL or max(0, (b - a) / 2) < shank / 2 - tip - TOL:
            out.append("the boring bar's body is smaller than Fusion's bar")
    else:
        check("diameter", shank, "max(W, H)")
        check("shank_d", shank, "max(W, H)")
    check("flute_len", head, "LH")
    check("shank_len", max(oal - head, 0.0) if kind == "bore" else 0.0, "OAL - LH (a bar) or the head alone")
    if d.get("holder_d") != 0 or d.get("holder_len") != 0 or "body" in d:
        out.append("a lathe tool must have no spindle holder")

    nose = f(g, "INSD") / 2 if str(g.get("SC", "")).upper() == "R" else f(g, "RE")
    check("nose_radius", nose if kind in ("turning", "bore") else 0.0, "RE (round insert: INSD/2)")
    width = {"groove": f(g, "tool_grooveWidth"), "thread": 0.866 * f(g, "TP")}.get(kind, 0.0)
    check("width", width, "tool_grooveWidth / 0.866 x TP")
    check("tip_angle", float(g.get("thread-profile-angle") or 0) if kind == "thread" else 0.0, "thread-profile-angle")

    usual = s.get("HAND") is True and str(s.get("compensation", "")).lower() == "tip tangent"
    key = (kind, s.get("angle"), str(h.get("HAND", "")).upper())
    code = {("turning", 0, "R"): 2, ("turning", 0, "L"): 1, ("bore", 90, "R"): 3}.get(key) if usual else None
    if d.get("orientation") != code:
        out.append(f"orientation is {d.get('orientation')}, Fusion's hand and setup give {code}")

    number = (entry.get("post-process") or {}).get("number")
    if _is_num(number) and number > 0 and d.get("number") != int(number):
        out.append(f"number is {d.get('number')}, Fusion tool number is {int(number)}")
    if d.get("cutting_data"):
        out.append("a lathe tool must have no material rows")
    if options is not None and not any(
            _lathe_speeds_match(d, p, kind, unit, f(g, "TP"), options) for p in presets_of(entry) or [{}]):
        out.append(f"rpm {d.get('rpm')} / feed {d.get('feed')} / turning {d.get('turning')} "
                   f"match no Fusion preset or default")
    return out


def _lathe_speeds_match(d: dict, p: dict, kind: str, unit: float, pitch: float, options) -> bool:
    def num(key):
        return float(p[key]) if _is_num(p.get(key)) and p[key] > 0 else 0.0

    n, vc = num("n"), num("v_c") * (0.3048 if unit == INCH else 1.0)
    fn, vf = num("f_n") * unit, num("v_f") * unit
    flag = p.get("use-constant-surface-speed")
    css = vc > 0 and (flag is True or (flag is None and not n))
    on_work = vc * 1000 / (math.pi * options.turning_d)
    if options.max_rpm:
        on_work = min(on_work, options.max_rpm)
    on_work = max(round(on_work), 1)
    if n and (not css or kind == "thread"):
        rpm = n
    elif vc:
        rpm = on_work
    else:
        rpm = _expected_default(options, kind, "rpm", options.turning_d, None, 0)
    if not _close(d.get("rpm"), rpm):
        return False
    turning = None
    if kind == "thread":
        feed = rpm * pitch
    elif fn and (p.get("use-feed-per-revolution") is not False or not vf):
        feed = fn * rpm
        if css:
            turning = {"vc": vc, "feed_per_rev": fn}
            if options.max_rpm:
                turning["max_rpm"] = options.max_rpm
    else:
        feed = vf or _expected_default(options, kind, "feed", options.turning_d, None, rpm)
    got = d.get("turning")
    if (got is None) != (turning is None):
        return False
    if turning and (set(got) != set(turning) or not all(
            _is_num(got[k]) and math.isclose(got[k], turning[k], rel_tol=1e-4, abs_tol=1e-6) for k in turning)):
        return False
    return _close(d.get("feed"), feed)


def _tapered_problems(d: dict, f, ta: float, check) -> list[str]:
    """A tapered mill's cone and tip (#10), from where its outline has to run.

    The cone goes through Fusion's DC at the tip and opens TA a side. At
    every height the written cutter must be at least as wide, and the tip
    must touch the bottom and the cone.
    """
    out: list[str] = []
    dc, re_, lcf = f("DC") or 0.0, f("RE") or 0.0, f("LCF") or 0.0
    slope = math.tan(math.radians(ta))
    check("tip_angle", 2 * ta, "2 x TA")
    # the tangent length from a corner to a fillet is R / tan(half the corner's inside angle)
    need = re_ * math.tan(math.radians(45 - ta / 2))
    form, start = d.get("tip_form"), dc / 2
    fits = dc / 2 / math.tan(math.radians(45 - ta / 2))  # the ball tangent to Fusion's cone
    named_ball = abs(re_ - dc / 2) <= 0.02 * dc / 2 and fits <= 1.2 * re_ and need < dc / 2 - 1e-3
    check("corner_r", fits if named_ball else re_, "ball that fits the cone" if named_ball else "RE")
    if named_ball:
        if form != "ball" or d.get("tip_diameter"):
            out.append(f"tip is {form!r} ({d.get('tip_diameter')} mm), Fusion's RE is half of DC: a ball")
    elif re_ and need >= dc / 2 - 1e-3:
        if form != "ball" or d.get("tip_diameter"):
            out.append(f"tip is {form!r} ({d.get('tip_diameter')} mm), Fusion's RE leaves no flat: a ball")
        start = max(start, need)
    else:
        if form != "flat":
            out.append(f"tip is {form!r}, Fusion's RE leaves a flat of {round(dc - 2 * need, 4)} mm")
        check("tip_diameter", dc, "DC")
    check("diameter", 2 * (start + lcf * slope), "DC + 2 x LCF x tan TA")
    return out


def _outline(entry: dict, arcs: bool = False) -> list[tuple[float, float]]:
    """A form mill's outline from the tip up as (z, r) in mm.

    Arcs as their chords, or with ``arcs`` along the arc in steps of at
    most 1 degree (they sag under 4e-5 of their radius).
    """
    unit = INCH if str(entry.get("unit", "")).lower() in ("inches", "inch", "in") else 1.0
    line: list[tuple[float, float]] = []
    for seg in (entry.get("geometry") or {}).get("profile") or []:
        r, z = seg["end"]
        if line and z * unit < line[-1][0] - 1e-4:
            break
        if arcs and line and seg.get("arc"):
            # Fusion's plane is (r, z), counterclockwise there with "ccw"
            cr, cz = (v * unit for v in seg["center"])
            (az, ar), (bz, br) = line[-1], (z * unit, r * unit)
            t0, t1 = math.atan2(az - cz, ar - cr), math.atan2(bz - cz, br - cr)
            turn = (t1 - t0) % (2 * math.pi) if seg.get("ccw") else -((t0 - t1) % (2 * math.pi))
            rad = (math.hypot(az - cz, ar - cr) + math.hypot(bz - cz, br - cr)) / 2
            n = max(2, math.ceil(abs(math.degrees(turn))))
            line += [(cz + rad * math.sin(t0 + turn * i / n), cr + rad * math.cos(t0 + turn * i / n)) for i in range(1, n)]
        line.append((z * unit, r * unit))
    return line


def _outline_above(entry: dict, start: float, arcs: bool = False) -> list[tuple[float, float, float]]:
    """The outline from ``start`` to LB as (height, lower, upper radius)."""
    unit = INCH if str(entry.get("unit", "")).lower() in ("inches", "inch", "in") else 1.0
    body = float((entry.get("geometry") or {}).get("LB") or 0) * unit
    out = []
    for (z0, r0), (z1, r1) in zip(line := _outline(entry, arcs), line[1:]):
        a, b = max(z0, start), min(z1, body)
        if b - a > 1e-5:
            out.append((b - a, r0 + (r1 - r0) * (a - z0) / (z1 - z0), r0 + (r1 - r0) * (b - z0) / (z1 - z0)))
    return out


def _single_tooth_problems(d: dict, line: list[tuple[float, float]], dc: float, flute: float) -> list[str]:
    """One tooth (#47): its crest bounds the finest pitch, its height the coarsest.

    Measured by the tooth's width at three depths: a 60 degree tooth gains
    2 tan 30 for every mm of depth, and what is left at the crest is the flat.
    """
    out: list[str] = []
    cross = lambda level, up: [z0 + (z1 - z0) * (level - r0) / (r1 - r0)  # noqa: E731
                               for (z0, r0), (z1, r1) in zip(line, line[1:]) if z0 < flute - 1e-9
                               and (r0 < level <= r1 if up else r1 < level <= r0)]
    steps = [(r0, r1) for (_, r0), (_, r1) in zip(line, line[1:])]
    feet = [r0 for r0, r1 in steps if abs(r1 - dc / 2) < 2e-3 and r0 < r1 - 2e-3][:1]
    feet += [r1 for r0, r1 in steps if abs(r0 - dc / 2) < 2e-3 and r1 < r0 - 2e-3][:1]
    if len(feet) < 2:
        return ["a single-form thread mill is written, but the outline has no tooth"]
    height = dc / 2 - max(feet)
    flats = []
    for part in (0.2, 0.5, 0.8):
        up, down = cross(dc / 2 - part * height, True), cross(dc / 2 - part * height, False)
        if len(up) != 1 or len(down) != 1:
            return [f"a single-form thread mill is written for {len(up)} teeth"]
        flats.append(down[0] - up[0] - 2 * part * height * math.tan(math.radians(30)))
    if max(flats) - min(flats) > 5e-3 + 0.01 * height:
        out.append("the outline's tooth is not of the 60 degree form")
    coarsest, finest = d.get("pitch") or 0.0, d.get("pitch_min") or 0.0
    if abs(0.5413 * coarsest - height) > 2.5e-3:
        out.append(f"pitch is {coarsest}, the outline's {round(height, 4)} mm tooth is for {round(height / 0.5413, 4)}")
    if finest < max(8 * max(flats), 0.2) - 1.5e-2 or finest > max(8 * max(flats), 0.2) + 1.5e-2:
        out.append(f"pitch_min is {finest}, the outline's {round(max(flats), 4)} mm crest gives {round(max(8 * max(flats), 0.2), 4)}")
    return out


def _form_thread_problems(d: dict, entry: dict, f, check) -> list[str]:
    """A thread mill stored as a form mill (#37), by where its outline crosses the flanks."""
    out: list[str] = []
    line, dc, pitch = _outline(entry), f("DC") or 0.0, d.get("pitch") or 0.0
    flute, shank = d.get("flute_len") or 0.0, d.get("shank_len") or 0.0
    check("tip_angle", 60.0, "60 degree flanks")
    if pitch <= 0 or not line:
        return out + [f"pitch is {pitch}, or Fusion has no outline"]

    def rises(level: float) -> list[float]:
        return [z0 + (z1 - z0) * (level - r0) / (r1 - r0) for (z0, r0), (z1, r1) in zip(line, line[1:])
                if r0 < level <= r1 and z0 < flute]

    high, low = rises(dc / 2 - 0.1 * pitch), rises(dc / 2 - 0.45 * pitch)
    # the collar or shank above the teeth may rise past the level once more
    last = max((z for z, r in line if abs(r - dc / 2) < 2e-3 and z <= flute), default=0.0)
    high, low = [z for z in high if z <= last + 1e-6], [z for z in low if z <= last + 1e-6]
    if d.get("kind") == "thread_mill_single":
        out.extend(_single_tooth_problems(d, line, dc, flute))
    elif len(high) < 2 or any(abs(b - a - pitch) > max(3e-3, 1.5e-3 * pitch) for a, b in zip(high, high[1:])):
        out.append(f"pitch is {pitch}, the outline's flanks are {[round(b - a, 4) for a, b in zip(high, high[1:])][:4]} apart")
    if d.get("kind") != "thread_mill_single" and len(low) != len(high) or any(abs(a - b - 0.35 * pitch * math.tan(math.radians(30))) > 0.01 * pitch + 2e-3
                                    for a, b in zip(high, low)):
        out.append("the outline has no 60 degree teeth of CamCraft's height")
    if flute < (f("LCF") or 0.0) - TOL:
        out.append(f"flute_len is {flute}, under Fusion's LCF {round(f('LCF'), 4)}")
    falls = [z1 for (z0, r0), (z1, r1) in zip(line, line[1:]) if abs(r0 - dc / 2) < 2e-3 and r1 < r0 - 2e-3 and z0 <= last + 1e-6]
    if falls and flute < max(falls) - TOL:
        out.append(f"flute_len is {flute}, the last tooth ends at {round(max(falls), 4)}")
    z = flute
    for h, lo, up in _outline_above(entry, flute):
        for t in (0.0, 0.5, 1.0):
            if z + h * t <= flute + shank - 1e-6 and lo + (up - lo) * t > (d.get("shank_d") or 0.0) / 2 + 1e-3:
                out.append(f"the neck is {d.get('shank_d')} mm, the outline {round(2 * (lo + (up - lo) * t), 4)} at {round(z + h * t, 3)}")
                break
        z += h
    return out


def _form_mill_problems(d: dict, entry: dict, f, check) -> list[str]:
    """A form or radius mill as CamCraft's drawn outline (#11).

    The written ``[z, r, arc]`` points, arcs drawn by the spun profile's
    law, must follow Fusion's outline: its ``profile`` along the arcs, or
    a radius mill's pilot of DC, quarter circle of RE and LCF. Both are
    drawn in steps of at most 1 degree, and every point of each lies within
    2 um of the other outline (measured across it, not at one height: where
    the outline runs nearly flat a sliver of height is a lot of radius).
    Above the flutes, the neck covers Fusion's outline as far as it reaches.
    """
    out: list[str] = []
    form = d.get("form")
    pts = form.get("points") if isinstance(form, dict) else None
    if not (isinstance(pts, list) and len(pts) >= 2 and all(
            isinstance(q, list) and len(q) == 3 and all(_is_num(v) for v in q) for q in pts)):
        return ["a form mill without a valid form outline ([z, r, arc] points)"]
    if set(form) != {"points"}:
        out.append(f"the form outline states {sorted(set(form) - {'points'})}: Fusion states no pilot or preset")
    if pts[0][:2] != [0, 0] or any(b[0] < a[0] for a, b in zip(pts, pts[1:])):
        return out + ["the form outline must start at z 0, r 0 and climb"]
    check("diameter", 2 * max(q[1] for q in pts), "the outline's widest")
    check("flute_len", pts[-1][0], "the outline's top")
    flute, ftype = pts[-1][0], str(entry.get("type", "")).lower()

    written: list[tuple[float, float]] = [(0.0, 0.0)]
    for a, b in zip(pts, pts[1:]):
        if a[2]:
            dz, dr = b[0] - a[0], b[1] - a[1]
            chord, rad = math.hypot(dz, dr), abs(a[2])
            back = math.sqrt(max(rad * rad - chord * chord / 4, 0.0))
            s = 1.0 if a[2] > 0 else -1.0  # the centre is behind the chord of a convex arc
            cz, cr = a[0] + dz / 2 + s * back * dr / chord, a[1] + dr / 2 - s * back * dz / chord
            t0, t1 = math.atan2(a[0] - cz, a[1] - cr), math.atan2(b[0] - cz, b[1] - cr)
            turn = (t1 - t0 + math.pi) % (2 * math.pi) - math.pi  # the minor arc
            n = max(2, math.ceil(abs(math.degrees(turn))))
            written += [(cz + rad * math.sin(t0 + turn * i / n), cr + rad * math.cos(t0 + turn * i / n))
                        for i in range(1, n)]
        written.append((b[0], b[1]))

    if ftype == "radius mill":
        dc, re_, tip, lcf = f("DC") or 0.0, f("RE") or 0.0, f("tip-length") or 0.0, f("LCF") or 0.0
        fusion = [(0.0, 0.0), (0.0, dc / 2), (tip, dc / 2)]
        fusion += [(tip + re_ * math.sin(math.radians(i)), dc / 2 + re_ - re_ * math.cos(math.radians(i)))
                   for i in range(1, 91)]
        fusion.append((lcf, dc / 2 + re_))
        check("flute_len", lcf, "LCF")
    else:
        lcf = f("LCF") or 0.0
        if abs(flute - lcf) > 1e-3 + TOL:
            out.append(f"flute_len is {flute}, Fusion LCF gives {round(lcf, 6)}")
        # up to the written top: a step in there is the neck, one out is the cutter's
        fusion = []
        for q in _outline(entry, arcs=True):
            if fusion and q[0] > flute + 1e-9:
                (z0, r0) = fusion[-1]
                fusion.append((flute, r0 + (q[1] - r0) * (flute - z0) / (q[0] - z0)))
                break
            if fusion and q[0] >= flute - 1e-9 and q[1] < fusion[-1][1]:
                break
            fusion.append(q)

    def gap(p: tuple[float, float], line: list[tuple[float, float]]) -> float:
        best = math.inf
        for (z0, r0), (z1, r1) in zip(line, line[1:]):
            if z0 > p[0] + 0.01 or z1 < p[0] - 0.01:
                continue
            dz, dr = z1 - z0, r1 - r0
            t = 0.0 if dz == dr == 0 else min(max(((p[0] - z0) * dz + (p[1] - r0) * dr) / (dz * dz + dr * dr), 0.0), 1.0)
            best = min(best, math.hypot(p[0] - z0 - t * dz, p[1] - r0 - t * dr))
        return best

    for one, other, what in ((written, fusion, "the written outline"), (fusion, written, "Fusion's outline")):
        far = next((p for p in one if gap(p, other) > 2e-3), None)
        if far:
            out.append(f"{what} at z {far[0]:.4f} mm, r {far[1]:.4f} mm is {gap(far, other):.4f} mm off the other one")
    if ftype == "form mill":
        z, neck = flute, (d.get("shank_d") or 0.0) / 2
        for h, lo, up in _outline_above(entry, flute, arcs=True):
            for t in (0.0, 0.5, 1.0):
                if z + h * t <= flute + (d.get("shank_len") or 0.0) - 1e-6 and lo + (up - lo) * t > neck + 1e-3:
                    out.append(f"the neck is {d.get('shank_d')} mm, the outline {round(2 * (lo + (up - lo) * t), 4)} "
                               f"at {round(z + h * t, 3)}")
                    break
            z += h
    return out


def _single_neck(g: dict, f, body) -> tuple[float, float] | None:
    """(reach, neck diameter) of a single-form thread mill, or None without a neck (#16)."""
    tooth = f("TPX") or f("TP")
    reach, shank = f("shoulder-length"), f("SFDM") or f("DC")
    if not (tooth and body and reach and shank and f("DC")) or not tooth < reach < body:
        return None
    # no stated neck: the root of an internal thread at the coarsest pitch (5/8 H)
    neck = f("shoulder-diameter") or f("DC") - 2 * 0.5413 * tooth
    return (reach, neck) if 0 < neck < shank else None


def _single_form_problems(d: dict, g: dict, f, check, body) -> list[str]:
    """Tooth, pitch range and neck of a single-form thread mill (#16)."""
    tooth = f("TPX") or f("TP")
    check("flute_len", tooth, "TPX (one pitch)")
    check("pitch", tooth, "TPX")
    check("pitch_min", f("TPN") or tooth, "TPN")
    angle = g.get("thread-profile-angle")
    check("tip_angle", float(angle) if _is_num(angle) and angle else 60.0, "thread-profile-angle")
    neck = _single_neck(g, f, body)
    if neck:
        check("shank_d", neck[1], "shoulder-diameter (or the tooth root)")
        check("shank_len", neck[0] - tooth, "shoulder-length - TPX")
    else:
        check("shank_d", f("SFDM"), "SFDM")
        if body is not None and tooth is not None:
            check("shank_len", max(body - tooth, 0.0), "LB - TPX")
    return []


def _matching_preset(entry: dict, d: dict, options=None) -> dict | None:
    """The preset the definition's speed and feed come from (unit-scaled).

    Recomputed here from Fusion's fields, not through the converter: the
    feed is ``v_f``; for a drill also ``v_f_plunge`` or ``f_n`` x ``n``;
    for a tap ``n`` x pitch (what CamCraft's tapping cycle feeds). A number
    the preset does not state is the default the options give
    (:func:`_expected_default`), or anything when the options are unknown.
    A tool without presets is checked against the defaults alone.
    """
    unit = INCH if str(entry.get("unit", "")).lower() in ("inches", "inch", "in") else 1.0
    g = entry.get("geometry") or {}
    kind, pitch = d.get("kind"), d.get("pitch", 0)
    if KINDS.get(str(entry.get("type", "")).strip().lower()) == "drill":
        kind = "drill"  # a drill written as an end mill or a cone keeps Fusion's drill speeds (#17, #31)
    rpm, feed = d.get("rpm", -1), d.get("feed", -1)
    if not (_is_num(rpm) and _is_num(feed)):
        return None
    dia = g["DC"] * unit if _is_num(g.get("DC")) else 0.0
    if str(entry.get("type", "")).strip().lower() == "tapered mill" and g.get("TA") or kind == "form_mill":
        dia = d.get("diameter") or 0.0  # v_c holds at the widest, not at the tip (#10, #11)
    nof = g.get("NOF")
    flutes = int(nof) if _is_num(nof) and float(nof).is_integer() and nof >= 1 else None  # teeth, uncapped
    presets = presets_of(entry) or ([{}] if options is not None else [])
    for p in presets:
        if p.get("n") == 1 and not {p.get("v_f"), p.get("v_f_plunge")} - {None, 0, 1}:
            p = {}  # a vendor's placeholder states no speeds (#35)
        elif p.get("n") == 5000 and _is_num(p.get("v_f_plunge")) and (
                abs(3 * p["v_f_plunge"] / p["v_f"] - 1) < 1e-3 and min(abs(p["v_f"] * unit - v) for v in (1000, 1016)) < 0.01
                if p.get("v_f") else min(abs(p["v_f_plunge"] * unit - v) for v in (1000, 1016)) < 0.01):
            p = {}  # nor does what Fusion gives any new tool (#45)
        n = p.get("n") if _is_num(p.get("n")) and p.get("n") > 0 else None
        if n is not None:
            if not math.isclose(rpm, n, abs_tol=TOL):
                continue
        elif options is not None and not _close(rpm, _expected_default(options, kind, "rpm", dia, flutes, rpm)):
            continue
        feeds = [p.get("v_f")]
        if kind in PLUNGE_FED:
            feeds.append(p.get("v_f_plunge"))
            if n is not None and _is_num(p.get("f_n")):
                feeds.append(p["f_n"] * n)
        feeds = [f * unit for f in feeds if _is_num(f) and f > 0]
        if kind == "tap":
            feeds.append(rpm * pitch)
        if feeds:
            if any(_close(feed, f) for f in feeds):
                return p
        elif options is None or _close(feed, _expected_default(options, kind, "feed", dia, flutes, rpm)):
            return p
    return None


def _expected_default(options, kind: str, what: str, dia: float, flutes: int | None, rpm: float):
    """The rpm or feed the --default-* options give this tool, or None.

    The kind's own defaults beat the global ones; at each level an explicit
    rpm/feed beats v_c/f_z. rpm = v_c x 1000 / (pi D), capped at --max-rpm;
    feed = rpm x flutes x f_z.
    """
    globals_ = {"rpm": options.default_rpm, "feed": options.default_feed,
                "vc": options.default_vc, "fz": options.default_fz}
    for values in (options.kind_defaults.get(kind, {}), globals_):
        if what == "rpm":
            if values.get("rpm"):
                return values["rpm"]
            if values.get("vc") and dia > 0:
                n = values["vc"] * 1000 / (math.pi * dia)
                return min(n, options.max_rpm) if options.max_rpm else n
        else:
            if values.get("feed"):
                return values["feed"]
            if values.get("fz") and flutes:
                return rpm * flutes * values["fz"]
    return None


def _holder_segments(entry: dict) -> list[tuple[float, float, float]] | None:
    """Fusion's holder segments as (height, lower r, upper r) in mm, tool end first."""
    holder = entry.get("holder")
    segs = holder.get("segments") if isinstance(holder, dict) else None
    if not segs:
        return None
    unit = str(holder.get("unit") or entry.get("unit") or "").lower()
    scale = INCH if unit in ("inches", "inch", "in") else 1.0
    out = []
    for seg in segs:
        vals = [seg.get(k) for k in ("height", "lower-diameter", "upper-diameter")]
        try:
            h, lo, up = (float(v) for v in vals)
        except (TypeError, ValueError):
            return None
        out.append((h * scale, lo * scale / 2, up * scale / 2))
    return out


def _body_line(entry: dict) -> list[tuple[float, float]]:
    """Fusion's shoulder, shaft and shank from LCF to LB as (z, radius) points, or [].

    The shank above the shaft segments is at least as wide as they end.
    """
    g = entry.get("geometry") or {}
    unit = INCH if str(entry.get("unit", "")).lower() in ("inches", "inch", "in") else 1.0

    def f(key):
        return float(g[key]) * unit if _is_num(g.get(key)) else 0.0

    lcf, shank, body = f("LCF"), f("SFDM"), f("LB") or f("OAL")
    if not (lcf and shank and body):
        return []
    segments = (entry.get("shaft") or {}).get("segments") or []
    line: list[tuple[float, float]] = []
    z = lcf
    if f("shoulder-length") > lcf + 1e-6:
        z = f("shoulder-length")
        undercut = str(entry.get("type", "")).lower() in ("slot mill", "lollipop mill", "dovetail mill")
        first = segments[0].get("lower-diameter") if segments and not undercut else None
        r = (f("shoulder-diameter") or max(shank, first * unit if _is_num(first) else 0.0)) / 2
        line += [(lcf, r), (z, r)]
    for seg in segments:
        try:
            h, lo, up = (float(seg[k]) * unit for k in ("height", "lower-diameter", "upper-diameter"))
        except (KeyError, TypeError, ValueError):
            return []
        line += [(z, lo / 2), (z + h, up / 2)]
        z += h
    if any(r <= 0 for _, r in line):
        return []
    if body - z > 1e-6:
        top = max(shank / 2, line[-1][1]) if segments else shank / 2
        line += [(z, top), (body, top)]
    out: list[tuple[float, float]] = []
    for q in line:
        if q[0] > body + 1e-9:  # the rest is in the holder
            if out and out[-1][0] < body - 1e-9:
                p = out[-1]
                out.append((body, p[1] + (q[1] - p[1]) * (body - p[0]) / (q[0] - p[0])))
            break
        out.append(q)
    return out


def _undercut_neck(entry: dict):
    """(neck radius, neck end, rest) where CamCraft's shank is not Fusion's whole body.

    That is an undercut cutter whose shank is as wide as its head (#27), and
    any tool whose body is wider somewhere than its plain shank (#43). The
    neck's radius is the widest of the body's first 0.001 mm. It ends at the
    first point that is wider, or where a collar (a neck wider than the plain
    shank) changes at all. The rest are (height, lower r, upper r) up to the
    body's end. None where one cylinder covers the body.
    """
    g = entry.get("geometry") or {}
    unit = INCH if str(entry.get("unit", "")).lower() in ("inches", "inch", "in") else 1.0

    def f(key):
        return float(g[key]) * unit if _is_num(g.get(key)) else 0.0

    ftype = str(entry.get("type", "")).lower()
    if ftype.startswith("turning ") or ftype == "form mill" or (ftype == "thread mill" and not f("LCF")):
        return None
    undercut = ftype in ("slot mill", "lollipop mill", "dovetail mill")
    line, lcf, head = _body_line(entry), f("LCF"), f("DC")
    if not line or not head:
        return None
    plain = max(f("SFDM"), f("shoulder-diameter")) if undercut else f("SFDM")
    if max(r for _, r in line) * 2 <= plain + 2e-3 and not (undercut and plain >= head):
        return None

    def at(a, b, z):
        return a[1] if b[0] - a[0] < 1e-12 else a[1] + (b[1] - a[1]) * (z - a[0]) / (b[0] - a[0])

    stop = lcf + 0.001
    neck = max([r for z, r in line if z < stop - 1e-12]
               + [at(a, b, stop) for a, b in zip(line, line[1:]) if a[0] < stop - 1e-12 and b[0] >= stop])
    collar = not undercut and 2 * neck > plain + 2e-3
    for i, (a, b) in enumerate(zip(line, line[1:])):
        if b[1] > neck + 1e-9 or (collar and b[0] >= stop and b[1] < neck - 1e-9):
            if collar:
                end = max(a[0], stop) if abs(a[1] - neck) < 1e-9 or a[0] < stop else a[0]
            else:
                end = a[0] if b[0] - a[0] < 1e-12 else a[0] + (neck - a[1]) * (b[0] - a[0]) / (b[1] - a[1])
            rest = [(end, at(a, b, end) if collar else neck)] + line[i + 1:]
            segs = [(q[0] - p[0], p[1], q[1]) for p, q in zip(rest, rest[1:]) if q[0] - p[0] > 1e-12]
            return (neck, end, segs) if not undercut or 0 < neck < head / 2 else None
    # one cylinder, wider than the plain shank
    return None if undercut and 2 * neck <= plain + 2e-3 else (neck, line[-1][0], [])


def _body_problems(d: dict, entry: dict) -> list[str]:
    """Where the written shank, drawn body or holder cylinder is thinner than Fusion's body (#43)."""
    ftype = str(entry.get("type", "")).lower()
    line = _body_line(entry)
    if not line or ftype == "form mill" or (ftype == "thread mill" and not (entry.get("geometry") or {}).get("LCF")):
        return []
    flute, top = d.get("flute_len") or 0.0, (d.get("flute_len") or 0.0) + (d.get("shank_len") or 0.0)
    pts = (d.get("body") or {}).get("spun") if isinstance(d.get("body"), dict) else None

    def written(z: float) -> float:
        if z <= top:
            return (d.get("shank_d") or 0.0) / 2
        if not pts:
            return (d.get("holder_d") or 0.0) / 2
        return max([q[1] for q in pts if abs(q[0] - z) < 1e-6] + [
            a[1] + (b[1] - a[1]) * (z - a[0]) / (b[0] - a[0]) for a, b in zip(pts, pts[1:]) if a[0] < z < b[0]] + [0.0])

    for a, b in zip(line, line[1:]):
        for i in range(1, 8):
            z = a[0] + (b[0] - a[0]) * i / 8
            want = a[1] + (b[1] - a[1]) * i / 8
            if b[0] - a[0] > 0.03 and z > flute and written(z) < want - 2e-3:
                return [f"the body is {2 * written(z):.4g} mm wide at {z:.4g} mm, Fusion's is {2 * want:.4g} mm"]
    return []


def _with_shank(segs, entry: dict, options):
    """The holder segments with the shank under them that is not CamCraft's.

    The CamCraft shank of a single-form thread mill is its neck, and so is
    an undercut cutter's with a shank as wide as its head. The real shank is
    then part of the body (#16, #27), also when the holder itself is the
    default one.
    """
    g = entry.get("geometry") or {}
    unit = INCH if str(entry.get("unit", "")).lower() in ("inches", "inch", "in") else 1.0

    def f(key):
        return float(g[key]) * unit if _is_num(g.get(key)) else None

    split = _undercut_neck(entry)
    if split:
        under = split[2]
        if not under:
            return segs
    elif str(entry.get("type", "")).lower() != "thread mill" or f("LCF") or g.get("NT") != 1:
        return segs
    else:
        body = f("LB") or f("OAL")
        neck = _single_neck(g, f, body)
        if not neck:
            return segs
        r = (f("SFDM") or f("DC")) / 2
        under = [(body - neck[0], r, r)]
    if not segs:
        if options is None:
            return segs
        segs = [(options.holder_len, options.holder_d / 2, options.holder_d / 2)]
    return under + segs


def _holder_problems(d: dict, entry: dict, options=None) -> list[str]:
    """The holder cylinder and drawn body (#12) against Fusion's segments.

    The cylinder is the largest diameter x the total height. A drawn body
    must be a CamCraft spun outline (spun.rs rules) seated on the shank's
    top, enclosed by exactly that cylinder, and nowhere thinner than
    Fusion's holder: sampled inside every segment, the outline's radius is
    at least Fusion's (merging points under 0.02 mm may only widen it).
    """
    out: list[str] = []
    segs = _holder_segments(entry)
    if options is not None and options.default_holder and not (
            segs and max(max(lo, up) for _, lo, up in segs) > 0 and sum(h for h, _, _ in segs) > 0):
        segs = _holder_segments({"holder": options.default_holder})  # --default-holder (#14)
    segs = _with_shank(segs, entry, options)
    if str(entry.get("type", "")).lower() == "form mill":
        top = (d.get("flute_len") or 0) + (d.get("shank_len") or 0)
        under = _outline_above(entry, top, arcs=d.get("kind") == "form_mill")
        if under and not segs and options is not None:
            segs = [(options.holder_len, options.holder_d / 2, options.holder_d / 2)]
        segs = under + segs if segs else segs
    if segs and max(max(lo, up) for _, lo, up in segs) > 0 and sum(h for h, _, _ in segs) > 0:
        for field, want in (("holder_d", 2 * max(max(lo, up) for _, lo, up in segs)),
                            ("holder_len", sum(h for h, _, _ in segs))):
            if not _close(d.get(field), want):
                out.append(f"{field} is {d.get(field)}, Fusion holder segments give {round(want, 6)}")
    body = d.get("body")
    if body is None:
        return out
    if options is not None and not options.holder_bodies:
        return out + ["holder body written although --holder-cylinders was given"]
    if not segs:
        return out + ["holder body written for a tool without Fusion holder segments"]
    pts = body.get("spun") if isinstance(body, dict) else None
    if not (isinstance(pts, list) and 3 <= len(pts) <= 64
            and all(isinstance(q, list) and len(q) == 3 and all(_is_num(v) for v in q) for q in pts)):
        return out + ["holder body has no valid spun outline (3..64 [z, r, arc] points)"]
    if body.get("source") != "drawn profile" or body.get("facets") != []:
        out.append("holder body must be a drawn profile with empty facets")
    if any(q[2] != 0 for q in pts):
        out.append("holder outline has arcs (Fusion segments are straight)")
    if pts[0][1] != 0 or pts[-1][1] != 0 or any(q[1] <= 1e-9 for q in pts[1:-1]):
        out.append("holder outline must close to the axis at both ends only")
    if any(b[0] < a[0] - 1e-9 for a, b in zip(pts, pts[1:])):
        out.append("holder outline runs back down")
    if any(math.hypot(b[0] - a[0], b[1] - a[1]) < 0.01 for a, b in zip(pts, pts[1:])):
        out.append("holder outline has a segment under CamCraft's 0.01 mm")
    base = (d.get("flute_len") or 0) + (d.get("shank_len") or 0)
    if not _close(pts[0][0], base):
        out.append(f"holder outline starts at z {pts[0][0]}, the shank's top is {round(base, 6)}")
    if not _close(pts[-1][0] - pts[0][0], d.get("holder_len")):
        out.append(f"holder outline is {round(pts[-1][0] - pts[0][0], 6)} mm tall, holder_len {d.get('holder_len')}")
    if not _close(2 * max(q[1] for q in pts), d.get("holder_d")):
        out.append(f"holder outline is {round(2 * max(q[1] for q in pts), 6)} mm wide, holder_d {d.get('holder_d')}")

    def radius_at(z: float) -> float:
        reach = 0.0
        for a, b in zip(pts, pts[1:]):
            if a[0] - 1e-9 <= z <= b[0] + 1e-9:
                if b[0] - a[0] < 1e-12:
                    reach = max(reach, a[1], b[1])
                else:
                    reach = max(reach, a[1] + (b[1] - a[1]) * (z - a[0]) / (b[0] - a[0]))
        return reach

    z = pts[0][0]
    for i, (h, lo, up) in enumerate(segs, 1):
        if h >= 0.1:
            for t in (0.25, 0.5, 0.75):
                want = lo + (up - lo) * t
                # 1 um: points are rounded to 6 decimals, and on a steep
                # cone (11 mm of radius over 0.4 mm) that moves r by ~3e-5
                if radius_at(z + h * t) < want - 1e-3:
                    out.append(f"holder outline is thinner than Fusion segment {i} at z {round(z + h * t, 3)}")
                    break
        z += h
    return out


def _close(a, b) -> bool:
    return _is_num(a) and _is_num(b) and math.isclose(a, b, abs_tol=TOL, rel_tol=1e-6)


def _is_num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


# -- stand-alone holders as CamCraft components (#14) -----------------------

_SERIES = {"BT": (30, 40, 50), "CAT": (30, 40, 45, 50, 60), "SK": (30, 40, 45, 50, 60),
           "PSC": (32, 40, 50, 63, 80, 100), "KM": (32, 40, 50, 63, 80, 100),
           "ER": (8, 11, 16, 20, 25, 32, 40, 50)}
_HSK = (25, 32, 40, 50, 63, 80, 100, 125, 160)


def _code_problem(code, side: str) -> str | None:
    """Is ``code`` a CamCraft connection code (connection_code.rs) of the kind ``side`` takes?"""
    if not isinstance(code, str):
        return f"{side} code is {code!r}"
    if side == "machine side":
        if code == "TTS":
            return None
        if code.startswith("HSK-") and len(code) > 5 and code[4] in "ABCDEF" and code[5:].isdigit() \
                and int(code[5:]) in _HSK:
            return None
        families = ("BT", "CAT", "SK", "PSC", "KM")
    else:
        for family in ("CYL ", "WELDON ", "ARBOR "):
            if code.startswith(family):
                try:
                    d = float(code[len(family):])
                except ValueError:
                    return f"{side} code {code!r} has no diameter"
                if not 0 < d <= 200 or code[len(family):] != _short(d):
                    return f"{side} code {code!r}: a diameter above 0 and up to 200 mm, as CamCraft writes it"
                return None
        families = ("ER",)
    for family in families:
        rest = code[len(family):]
        if code.startswith(family) and rest.isdigit() and int(rest) in _SERIES[family]:
            return None
    return f"{side} code {code!r} is not one CamCraft reads there"


def _short(d: float) -> str:
    text = repr(float(d))
    return text[:-2] if text.endswith(".0") else text


def verify_components(path: str | Path, rows: list[dict], sources: dict[str, dict]) -> list[str]:
    """The holders written to a component library file, against their Fusion entries.

    ``rows`` are the converted rows that must be in the file (it may hold
    more, when they were merged into a library), ``sources`` their Fusion
    holders by id.
    """
    try:
        doc = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        return [f"cannot read back {path}: {e}"]
    problems = []
    for key, want in (("format", "camcraft-components"), ("version", 1), ("units", "mm")):
        if doc.get(key) != want:
            problems.append(f"{key} is {doc.get(key)!r}, not {want!r}")
    written = doc.get("components")
    if not isinstance(written, list):
        return problems + ["no components list in the file"]
    ids = [r.get("id") for r in written if isinstance(r, dict)]
    for i in {i for i in ids if ids.count(i) > 1}:
        problems.append(f"component id '{i}' appears more than once")
    for row in rows:
        on_file = next((r for r in written if isinstance(r, dict) and r.get("id") == row["id"]), None)
        if on_file is None:
            problems.append(f"'{row['id']}' is not in the file")
            continue
        if on_file != row:
            problems.append(f"{row['name']}: the file holds a different row")
        source = sources.get(row["id"])
        if source is None:
            problems.append(f"{row['name']}: no Fusion source holder")
            continue
        problems.extend(f"{row['name']}: {p}" for p in compare_component(on_file, source))
    return problems


def compare_component(row: dict, entry: dict) -> list[str]:
    out = []
    if not str(row.get("id", "")).strip() or str(row["id"]).startswith("builtin:"):
        out.append(f"id {row.get('id')!r} is empty or in CamCraft's built-in space")
    if row.get("id") != f"fusion-holder:{entry.get('guid')}":
        out.append(f"id {row.get('id')!r} is not made from the Fusion guid {entry.get('guid')!r}")
    if not str(row.get("name", "")).strip():
        out.append("no name")
    item = (row.get("item") or {}).get("adaptive")
    if not isinstance(item, dict) or set(row["item"]) != {"adaptive"}:
        return out + ["not an adaptive item"]
    for code, side in ((item.get("mcs"), "machine side"), (item.get("csw"), "workpiece side")):
        why = _code_problem(code, side)
        if why:
            out.append(why)
    segs = _holder_segments({"holder": entry})
    if not segs:
        return out + ["the Fusion holder has no usable segments"]
    scale = INCH if str(entry.get("unit") or "").lower() in ("inches", "inch", "in") else 1.0
    gauge = entry.get("gaugeLength")
    gauge = float(gauge) * scale if _is_num(gauge) else sum(h for h, _, _ in segs)
    geo = row.get("geometry") or {}
    want_port = [{"name": "CSW", "frame": {"origin": [0.0, 0.0, -round(gauge, 6)], "z": [0.0, 0.0, 1.0],
                                         "x": [1.0, 0.0, 0.0]}}]
    ports = geo.get("ports")
    if not (isinstance(ports, list) and len(ports) == 1 and ports[0].get("name") == "CSW"
            and _close(((ports[0].get("frame") or {}).get("origin") or [0, 0, None])[2], -gauge)
            and ports[0]["frame"].get("z") == want_port[0]["frame"]["z"]
            and ports[0]["frame"].get("x") == want_port[0]["frame"]["x"]):
        out.append(f"the port is not one CSW on the axis {round(gauge, 6)} mm below the gauge line")
    body = geo.get("body") or {}
    if not _close(body.get("base"), -gauge):
        out.append(f"body base is {body.get('base')}, the gauge length is {round(gauge, 6)}")
    pts = body.get("points")
    if not (isinstance(pts, list) and 3 <= len(pts) <= 64
            and all(isinstance(q, list) and len(q) == 3 and all(_is_num(v) for v in q) for q in pts)):
        return out + ["body has no valid outline (3..64 [z, r, arc] points)"]
    if any(q[2] != 0 for q in pts):
        out.append("body outline has arcs (Fusion segments are straight)")
    if pts[0][:2] != [0.0, 0.0] or pts[-1][1] != 0 or any(q[1] <= 1e-9 for q in pts[1:-1]):
        out.append("body outline must start on the axis at the nose and close to it at the top only")
    if any(b[0] < a[0] - 1e-9 for a, b in zip(pts, pts[1:])):
        out.append("body outline runs back down")
    if any(math.hypot(b[0] - a[0], b[1] - a[1]) < 0.01 for a, b in zip(pts, pts[1:])):
        out.append("body outline has a segment under CamCraft's 0.01 mm")
    if not _close(pts[-1][0], gauge):
        out.append(f"body outline ends at z {pts[-1][0]}, the gauge line is at {round(gauge, 6)}")

    def radius_at(z: float) -> float:
        reach = 0.0
        for a, b in zip(pts, pts[1:]):
            if a[0] - 1e-9 <= z <= b[0] + 1e-9:
                if b[0] - a[0] < 1e-12:
                    reach = max(reach, a[1], b[1])
                else:
                    reach = max(reach, a[1] + (b[1] - a[1]) * (z - a[0]) / (b[0] - a[0]))
        return reach

    z = 0.0
    for i, (h, lo, up) in enumerate(segs, 1):
        if h >= 0.1:
            for t in (0.25, 0.5, 0.75):
                if z + h * t > gauge:
                    break
                if radius_at(z + h * t) < lo + (up - lo) * t - 1e-3:
                    out.append(f"body outline is thinner than Fusion segment {i} at z {round(z + h * t, 3)}")
                    break
        z += h
    widest = max(max(lo, up) for _, lo, up in segs)
    if max(q[1] for q in pts) > widest + 1e-3:
        out.append(f"body outline is wider ({round(max(q[1] for q in pts), 6)} mm radius) than Fusion's holder")
    return out
