"""Command line: Fusion 360 tool library -> CamCraft .camtools (and .camcomponents for its holders)."""

from __future__ import annotations

import argparse
import os
import sys
from collections import Counter
from pathlib import Path

from . import __version__, camtools
from . import components as comps
from .convert import DEFAULT_KINDS, MATERIALS, RELEASED_MATERIALS, UNRELEASED_MATERIALS, Options, convert, find_holder
from .fusion import FusionLibraryError, load_library
from .push import MODES, PushError, check_components, push
from .verify import verify_components, verify_file

LIBRARY_SUFFIXES = (".json", ".tools")

# convert_file outcomes: written and verified / nothing to write / error
OK, EMPTY, FAILED = "ok", "empty", "failed"
USER_LIBRARY = "CamCraft's user component library"  # --components without a FILE


def _color_on(stream) -> bool:
    if os.environ.get("NO_COLOR"):
        return False
    if os.environ.get("FORCE_COLOR"):
        return True
    return hasattr(stream, "isatty") and stream.isatty()


def red(text: str) -> str:
    return f"\033[31m{text}\033[0m" if _color_on(sys.stderr) else text


def green(text: str) -> str:
    return f"\033[32m{text}\033[0m" if _color_on(sys.stdout) else text


def plural(word: str, n: int) -> str:
    return word if n == 1 else word + "s"


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="fusitool2craftool",
        description="Convert a Fusion 360 tool library (.tools/.json) to a CamCraft "
        "tool library (.camtools), and optionally import it into a running CamCraft.",
    )
    p.add_argument("input", type=Path,
                   help="Fusion 360 tool library (.tools or .json), or a folder of them "
                   "(e.g. the ExportAllToolLibraries export; searched recursively)")
    p.add_argument("-o", "--output", type=Path,
                   help="output .camtools file (default: next to the input); for a folder "
                   "input, an output folder that gets the same subfolders")
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")

    conv = p.add_argument_group("conversion")
    conv.add_argument("--preset", help="Fusion preset name to take rpm/feed from (default: each tool's first)")
    conv.add_argument("--material", choices=MATERIALS, metavar="WORD",
                      help="CamCraft workpiece material the presets are for "
                      f"({', '.join(RELEASED_MATERIALS)})")
    conv.add_argument("--unreleased-materials", action="store_true",
                      help="allow material words CamCraft has only after its latest release "
                      f"(now: {', '.join(UNRELEASED_MATERIALS) or 'none'})")
    conv.add_argument("--unreleased-tapers", action="store_true",
                      help=argparse.SUPPRESS)  # no effect: tapered mills are written since CamCraft 0.27.0 (#10)
    conv.add_argument("--all-presets", action="store_true",
                      help="also write one cutting data row per Fusion preset whose name names a "
                      "CamCraft material (e.g. '6061 aluminum', '4140 steel', 'acetal'); "
                      "the others are listed")
    conv.add_argument("--holder-d", type=float, default=50.0, metavar="MM",
                      help="holder diameter for tools without a Fusion holder (default 50)")
    conv.add_argument("--holder-len", type=float, default=40.0, metavar="MM",
                      help="holder length for tools without a Fusion holder (default 40)")
    conv.add_argument("--default-holder", metavar="NAME",
                      help="stand-alone Fusion holder (its description or product id) for tools without "
                           "a holder, drawn at each tool's own stick-out; beats --holder-d/--holder-len")
    conv.add_argument("--holders", type=Path, metavar="PATH",
                      help="Fusion library, or folder of them, to find --default-holder in (default: the input)")
    dflt = p.add_argument_group(
        "defaults for tools Fusion gives no speed or feed",
        "Each takes a number for every tool, or KIND=number for one CamCraft kind "
        f"({', '.join(DEFAULT_KINDS)}); repeat for several kinds. A kind's own default "
        "beats the global one; an explicit rpm/feed beats --default-vc/--default-fz.")
    dflt.add_argument("--default-rpm", action="append", default=[], metavar="[KIND=]RPM",
                      help="spindle speed, e.g. 18000 or drill=3000")
    dflt.add_argument("--default-feed", action="append", default=[], metavar="[KIND=]MM_MIN",
                      help="feed in mm/min, e.g. 1000 or drill=150")
    dflt.add_argument("--default-vc", action="append", default=[], metavar="[KIND=]M_MIN",
                      help="cutting speed in m/min: rpm = v_c x 1000 / (pi x D)")
    dflt.add_argument("--default-fz", action="append", default=[], metavar="[KIND=]MM",
                      help="chip load in mm per tooth: feed = rpm x flutes x f_z (needs Fusion's flute count)")
    dflt.add_argument("--turning-d", type=float, default=50.0, metavar="MM",
                      help="work diameter a lathe tool's rpm is computed for from its surface speed (default 50)")
    dflt.add_argument("--max-rpm", type=float, metavar="RPM",
                      help="cap for an rpm computed from --default-vc (your spindle's maximum)")
    conv.add_argument("--holder-cylinders", action="store_true",
                      help="write Fusion holders as one cylinder (largest diameter x total height) "
                           "instead of their drawn outline")
    conv.add_argument("--strict", action="store_true",
                      help="fail instead of skipping tools that cannot be converted")

    hold = p.add_argument_group(
        "stand-alone holders (CamCraft 0.28.0 and newer)",
        "Fusion's stand-alone holders become CamCraft tool components, in a .camcomponents "
        "file next to the .camtools. Their spindle taper and tool bore are read from the name; "
        "a holder whose name does not state both is skipped.")
    hold.add_argument("--components", nargs="?", const=USER_LIBRARY, type=str, metavar="FILE",
                      help="merge the holders into this component library file instead (a holder of the "
                           "same id is replaced, all else is kept); without FILE, into CamCraft's user "
                           "component library, which CamCraft reads at its next start")
    hold.add_argument("--no-components", action="store_true", help="do not convert stand-alone holders")

    live = p.add_argument_group("import into a running CamCraft (optional)")
    live.add_argument("--push", type=int, metavar="PORT",
                      help="import the result into the CamCraft window started with --mcp-port PORT")
    live.add_argument("--check", action="store_true",
                      help="verify the result by importing it into a headless CamCraft, and by having it "
                           "read the component library (needs camcraft-cli)")
    live.add_argument("--host", default="127.0.0.1", help="CamCraft host (default 127.0.0.1)")
    live.add_argument("--mode", choices=MODES, default="update",
                      help="import mode (default update: same-named tools are refreshed)")
    live.add_argument("--camcraft-cli", default="camcraft-cli", metavar="PATH",
                      help="path to camcraft-cli (default: from PATH)")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        defaults = parse_defaults(args)
    except ValueError as e:
        print(red(f"error: {e}"), file=sys.stderr)
        return 1
    if args.holders and not args.default_holder:
        print(red("error: --holders needs --default-holder NAME"), file=sys.stderr)
        return 1
    if args.components and args.no_components:
        print(red("error: --components and --no-components exclude each other"), file=sys.stderr)
        return 1
    if args.components == USER_LIBRARY:
        where = comps.user_library_path(os.environ, "nt" if os.name == "nt" else sys.platform)
        if where is None:
            print(red("error: no home folder to find CamCraft's component library in; give --components FILE"),
                  file=sys.stderr)
            return 1
        args.components = where
    elif args.components:
        args.components = Path(args.components)
    try:
        default_holder = load_holder(args) if args.default_holder is not None else None
    except (FusionLibraryError, ValueError) as e:
        print(red(f"error: {e}"), file=sys.stderr)
        return 1
    options = Options(
        default_holder=default_holder,
        **defaults,
        holder_bodies=not args.holder_cylinders,
        preset=args.preset,
        material=args.material,
        holder_d=args.holder_d,
        holder_len=args.holder_len,
        all_presets=args.all_presets,
        unreleased_materials=args.unreleased_materials,
    )
    try:
        convert([], options)  # checks --material against the CamCraft it is for
    except ValueError as e:
        print(red(f"error: {e}"), file=sys.stderr)
        return 1
    if args.input.is_dir():
        return convert_folder(args, options)
    output = args.output or args.input.with_suffix(camtools.EXTENSION)
    return 0 if convert_file(args.input, output, args, options) in (OK, EMPTY) else 1


