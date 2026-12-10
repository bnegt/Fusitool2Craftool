"""Stand-alone Fusion holders as CamCraft tool components (#14)."""

import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from fusitool2craftool import components as comps
from fusitool2craftool.cli import main
from fusitool2craftool.components import HolderRefused, clamp_code, convert_holders, holder_component, taper_code
from fusitool2craftool.fusion import load_library
from fusitool2craftool.verify import compare_component, verify_components

from .test_convert import PRIVATE, holder, tool


def fusion_holder(description="BT40 ER32 COLLET CHUCK X 70MM GAGE LENGTH", gauge=70.0,
                  segments=((22.5, 50, 50), (45.5, 44, 44), (2, 63, 63), (25, 63, 63)), guid="g-1", **extra):
    """A vendor-style holder: the taper drawn above the gauge line, as Haas and SCHUNK do."""
    return holder(description, segments=segments, guid=guid, gaugeLength=gauge, **extra)


class CodeTests(unittest.TestCase):
    def test_tapers_vendors_write(self):
        for text, want in [
            ("SK30 - D=12 mm; A=60 mm - Shrink Fit Chuck Standard", "SK30"),
            ("TRIBOS-S JIS-BT40 D16x85", "BT40"),
            ("TENDO E compact BT-DC40 D12x58", "BT40"),
            ("CT40 3/8\" SHRINK FIT HOLDER", "CAT40"),  # Haas
            ("HSK63A 1/4\" SHRINK FIT HOLDER", "HSK-A63"),
            ("HSK-F80M - D=10 mm", "HSK-F80"),
            ("ER25 HSK-A40x80", "HSK-A40"),
            ("TENDO Platinum SCAPTO C5 D18x90", "PSC50"),
            ("TTS-ER20 Holder", "TTS"),
            ("SK40/DIN 14MM END MILL HOLDER", "SK40"),
        ]:
            with self.subTest(text):
                self.assertEqual(taper_code(text), want)

    def test_unclear_tapers_refuse(self):
        for text, why in [("MariTool ER32-2.35 VM3", "no spindle taper"),
                          ("R8 ER32 COLLET CHUCK", "'R8'"),
                          ("ISO30 ER16 COLLET CHUCK", "'ISO30'"),
                          ("HSK100 ER32", "'HSK'"),  # the form is not stated
                          ("BT40 to CAT40 adapter", "two spindle tapers")]:
            with self.subTest(text), self.assertRaisesRegex(HolderRefused, why):
                taper_code(text)

    def test_bores_vendors_write(self):
        for text, want in [
            ("SK30 - D=12 mm; A=60 mm - Shrink Fit Chuck Standard", "CYL 12"),
            ("BT40 - D=5/8\"; A=2.56\" - Shrink Fit Chuck Standard", "CYL 15.875"),
            ("TRIBOS-S CAT40 D3/4\"x150", "CYL 19.05"),
            ("TRIBOS-S CAT50 D1 1/4\"x150", "CYL 31.75"),
            ("TENDO Platinum JIS-BT50 D32x120", "CYL 32"),  # SCHUNK: no unit is mm
            ("BT40 25MM SHRINK FIT HOLDER X 160MM GAGE LENGTH", "CYL 25"),
            ("BT30 12MM HYDRAULIC CHUCK X 50.8MM GAGE LENGTH", "CYL 12"),
            ("BT40 1-1/4\" END MILL HOLDER X 65MM GAGE LENGTH", "WELDON 31.75"),
            ("\"TTS-1/2\"\" Set Screw Holder\"", "WELDON 12.7"),  # a CSV export's doubled quotes
            ("Maritool .375-3.0 End Mill Weldon | CAT40 .375-3.0", "WELDON 9.525"),
            ("CT50 SHELL MILL HOLDER, 1-1/2\" PILOT DIAMETER X 4\" GAGE LENGTH", "ARBOR 38.1"),
            ("Maritool CAT40 FMA1.25-1.5", "ARBOR 31.75"),
            ("BT40 ER16M COLLET CHUCK X 100MM GAGE LENGTH", "ER16"),
            ("Maritool CAT40-ER32-2.35", "ER32"),
        ]:
            with self.subTest(text):
                self.assertEqual(clamp_code(text), want)

    def test_unclear_bores_refuse(self):
        for text, why in [
            ("BT40 SHRINK FIT HOLDER", "no bore diameter"),
            ("BT40 12 Shrink Fit", "no bore diameter"),  # 12 mm or 12 inches: no unit to be sure of
            ("BT40 ER16 to ER32 Shrink Fit", "two ways"),
            ("BT40 NPU13 NC KEYLESS DRILL CHUCK", "'DRILL CHUCK'"),
            ("CT40 25MM BROACHING TOOL HOLDER", "'BROACH'"),
            ("Blum TC50/TC60 with BT40 - BTH 50", "nothing CamCraft can read"),
        ]:
            with self.subTest(text), self.assertRaisesRegex(HolderRefused, why):
                clamp_code(text)


