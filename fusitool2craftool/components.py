"""Stand-alone Fusion holders as CamCraft tool components (#14).

CamCraft 0.28.0 keeps holders, collets and adapters in a user component
library: one ``camcraft-components/1`` file (``crates/app/src/
component_library.rs``), read whole and strict. A ``.camtools`` file cannot
carry them on their own: version 8 refuses a component that no tool's
assembly names. So each Fusion library with holders gets a component
library file of its own, and ``--components`` merges them into one.

A holder is an *adaptive item*: a machine side (MCS, the spindle taper)
and one workpiece side (CSW, what holds the tool), each a CamCraft
connection code (``crates/tools/src/connection_code.rs``). Fusion stores
neither. Its names do, in each vendor's own pattern (Haimer "SK30 - D=12
mm - Shrink Fit Chuck", Schunk "TRIBOS-S CAT40 D3/4"x150", Haas "BT40
ER16M COLLET CHUCK"), so both codes are read from the description and the
product id. A holder whose name does not state both clearly is skipped
with the reason: a wrong code would let CamCraft fit the wrong tool.

The geometry is CamCraft's own for a library holder
(``ComponentGeometry::holder``): the MCS on the gauge line, the port
``CSW`` on the nose face ``gaugeLength`` below it, and the body Fusion's
segments from the nose up to the gauge line. What Fusion draws above the
gauge line (the taper, inside the spindle) is left out, as CamCraft's
built-in holders leave it out.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path

from .convert import INCH, MAX_SHORT, _clean_text, _num, _unit_scale, holder_name, holder_outline

FORMAT = "camcraft-components"
VERSION = 1
EXTENSION = ".camcomponents"
PORT = "CSW"  # ADAPTIVE_PORT
BUILTIN_PREFIX = "builtin:"
ID_PREFIX = "fusion-holder:"
MAX_NAME = 2 * MAX_SHORT

# connection_code.rs series
BT = (30, 40, 50)
CAT_SK = (30, 40, 45, 50, 60)
HSK = (25, 32, 40, 50, 63, 80, 100, 125, 160)
PSC_KM = (32, 40, 50, 63, 80, 100)
ER = (8, 11, 16, 20, 25, 32, 40, 50)
MAX_D = 200.0
# Sandvik's Coromant Capto sizes are ISO 26623 polygon tapers by flange.
CAPTO = {"3": 32, "4": 40, "5": 50, "6": 63, "8": 80, "10": 100}

_END = r"(?![\d.])"
TAPERS = [
    # (pattern, code from the match); each a series connection_code.rs takes
    (re.compile(r"(?<![A-Z])(?:JIS[- ]?)?BT[- ]?(?:DC)?[- ]?(30|40|50)" + _END, re.I), lambda m: f"BT{m[1]}"),
    (re.compile(r"(?<![A-Z])CAT[- ]?(30|40|45|50|60)" + _END, re.I), lambda m: f"CAT{m[1]}"),
    # Haas writes its CAT V-flange holders CT40 / CT50
    (re.compile(r"(?<![A-Z])CT[- ]?(40|50)" + _END, re.I), lambda m: f"CAT{m[1]}"),
    (re.compile(r"(?<![A-Z])SK[- ]?(30|40|45|50|60)" + _END, re.I), lambda m: f"SK{m[1]}"),
    (re.compile(r"(?<![A-Z])HSK[- ]?([A-F])[- ]?(25|32|40|50|63|80|100|125|160)" + _END, re.I),
     lambda m: f"HSK-{m[1].upper()}{m[2]}"),
    (re.compile(r"(?<![A-Z])HSK[- ]?(25|32|40|50|63|80|100|125|160)[- ]?([A-F])(?![A-Z])", re.I),
     lambda m: f"HSK-{m[2].upper()}{m[1]}"),
    (re.compile(r"(?<![A-Z])TTS(?![A-Z])", re.I), lambda m: "TTS"),
    (re.compile(r"(?<![A-Z])S?CAPTO[- ]?C(3|4|5|6|8|10)" + _END, re.I), lambda m: f"PSC{CAPTO[m[1]]}"),
    (re.compile(r"(?<![A-Z])PSC[- ]?(32|40|50|63|80|100)" + _END, re.I), lambda m: f"PSC{m[1]}"),
    (re.compile(r"(?<![A-Z])KM[- ]?(32|40|50|63|80|100)" + _END, re.I), lambda m: f"KM{m[1]}"),
]
# A taper family named without a size CamCraft has a code for: unclear,
# not "no taper" (an HSK63 without its form, R8, Morse, ISO30).
VAGUE_TAPER = re.compile(r"(?<![A-Z])(HSK|BT|CAT|SK|CAPTO|R8|MT ?\d|MORSE|ISO ?\d\d|NMTB)", re.I)

COLLET = re.compile(r"(?<![A-Z])ER[- ]?(8|11|16|20|25|32|40|50)(?=M?(?![\d.A-LN-Z]))", re.I)
# What holds the tool, by the words vendors use: a plain bore (shrink fit,
# hydraulic and polygon chucks: SCHUNK TENDO, TRIBOS, SINO, CELSIO), a
# Weldon bore (set screw), a shell mill arbor.
CLAMPS = [
    ("CYL", re.compile(r"shrink|hydraulic|milling chuck|(?<![A-Z])(TENDO|TRIBOS|SINO|CELSIO)(?![A-Z])", re.I)),
    ("WELDON", re.compile(r"weldon|end ?mill holder|set ?screw|side ?lock", re.I)),
    ("ARBOR", re.compile(r"shell ?mill|face ?mill|(?<![A-Z])FMA", re.I)),
]
# Clamps CamCraft has no connection code for, named so the skip says why.
OTHER_CLAMPS = re.compile(r"drill chuck|tap|probe|saw arbor|boring|broach|blank|extension|reduc|adapter|sleeve",
                          re.I)

_NUM = r"(\d+[ -]\d+/\d+|\d+/\d+|\d*\.\d+|\d+)"
_UNIT = r"\s?(mm|in\b|\"\"|\"|'')?"  # "" and '': an inch mark as a CSV export doubles it
# A number of its own: not inside another, and not the second of "0.375-3.0"
_FREE = r"(?<![A-Z\d./])(?<!\d-)"
DIAMETERS = [
    # (pattern, the unit of a size written without one), most specific first.
    # Haimer: "D=12 mm", "D=5/8""
    (re.compile(r"(?<![A-Z])D\s?=\s?" + _NUM + _UNIT, re.I), None),
    # SCHUNK: "D12x81", "D3/4"x150", "D1 1/4"x150"; it marks inches, never mm
    (re.compile(r"(?<![A-Z])D\s?" + _NUM + _UNIT + r"\s?x\s?\d", re.I), "mm"),
    # Haas, Tormach, Maritool: the size right before the clamp words, "25MM SHRINK FIT",
    # "TTS-1/2" Set Screw", ".375-3.0 End Mill Weldon"
    (re.compile(_FREE + _NUM + _UNIT + r"(?:\s?-\s?\d*\.?\d+)?\s?(?:-\s?)?"
                r"(?:shrink|end ?mill|set ?screw|weldon|side ?lock|hydraulic|milling chuck|shell ?mill|face ?mill)",
                re.I), None),
    # Maritool face mill arbors: "FMA1.25-1.5"
    (re.compile(r"(?<![A-Z])FMA\s?" + _NUM + _UNIT, re.I), None),
    # Haas shell mill holders: "1-1/2" PILOT DIAMETER"
    (re.compile(_FREE + _NUM + _UNIT + r"\s?pilot", re.I), None),
]


@dataclass
class HolderSkipped:
    name: str
    reason: str


@dataclass
class Components:
    components: list[dict] = field(default_factory=list)
    """``camcraft-components/1`` rows, ready for a library file."""
    skipped: list[HolderSkipped] = field(default_factory=list)
    sources: dict[str, dict] = field(default_factory=dict)
    """Component id -> the Fusion holder it was converted from."""
    warnings: list[str] = field(default_factory=list)


def convert_holders(entries: list[dict]) -> Components:
    """The stand-alone holders of a Fusion library as CamCraft components."""
    out = Components()
    for entry in entries:
        if entry.get("type") != "holder":
            continue
        label = holder_name(entry) or "unnamed holder"
        try:
            row, warnings = holder_component(entry)
        except HolderRefused as e:
            out.skipped.append(HolderSkipped(label, str(e)))
            continue
        same = next((c for c in out.components if c["id"] == row["id"]), None)
        if same is not None:
            if same != row:
                out.skipped.append(HolderSkipped(label, f"a different holder has the same Fusion guid ({row['id']})"))
            continue  # a library that lists one holder twice
        out.components.append(row)
        out.sources[row["id"]] = entry
        out.warnings.extend(f"{label}: {w}" for w in warnings)
    return out


class HolderRefused(ValueError):
    pass


def holder_component(entry: dict) -> tuple[dict, list[str]]:
    """One Fusion holder as a ``camcraft-components/1`` row, plus warnings."""
    warnings: list[str] = []
    name = holder_name(entry)
    if not name:
        raise HolderRefused("no description or product id to name it by")
    guid = _clean_text(entry.get("guid"), MAX_SHORT)
    if not guid:
        raise HolderRefused("no Fusion guid to give it a lasting id")
    text = _text(entry)
    mcs = taper_code(text)
    csw = clamp_code(text)
    gauge, points = holder_body(entry, warnings)
    row = {
        "id": ID_PREFIX + guid,
        "name": name[:MAX_NAME],
        "item": {"adaptive": {"mcs": mcs, "csw": csw}},
        "geometry": {
            "ports": [{"name": PORT, "frame": {"origin": [0.0, 0.0, -gauge], "z": [0.0, 0.0, 1.0],
                                              "x": [1.0, 0.0, 0.0]}}],
            "body": {"base": -gauge, "points": points},
        },
    }
    return row, warnings


def _text(entry: dict) -> str:
    return " | ".join(t for t in (_clean_text(entry.get(k), 500) for k in ("description", "product-id")) if t)


def taper_code(text: str) -> str:
    """The spindle taper the name states, as a CamCraft connection code."""
    found = {code(m) for pattern, code in TAPERS for m in pattern.finditer(text)}
    if len(found) > 1:
        raise HolderRefused(f"its name states two spindle tapers ({', '.join(sorted(found))})")
    if found:
        return found.pop()
    vague = VAGUE_TAPER.search(text)
    if vague:
        raise HolderRefused(f"its name states the taper '{vague[0]}' without a size and form CamCraft has a code "
                            f"for")
    raise HolderRefused("its name states no spindle taper")


def clamp_code(text: str) -> str:
    """What holds the tool, as a CamCraft connection code (ER32, CYL 12, WELDON 9.525, ARBOR 31.75)."""
    collets = {f"ER{m[1]}" for m in COLLET.finditer(text)}
    kinds = [kind for kind, pattern in CLAMPS if pattern.search(text)]
    if collets:
        kinds.append("ER")
    if len(kinds) > 1 or len(collets) > 1:
        what = sorted(collets) + [k for k in kinds if k != "ER"]
        raise HolderRefused(f"its name states two ways to hold the tool ({', '.join(what)})")
    if not kinds:
        other = OTHER_CLAMPS.search(text)
        if other:
            raise HolderRefused(f"it holds the tool by '{other[0]}', which CamCraft has no connection code for")
        raise HolderRefused("its name states nothing CamCraft can read as what holds the tool (a collet, a bore)")
    if kinds[0] == "ER":
        return collets.pop()
    d = bore_diameter(text)
    return f"{kinds[0]} {_mm_text(d)}"


def bore_diameter(text: str) -> float:
    """The tool diameter the name states, in mm."""
    found: set[float] = set()
    for pattern, unit in DIAMETERS:
        for m in pattern.finditer(text):
            d = _to_mm(m[1], m[2] or unit)
            if d is not None:
                found.add(d)
        if found:
            break
    if not found:
        raise HolderRefused("its name states no bore diameter with a unit CamCraft can be sure of")
    if len(found) > 1:
        sizes = ", ".join(f"{d:g}" for d in sorted(found))
        raise HolderRefused(f"its name states two bore diameters ({sizes} mm)")
    d = found.pop()
    if not 0 < d <= MAX_D:
        raise HolderRefused(f"its bore of {d:g} mm is outside what CamCraft takes (above 0, up to {MAX_D:g} mm)")
    return d


def _to_mm(number: str, unit: str | None) -> float | None:
    value = _fraction(number)
    if value is None or value <= 0:
        return None
    unit = (unit or "").lower()
    if unit == "mm":
        return round(value, 4)
    if unit in ('"', '""', "''", "in"):
        return round(value * INCH, 4)
    # No unit: a fraction, or a size under 2, can only be inches (a 1.5 mm
    # holder bore does not exist); a whole number could be either.
    if "/" in number or value < 2:
        return round(value * INCH, 4)
    return None


def _fraction(text: str) -> float | None:
    try:
        whole, _, frac = re.sub(r"(\d)-(\d+/)", r"\1 \2", text.strip()).rpartition(" ")
        if "/" in frac:
            n, d = frac.split("/")
            value = int(n) / int(d)
        else:
            value = float(frac)
        return value + (int(whole) if whole else 0)
    except (ValueError, ZeroDivisionError):
        return None


def _mm_text(d: float) -> str:
    """The diameter as CamCraft writes it (``{d}`` of an f64): 12, 9.525."""
    text = repr(float(d))
    return text[:-2] if text.endswith(".0") else text


def holder_body(entry: dict, warnings: list[str]) -> tuple[float, list[list[float]]]:
    """Gauge length (mm) and the body outline from the nose up to the gauge line."""
    segs = entry.get("segments")
    if not isinstance(segs, list) or not segs:
        raise HolderRefused("no segments to draw it from")
    scale = _unit_scale(entry.get("unit"))
    total = sum(_num(s.get("height")) or 0.0 for s in segs if isinstance(s, dict))
    gauge = _num(entry.get("gaugeLength"))
    if gauge is None:
        gauge = total
        warnings.append("no gauge length in Fusion: the gauge line is the top of its segments")
    elif gauge <= 0:
        raise HolderRefused(f"its gauge length is {gauge:g}")
    elif gauge > total + 1e-6:
        raise HolderRefused(f"its gauge length ({gauge * scale:g} mm) is above the top of its segments "
                            f"({total * scale:g} mm)")
    points, why = holder_outline({"holder": {"segments": _clip(segs, gauge), "unit": entry.get("unit")}}, 0.0)
    if points is None:
        raise HolderRefused(f"CamCraft cannot draw it: {why}")
    return round(gauge * scale, 6), points


def _clip(segs: list, gauge: float) -> list[dict]:
    """The segments up to ``gauge`` (Fusion's own units), the last one cut there."""
    out, z = [], 0.0
    for s in segs:
        if not isinstance(s, dict):
            continue
        h = _num(s.get("height")) or 0.0
        if z + h <= gauge + 1e-9:
            out.append(s)
            z += h
            continue
        lo, up = _num(s.get("lower-diameter")), _num(s.get("upper-diameter"))
        rest = gauge - z
        if rest > 1e-9 and lo is not None and up is not None and h > 0:
            out.append({"height": rest, "lower-diameter": lo, "upper-diameter": lo + (up - lo) * rest / h})
        break
    return out


# -- the library file ------------------------------------------------------

def to_json(rows: list[dict]) -> str:
    if not rows:
        raise ValueError("no holders to write")
    doc = {"format": FORMAT, "version": VERSION, "units": "mm", "components": rows}
    return json.dumps(doc, indent=2, ensure_ascii=False) + "\n"


def read(path: str | Path) -> list[dict]:
    """The rows of a component library file; a missing file is an empty library."""
    path = Path(path)
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    except (OSError, json.JSONDecodeError) as e:
        raise ValueError(f"{path}: not a component library ({e})") from e
    if not isinstance(doc, dict) or doc.get("format") != FORMAT:
        raise ValueError(f"{path}: not a component library (no \"format\": \"{FORMAT}\")")
    if doc.get("version") != VERSION:
        raise ValueError(f"{path}: component library version {doc.get('version')} (this converter writes {VERSION})")
    if doc.get("units") != "mm":
        raise ValueError(f"{path}: component library units {doc.get('units')!r}, not 'mm'")
    rows = doc.get("components")
    if not isinstance(rows, list):
        raise ValueError(f"{path}: no \"components\" array")
    return rows


def merge(existing: list[dict], rows: list[dict]) -> tuple[list[dict], int, int]:
    """``existing`` with ``rows`` added, a row of the same id replaced (CamCraft's ``put``).

    Returns the rows, and how many were added and replaced.
    """
    out = list(existing)
    added = replaced = 0
    for row in rows:
        i = next((i for i, r in enumerate(out) if isinstance(r, dict) and r.get("id") == row["id"]), None)
        if i is None:
            out.append(row)
            added += 1
        elif out[i] != row:
            out[i] = row
            replaced += 1
    return out, added, replaced


def write(rows: list[dict], path: str | Path, merge_into: bool = False) -> tuple[Path, int, int]:
    """Write ``rows`` to ``path`` (merged into what is there with ``merge_into``), atomically."""
    path = Path(path)
    if not path.suffix:
        path = path.with_suffix(EXTENSION)
    existing = read(path) if merge_into else []
    rows, added, replaced = merge(existing, rows)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(to_json(rows), encoding="utf-8")
    tmp.replace(path)
    return path, added, replaced


def user_library_path(env: dict, os_name: str) -> Path | None:
    """Where CamCraft reads the user's component library (``component_library/store.rs``)."""
    def absolute(key: str) -> Path | None:
        v = env.get(key)
        return Path(v) if v and Path(v).is_absolute() else None
    folder = absolute("CAMCRAFT_COMPONENTS")
    if folder is None:
        if os_name == "nt":
            data = absolute("APPDATA")
        elif os_name == "darwin":
            home = absolute("HOME")
            data = home / "Library" / "Application Support" if home else None
        else:
            home = absolute("HOME")
            data = absolute("XDG_DATA_HOME") or (home / ".local" / "share" if home else None)
        if data is None:
            return None
        folder = data / "camcraft" / "components"
    return folder / "components.camcomponents"