def parse_defaults(args) -> dict:
    """--default-rpm/feed/vc/fz values ("1000" or "drill=150") as Options fields."""
    out: dict = {"kind_defaults": {}, "max_rpm": args.max_rpm, "turning_d": args.turning_d}
    for field in ("rpm", "feed", "vc", "fz"):
        for text in getattr(args, f"default_{field}"):
            kind, _, value = text.rpartition("=")
            kind = kind.strip().lower()
            try:
                number = float(value)
            except ValueError:
                raise ValueError(f"--default-{field} {text!r}: expected a number or KIND=number") from None
            if kind:
                out["kind_defaults"].setdefault(kind, {})[field] = number
            else:
                out[f"default_{field}"] = number
    return out


def load_holder(args) -> dict:
    """The Fusion holder --default-holder names, from --holders or the input."""
    source = args.holders or args.input
    entries: list[dict] = []
    for path in library_files(source) if source.is_dir() else [source]:
        try:
            entries += load_library(path)
        except FusionLibraryError:
            if not source.is_dir():
                raise
            # a folder's broken library is reported when it is converted
    return find_holder(args.default_holder, entries)


def library_files(folder: Path) -> list[Path]:
    """Fusion library files under ``folder`` (recursive, sorted, hidden files left out)."""
    return sorted(
        p for p in folder.rglob("*")
        if p.is_file() and p.suffix.lower() in LIBRARY_SUFFIXES and not p.name.startswith(".")
    )