class ComponentTests(unittest.TestCase):
    def test_component_row(self):
        row, warnings = holder_component(fusion_holder())
        self.assertEqual(warnings, [])
        self.assertEqual(row["id"], "fusion-holder:g-1")
        self.assertEqual(row["item"], {"adaptive": {"mcs": "BT40", "csw": "ER32"}})
        geo = row["geometry"]
        self.assertEqual(geo["ports"], [{"name": "CSW", "frame": {"origin": [0.0, 0.0, -70.0], "z": [0.0, 0.0, 1.0],
                                                                  "x": [1.0, 0.0, 0.0]}}])
        # the nose at the body's base, cut at the gauge line: the 2 mm flange
        # stub of the third segment is in, the taper above it out
        self.assertEqual(geo["body"]["base"], -70.0)
        pts = geo["body"]["points"]
        self.assertEqual(pts[0], [0.0, 0.0, 0.0])
        self.assertEqual(pts[-1], [70.0, 0.0, 0.0])
        self.assertEqual(max(p[1] for p in pts), 31.5)
        self.assertEqual(compare_component(row, fusion_holder()), [])

    def test_inch_holder(self):
        h = fusion_holder("CT40 1/2\" SHRINK FIT HOLDER X 2\" GAGE LENGTH", unit="inches", gauge=2.0,
                          segments=((1.5, 1, 1.2), (0.5, 1.75, 1.75), (1, 1.75, 1.75)))
        row, _ = holder_component(h)
        self.assertEqual(row["item"]["adaptive"], {"mcs": "CAT40", "csw": "CYL 12.7"})
        self.assertEqual(row["geometry"]["body"]["base"], -50.8)
        self.assertEqual(row["geometry"]["body"]["points"][-1][0], 50.8)
        self.assertEqual(compare_component(row, h), [])

    def test_gauge_line_inside_a_cone(self):
        h = fusion_holder(segments=((60, 40, 40), (20, 40, 60)), gauge=70)
        row, _ = holder_component(h)
        pts = row["geometry"]["body"]["points"]
        self.assertEqual(pts[-2], [70.0, 25.0, 0.0])  # halfway up the cone
        self.assertEqual(compare_component(row, h), [])

    def test_without_a_gauge_length(self):
        h = fusion_holder(gauge=None)
        del h["gaugeLength"]
        row, warnings = holder_component(h)
        self.assertEqual(row["geometry"]["body"]["base"], -95.0)
        self.assertIn("no gauge length", warnings[0])

    def test_refusals(self):
        for h, why in [(fusion_holder(guid=None), "guid"),
                       (fusion_holder(description="", **{"product-id": ""}), "no description"),
                       (fusion_holder(gauge=200), "above the top"),
                       (fusion_holder(segments=()), "no segments"),
                       (fusion_holder(description="Vacuum"), "no spindle taper")]:
            with self.subTest(why), self.assertRaisesRegex(HolderRefused, why):
                holder_component(h)

    def test_library(self):
        lib = [tool(), fusion_holder(guid="a"), fusion_holder(guid="a"), fusion_holder(description="Vacuum", guid="b"),
               fusion_holder(guid="c", description="BT40 ER16 COLLET CHUCK")]
        r = convert_holders(lib)
        self.assertEqual([c["id"] for c in r.components], ["fusion-holder:a", "fusion-holder:c"])
        self.assertEqual([s.reason for s in r.skipped], ["its name states no spindle taper"])
        r = convert_holders([fusion_holder(guid="a"), fusion_holder(guid="a", gauge=60)])
        self.assertIn("same Fusion guid", r.skipped[0].reason)

    def test_the_check_sees_a_changed_row(self):
        h = fusion_holder()
        good, _ = holder_component(h)
        for change, why in [
            (lambda r: r["item"]["adaptive"].update(mcs="BT45"), "machine side code"),
            (lambda r: r["item"]["adaptive"].update(csw="CYL 12.0"), "as CamCraft writes it"),
            (lambda r: r["item"]["adaptive"].update(csw="BT40"), "workpiece side code"),
            (lambda r: r["geometry"]["ports"][0]["frame"].update(origin=[0, 0, -60]), "the port"),
            (lambda r: r["geometry"]["body"].update(base=-60), "body base"),
            (lambda r: r["geometry"]["body"]["points"][2].__setitem__(1, 10.0), "thinner"),
            (lambda r: r["geometry"]["body"]["points"].append([80.0, 0.0, 0.0]), "ends at z"),
            (lambda r: r.update(id="builtin:x"), "built-in space"),
        ]:
            with self.subTest(why):
                row = json.loads(json.dumps(good))
                change(row)
                self.assertTrue(any(why in p for p in compare_component(row, h)), compare_component(row, h))


class FileTests(unittest.TestCase):
    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = main([str(a) for a in argv])
        return code, out.getvalue() + err.getvalue()

    def test_written_next_to_the_tools(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "lib.json"
            src.write_text(json.dumps({"data": [tool(), fusion_holder(), fusion_holder(description="R8", guid="x")]}))
            code, out = self.run_cli(src)
            self.assertEqual(code, 0, out)
            self.assertIn("wrote 1 holder to", out)
            self.assertIn("skipped [holder]: R8:", out)
            self.assertIn("verified: all 1 holder in lib.camcomponents", out)
            doc = json.loads(src.with_suffix(".camcomponents").read_text())
            self.assertEqual((doc["format"], doc["version"], doc["units"]), ("camcraft-components", 1, "mm"))
            self.assertEqual(len(doc["components"]), 1)
            self.assertTrue(src.with_suffix(".camtools").exists())

    def test_holder_only_library(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "holders.json"
            src.write_text(json.dumps({"data": [fusion_holder()]}))
            code, out = self.run_cli(src)
            self.assertEqual(code, 0, out)
            self.assertFalse(src.with_suffix(".camtools").exists())
            self.assertTrue(src.with_suffix(".camcomponents").exists())

    def test_merge_keeps_what_is_there(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            lib = tmp / "components.camcomponents"
            mine = {"id": "my-collet", "name": "mine", "item": {"adaptive": {"mcs": "ER32", "csw": "CYL 6"}}}
            lib.write_text(json.dumps({"format": "camcraft-components", "version": 1, "units": "mm",
                                       "components": [mine]}))
            src = tmp / "holders.json"
            src.write_text(json.dumps({"data": [fusion_holder()]}))
            code, out = self.run_cli(src, "--components", lib)
            self.assertEqual(code, 0, out)
            self.assertIn("1 added, 0 replaced", out)
            rows = json.loads(lib.read_text())["components"]
            self.assertEqual([r["id"] for r in rows], ["my-collet", "fusion-holder:g-1"])
            self.assertEqual(rows[0], mine)
            code, out = self.run_cli(src, "--components", lib)
            self.assertIn("0 added, 0 replaced, 1 already there", out)
            src.write_text(json.dumps({"data": [fusion_holder(gauge=60)]}))
            code, out = self.run_cli(src, "--components", lib)
            self.assertIn("0 added, 1 replaced", out)
            self.assertFalse(src.with_suffix(".camcomponents").exists())

    def test_merge_refuses_a_file_that_is_no_library(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            bad = tmp / "x.camcomponents"
            bad.write_text(json.dumps({"format": "camcraft-tools"}))
            src = tmp / "holders.json"
            src.write_text(json.dumps({"data": [fusion_holder()]}))
            code, out = self.run_cli(src, "--components", bad)
            self.assertEqual(code, 1)
            self.assertIn("not a component library", out)
            self.assertEqual(json.loads(bad.read_text()), {"format": "camcraft-tools"})

    def test_user_library_path(self):
        self.assertEqual(comps.user_library_path({"CAMCRAFT_COMPONENTS": "/c"}, "linux"),
                         Path("/c/components.camcomponents"))
        self.assertEqual(comps.user_library_path({"HOME": "/h"}, "linux"),
                         Path("/h/.local/share/camcraft/components/components.camcomponents"))
        self.assertEqual(comps.user_library_path({"HOME": "/h", "XDG_DATA_HOME": "/x"}, "linux"),
                         Path("/x/camcraft/components/components.camcomponents"))
        self.assertEqual(comps.user_library_path({"HOME": "/h"}, "darwin"),
                         Path("/h/Library/Application Support/camcraft/components/components.camcomponents"))
        self.assertIsNone(comps.user_library_path({"HOME": "relative"}, "linux"))

    def test_no_components(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "lib.json"
            src.write_text(json.dumps({"data": [tool(), fusion_holder()]}))
            code, out = self.run_cli(src, "--no-components")
            self.assertEqual(code, 0, out)
            self.assertIn("1 stand-alone holder not converted (--no-components)", out)
            self.assertFalse(src.with_suffix(".camcomponents").exists())


class PrivateLibraryTests(unittest.TestCase):
    """Every holder in the test libraries converts and checks, or is skipped by name."""

    def test_private_libraries(self):
        files = sorted(p for p in PRIVATE.rglob("*") if p.suffix.lower() in (".json", ".tools"))
        if not files:
            self.skipTest("no libraries under private/ (see TEST_LIBRARIES.md)")
        converted = 0
        with tempfile.TemporaryDirectory() as tmp:
            for src in files:
                try:
                    entries = load_library(src)
                except ValueError:
                    continue
                r = convert_holders(entries)
                if not r.components:
                    continue
                with self.subTest(library=str(src.relative_to(PRIVATE))):
                    path, _, _ = comps.write(r.components, Path(tmp) / "out.camcomponents")
                    self.assertEqual(verify_components(path, r.components, r.sources), [])
                    converted += len(r.components)
        self.assertGreater(converted, 0)


if __name__ == "__main__":
    unittest.main()