def convert_folder(args, options: Options) -> int:
    if args.push is not None:
        print(red("error: --push takes one library at a time (tools with the same name or "
                  "T number in two libraries would overwrite each other); push the .camtools "
                  "files one by one"), file=sys.stderr)
        return 1
    files = library_files(args.input)
    if not files:
        print(red(f"error: no .json or .tools files in {args.input}"), file=sys.stderr)
        return 1
    out_root = args.output
    counts = Counter()
    for src in files:
        rel = src.relative_to(args.input)
        output = (out_root / rel if out_root else src).with_suffix(camtools.EXTENSION)
        output.parent.mkdir(parents=True, exist_ok=True)
        print(f"== {rel}")
        counts[convert_file(src, output, args, options, quiet_empty=True)] += 1
    summary = (f"{len(files)} {'library' if len(files) == 1 else 'libraries'}: "
               f"{counts[OK]} converted, {counts[EMPTY]} without convertible tools, "
               f"{counts[FAILED]} failed")
    if counts[FAILED]:
        print(red(f"error: {summary}"), file=sys.stderr)
        return 1
    print(green(summary))
    return 0


def print_preset_report(report: Counter, limit: int = 15) -> None:
    """--all-presets: which preset names became which material rows."""
    matched = [(k, n) for k, n in report.items() if k[1] in MATERIALS]
    other = [(k, n) for k, n in report.items() if k[1] not in MATERIALS]
    for title, rows in (("cutting rows from presets", matched),
                        ("presets not written as rows", other)):
        if not rows:
            continue
        print(f"{title}:")
        rows.sort(key=lambda kn: (-kn[1], kn[0]))
        for (name, outcome), n in rows[:limit]:
            print(f"  '{name}' -> {outcome} ({n} {plural('tool', n)})")
        if len(rows) > limit:
            print(f"  ... and {len(rows) - limit} more")


def convert_file(src: Path, output: Path, args, options: Options, quiet_empty: bool = False) -> str:
    """Convert, write, verify (and optionally check/push) one library: its tools and its holders."""
    try:
        entries = load_library(src)
    except FusionLibraryError as e:
        print(red(f"error: {e}"), file=sys.stderr)
        return FAILED

    result = convert(entries, options)
    holders = None if args.no_components else comps.convert_holders(entries)
    for w in result.warnings:
        print(f"warning: {w}", file=sys.stderr)
    for s in result.skipped:
        what = f" [{s.category}]" if s.category else ""
        print(red(f"skipped{what}: {s.name}: {s.reason}"), file=sys.stderr)
    families = Counter(s.category for s in result.skipped if s.category)
    if families:
        listed = ", ".join(f"{n} {plural(cat, n)}" for cat, n in sorted(families.items()))
        print(red(f"NOT IMPORTED: {listed} - CamCraft has no tool type for them, "
                  f"so they are skipped"), file=sys.stderr)
    if options.all_presets:
        print_preset_report(result.presets)
    for how, n in sorted(result.defaults.items(), key=lambda kv: (-kv[1], kv[0])):
        print(f"defaults: {n} {plural('tool', n)} got {how}")
    if holders is not None:
        for w in holders.warnings:
            print(f"warning: holder {w}", file=sys.stderr)
        for s in holders.skipped:
            print(red(f"skipped [holder]: {s.name}: {s.reason}"), file=sys.stderr)
    elif result.holders:
        print(f"{result.holders} stand-alone {plural('holder', result.holders)} not converted (--no-components)")
    if args.strict and (result.skipped or (holders and holders.skipped)):
        n = len(result.skipped) + len(holders.skipped if holders else [])
        print(red(f"error: {n} tool(s) or holder(s) could not be converted (--strict)"), file=sys.stderr)
        return FAILED

    rows = holders.components if holders else []
    if not result.tools and not rows:
        if not result.input_tools:
            if result.holders:
                print(f"no tools in {src.name}, and none of its {result.holders} "
                      f"{plural('holder', result.holders)} could be converted - nothing written")
            else:
                print(f"no tools in {src.name} - nothing written")
            return EMPTY
        if quiet_empty:
            print(f"no convertible tools in {src.name} (all skipped) - nothing written")
            return EMPTY
        print(red("error: no tools could be converted"), file=sys.stderr)
        return FAILED
    if result.tools and write_tools(result, output, args) == FAILED:
        return FAILED
    if rows and write_holders(holders, output, args) == FAILED:
        return FAILED
    return OK


def write_tools(result, output: Path, args) -> str:
    written = camtools.write(result, output)
    print(f"wrote {len(result.tools)} tool(s) to {written}"
          + (f" ({len(result.skipped)} skipped)" if result.skipped else ""))

    forms = sum(t["definition"]["kind"] == "form_mill" for t in result.tools)
    if forms:
        print(f"warning: {forms} {plural('form mill', forms)} in {written.name}: CamCraft 0.27.0 imports them "
              f"with their outline, but no operation cuts with a form mill yet", file=sys.stderr)
    tapers = sum("tip_form" in t["definition"] for t in result.tools)
    if tapers:
        print(f"warning: {tapers} {plural('tapered mill', tapers)} in {written.name}: CamCraft 0.27.0 "
              f"imports them, but no operation cuts with a flat or ball tip yet (needs CamCraft 0.27.0 or newer)", file=sys.stderr)

    problems = verify_file(written, result)
    if problems:
        for p in problems:
            print(red(f"mismatch: {p}"), file=sys.stderr)
        print(red(f"error: {written} does not match the Fusion library "
                  f"({len(problems)} problem(s)) - do not import it"), file=sys.stderr)
        return FAILED
    print(green(f"verified: all {len(result.tools)} tool(s) in {written.name} match the Fusion data"))

    if args.check:
        try:
            summary = push(written, None, mode="add", cli=args.camcraft_cli)
        except PushError as e:
            print(red(f"error: CamCraft check failed: {e}"), file=sys.stderr)
            return FAILED
        print(f"CamCraft accepts the file: {summary}")

    if args.push is not None:
        try:
            summary = push(written, args.push, host=args.host, mode=args.mode, cli=args.camcraft_cli)
        except PushError as e:
            print(red(f"error: {e}"), file=sys.stderr)
            return FAILED
        print(f"imported into CamCraft ({args.mode}): {summary}")
    return OK


def write_holders(holders: comps.Components, output: Path, args) -> str:
    """Write (or merge) the converted holders, read them back and optionally have CamCraft read the file."""
    rows = holders.components
    target = args.components or output.with_suffix(comps.EXTENSION)
    try:
        written, added, replaced = comps.write(rows, target, merge_into=bool(args.components))
    except (OSError, ValueError) as e:
        print(red(f"error: holders not written: {e}"), file=sys.stderr)
        return FAILED
    n = len(rows)
    skipped = f" ({len(holders.skipped)} skipped)" if holders.skipped else ""
    if args.components:
        kept = n - added - replaced
        print(f"merged {n} {plural('holder', n)} into {written}{skipped}: {added} added, {replaced} replaced"
              + (f", {kept} already there" if kept else ""))
    else:
        print(f"wrote {n} {plural('holder', n)} to {written}{skipped}")
    problems = verify_components(written, rows, holders.sources)
    if problems:
        for p in problems:
            print(red(f"mismatch: {p}"), file=sys.stderr)
        print(red(f"error: {written} does not match the Fusion holders ({len(problems)} problem(s))"),
              file=sys.stderr)
        return FAILED
    print(green(f"verified: all {n} {plural('holder', n)} in {written.name} match the Fusion data"))
    if args.check:
        try:
            listed = check_components(written, cli=args.camcraft_cli)
        except PushError as e:
            print(red(f"error: CamCraft check failed: {e}"), file=sys.stderr)
            return FAILED
        print(f"CamCraft reads the component library: {listed} {plural('component', listed)}")
    if not args.components:
        print("CamCraft reads holders from its own component library: add --components to merge them into it")
    return OK


if __name__ == "__main__":
    sys.exit(main())
