import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from lxml import etree
from pypdf.generic import ArrayObject, NameObject

from backends.batch_production import prepare_batch
from backends.design_tokens import recolor_changes
from backends.recipes import BLEND_ENVELOPE_ACTIONS, LIVE_EFFECT, PATHFINDER_ACTIONS
from backends.reimport_cleaner import SVG, audit_pdf_reimport, clean_svg
from core.session import DiskToken
from ir.compiler import compile_batch_variant, compile_plan
from ir.validator import validate_plan
from phase1_fixtures import dictionary, stream, write_print_pdf

HOST = Path(__file__).with_name("phase23_es3_host.js").read_text(encoding="utf-8")
CSCRIPT = shutil.which("cscript.exe")


class ReimportTests(unittest.TestCase):
    def test_svg_nested_clips_units_color_editable_text_and_layer_id(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source, output = root / "source.svg", root / "clean.svg"
            source.write_text('''<svg xmlns="http://www.w3.org/2000/svg" xmlns:ink="urn:layer"
                  width="96px" height="25.4mm" viewBox="0 0 96 96">
                <defs><clipPath id="C"><rect width="40" height="40"/></clipPath>
                <clipPath id="B" clipPathUnits="objectBoundingBox"><rect width="1" height="1"/></clipPath></defs>
                <g id="art" ink:groupmode="layer" ink:label="Packaging">
                  <g><g/><g clip-path="url(#C)"><g clip-path="url(#C)">
                    <text id="editable" x="2.54cm" y="12" fill="#001122">配方<tspan> Text</tspan></text>
                  </g></g></g>
                  <g clip-path="url(#B)"><g clip-path="url(#B)"><path d="M0 0L2 2"/></g></g>
                </g></svg>''', encoding="utf-8")
            original = DiskToken.capture(source)
            report = clean_svg(source, output)
            self.assertEqual(report["flattened_duplicate_clips"], 1)
            self.assertEqual(report["flattened_groups"], 2)
            self.assertEqual(report["text_nodes"], [{"id": "editable", "text": "配方 Text"}])
            self.assertEqual(report["swatches"], {"#001122": 1})
            self.assertEqual(report["layers"], [{"id": "art", "label": "Packaging"}])
            node = etree.parse(str(output)).getroot()
            self.assertEqual((node.get("width"), node.get("height"), node.get("viewBox")), ("72pt", "72pt", "0 0 96 96"))
            text = node.find(".//" + SVG + "text")
            self.assertEqual((text.get("x"), text.get("y")), ("72pt", "12"))
            self.assertEqual(len(node.xpath("//*[@clip-path='url(#B)']")), 2)
            self.assertEqual(DiskToken.capture(source), original)
            with self.assertRaisesRegex(ValueError, "new"):
                clean_svg(source, output)

    def test_svg_preserves_cascade_and_rebases_relative_assets(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "origin.svg"
            source.write_text('<svg xmlns="http://www.w3.org/2000/svg"><style>g &gt; path {fill:red}</style>'
                              '<g><path d="M0 0"/></g></svg>', encoding="utf-8")
            inspected = clean_svg(source)
            self.assertTrue(inspected["stylesheet_preserved"])
            self.assertEqual(inspected["flattened_groups"], 0)
            target = root / "target"
            target.mkdir()
            source.write_text('<svg xmlns="http://www.w3.org/2000/svg" width="1in" height="96">'
                              '<image href="assets/photo%20one.png" width="1in"/></svg>', encoding="utf-8")
            result = clean_svg(source, target / "new.svg", unit="mm")
            self.assertEqual(result["rebased_links"], 1)
            node = etree.parse(str(target / "new.svg")).getroot()
            self.assertEqual((node.get("width"), node.get("height")), ("25.4mm", "25.4mm"))
            self.assertEqual(node.find(SVG + "image").get("href"), "../assets/photo%20one.png")
            source.write_text('<!DOCTYPE svg [<!ENTITY a "test">]><svg xmlns="http://www.w3.org/2000/svg">&a;</svg>',
                              encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "DTD"):
                clean_svg(source)

    def test_pdf_supplier_structure_font_outlining_and_plate_changes(self):
        def inks(writer):
            return dictionary(
                ColorSpace=dictionary(SP=ArrayObject([NameObject("/Separation"), NameObject("/BrandRed"),
                                                     NameObject("/DeviceCMYK"), dictionary()])),
                XObject=dictionary(Logo=stream(writer, b"/SP cs 0.7 scn 1 1 10 10 re f",
                                               Subtype=NameObject("/Form"))),
                Font=dictionary(F1=dictionary(Type=NameObject("/Font"), Subtype=NameObject("/Type1"),
                                              BaseFont=NameObject("/ABCDEF+Helvetica"))),
            )

        with tempfile.TemporaryDirectory() as temp:
            ref, returned = (Path(temp) / filename for filename in ("sent.pdf", "supplier.pdf"))
            write_print_pdf(ref, b"q /Logo Do Q BT /F1 12 Tf 50 50 Td (Pack label) Tj ET", resources=inks)
            write_print_pdf(returned, b"0 1 0 0 k 25 25 15 30 re f")
            report = audit_pdf_reimport(ref, returned)
            self.assertEqual(report["reference"]["pages"][0]["form_placements"], 1)
            self.assertEqual(report["reference"]["pages"][0]["max_form_depth"], 1)
            self.assertEqual(report["text_retention"]["reference_characters"], 9)
            self.assertEqual(report["text_retention"]["fraction"], 0)
            self.assertEqual(report["text_retention"]["native_text_frame_editability"], "unobserved")
            self.assertEqual(report["changes"]["non_outlined_fonts"]["removed"], ["Helvetica"])
            self.assertFalse(report["reference"]["non_outlined_fonts"]["Helvetica"]["embedded_on_all_uses"])
            self.assertEqual(report["changes"]["spot_inks"]["removed"], ["BrandRed"])
            self.assertIn("Magenta", report["changes"]["observed_separations"]["added"])
            self.assertIn("BrandRed", report["changes"]["observed_separations"]["removed"])
            self.assertEqual(report["page_structure_changes"][0]["count_deltas"]["text_show_operators"], -1)


def target(name):
    return {"agent_id": name}


def step(op, step_id, **args):
    return {"op": op, "step_id": step_id, **args}


def plan(temp, operations):
    source = str(Path(temp) / "original.ai")
    document = {"document_id": source, "revision": "f" * 64, "artboards": [{"index": 0}],
                "items": [
                    {"agent_id": "p1", "kind": "path", "fill": {"space": "SPOT", "name": "Brand Spot"}},
                    {"agent_id": "p2", "kind": "path"}, {"agent_id": "repeat", "kind": "path"},
                    {"agent_id": "width", "kind": "path", "stroke_width_pt": 2.5,
                     "stroke": {"space": "CMYK", "channels": [30, 0, 0, 0]}},
                    {"agent_id": "label", "kind": "text"}, {"agent_id": "raster", "kind": "image"},
                    {"agent_id": "link", "kind": "linked_image"},
                ]}
    payload = {"schema_version": "1.0", "document_id": source, "expected_revision": "f" * 64, "operation_key": "p23",
               "unit": "pt", "artboard_index": 0, "ops": operations}
    return payload, document


class Phase23IRTests(unittest.TestCase):
    def build(self, temp, operations):
        request, document = plan(temp, operations)
        validated = validate_plan(request, scene=document)
        self.assertTrue(validated.passed, validated.report())
        native = compile_plan(validated, source_path=request["document_id"], draft_path=Path(temp) / "draft.ai",
                              output_path=Path(temp) / "result.ai")
        self.assertNotRegex(native, r"\b(?:const|let)\s|=>|__VECTOR_OP_PLAN_CONFIG__")
        return native

    def cscript(self, temp, native, prelude=""):
        script = Path(temp) / "program.js"
        script.write_text(HOST + "\n" + prelude + "\nvar receipt = " + native.rstrip() +
                          ";\nWScript.Echo(receipt);\nWScript.Echo(events.join('|'));\n", encoding="ascii")
        process = subprocess.run([CSCRIPT, "//Nologo", str(script)], capture_output=True, text=True, timeout=15)
        self.assertEqual(process.returncode, 0, process.stderr + process.stdout)
        lines = process.stdout.splitlines()
        return json.loads(lines[0]), lines[1].split("|")

    def test_dtcg_css_and_global_spots_with_strict_recipe_contract(self):
        css = ":root { --brand: #123; --alias: var(--brand); }"
        self.assertEqual(recolor_changes(css, {"Accent": "--alias"})[0]["color"],
                         {"space": "RGB", "channels": [17.0, 34.0, 51.0]})
        tokens = {"colors": {"brand": {"$type": "color", "$value": {"colorSpace": "cmyk", "components": [.3, 0, .5, 0]}},
                             "alias": {"$value": "{colors.brand}"}}}
        changes = recolor_changes(tokens, {"Brand Spot": "colors.alias"}, ["Brand Spot"])
        self.assertEqual(changes[0]["color"]["channels"], [30.0, 0.0, 50.0, 0.0])
        self.assertEqual(changes[0]["mode"], "global_spot")
        with self.assertRaisesRegex(ValueError, "Cyclic"):
            recolor_changes(":root { --a:var(--b); --b:var(--a); }", {"Accent": "--a"})
        self.assertGreaterEqual(len(LIVE_EFFECT.json_schema()["discriminator"]["mapping"]) +
                                len(PATHFINDER_ACTIONS) + len(BLEND_ENVELOPE_ACTIONS), 16)
        with tempfile.TemporaryDirectory() as temp:
            bad = [
                step("offset_path", "bad", target=target("p1"), offset_pt=4, join="freeform"),
                step("boolean_pathfinder", "bad", mode="unite", items=[target("p1"), target("p1")]),
                step("create_repeat", "bad", target=target("p1"),
                     repeat={"mode": "grid", "rows": 1, "columns": 32, "step_y": 0, "step_x": 0}),
                step("relink_or_embed_image", "bad", target=target("p1"), mode="relink", path="relative.png"),
                step("edit_text_style_ate", "bad", target=target("label"), character={"tracking": "10"}),
                step("recolor_swatches", "bad", changes=[{"name": "CutContour", "mode": "global_spot",
                     "color": {"space": "CMYK", "channels": [30, 0, 0, 0]}}]),
                step("manage_blend_or_envelope", "bad", mode="blend_make", items=[target("p1")]),
                step("image_trace_expand", "bad", target=target("label"), preset="Tracing"),
                step("apply_variable_stroke_profile", "bad", target=target("p2"), graphic_style="Profile"),
            ]
            for op in bad:
                with self.subTest(op=op["op"]):
                    request, document = plan(temp, [op])
                    self.assertFalse(validate_plan(request, scene=document).passed)

    @unittest.skipUnless(CSCRIPT, "Windows Script Host")
    def test_all_phase23_ops_compile_and_execute_in_cscript(self):
        with tempfile.TemporaryDirectory() as temp:
            operations = [
                step("offset_path", "offset", target=target("p1"), offset_pt=2.5, join="round"),
                step("create_repeat", "grid", target=target("repeat"),
                     repeat={"mode": "grid", "rows": 2, "columns": 2, "step_x": 12, "step_y": 9}),
                step("apply_variable_stroke_profile", "width-style", target=target("width"), graphic_style="Width Profile Carrier"),
                step("edit_text_style_ate", "type", target=target("label"), outline=True,
                     character={"style_name": "Print Text", "size_pt": 12.5, "leading_pt": 13},
                     paragraph={"style_name": "Print Heading", "kinsoku": "Hard", "justification": "center"}),
                step("recolor_swatches", "recolor", changes=[
                    {"name": "Old Ink", "color": {"space": "CMYK", "channels": [20, 25, 0, 0]}},
                    {"name": "Brand Spot", "mode": "global_spot",
                     "color": {"space": "SPOT", "name": "Brand Alternate", "alternate_cmyk": [10, 50, 0, 0]}},
                ]),
                step("relink_or_embed_image", "link", target=target("link"), mode="relink_and_embed",
                     path=str(Path(temp) / 'a"quote.png')),
                step("image_trace_expand", "trace", target=target("raster"), preset="Black and White Logo"),
                step("boolean_pathfinder", "unite", items=[target("p1"), target("p2")], mode="unite", keep_originals=True),
                step("manage_blend_or_envelope", "blend", items=[target("p1"), target("p2")], mode="blend_make"),
                step("manage_blend_or_envelope", "release", items=[{"$ref": "blend"}], mode="blend_release"),
            ]
            script = self.build(temp, operations)
            receipt, events = self.cscript(temp, script)
            self.assertTrue(receipt["ok"], receipt)
            self.assertTrue(receipt["reopened_ai"])
            self.assertEqual([row["step_id"] for row in receipt["steps"]], [row["step_id"] for row in operations])
            self.assertIn("width-profile:width", events)
            self.assertIn("outline", events)
            self.assertIn("embed", events)
            self.assertIn("preset:Black and White Logo", events)
            self.assertIn("command:Live Pathfinder Add", events)
            self.assertIn("command:Path Blend Release", events)
            self.assertTrue(any("R ofst 2.5" in event for event in events))
            self.assertEqual(events.count("close"), 2)

    @unittest.skipUnless(CSCRIPT, "Windows Script Host")
    def test_other_recipe_modes_and_noop_action_rejected_in_cscript(self):
        with tempfile.TemporaryDirectory() as temp:
            pair = [target("p1"), target("p2")]
            for mode in PATHFINDER_ACTIONS:
                with self.subTest(pathfinder=mode):
                    action = step("boolean_pathfinder", "boolean", mode=mode, items=pair)
                    native = self.build(temp, [action])
                    receipt, events = self.cscript(temp, native)
                    self.assertTrue(receipt["ok"], receipt)
                    self.assertIn("command:" + PATHFINDER_ACTIONS[mode], events)
            result, _ = self.cscript(temp, native, "rejectPathfinder = true;")
            self.assertFalse(result["ok"])
            self.assertTrue(result["rolled_back"])
            self.assertEqual(result["failed_step"], "boolean")
            for repeat in ({"mode": "radial", "copies": 4, "center_x": 0, "center_y": 0},
                           {"mode": "mirror", "axis": "vertical", "position": 60}):
                with self.subTest(repeat=repeat["mode"]):
                    native = self.build(temp, [step("create_repeat", "pattern", target=target("p1"), repeat=repeat)])
                    receipt, _ = self.cscript(temp, native)
                    self.assertTrue(receipt["ok"], receipt)
            for mode in ("blend_expand", "envelope_expand", "envelope_release"):
                making = "envelope_make_top_object" if mode.startswith("envelope") else "blend_make"
                with self.subTest(action=mode):
                    native = self.build(temp, [
                        step("manage_blend_or_envelope", "make", mode=making, items=pair),
                        step("manage_blend_or_envelope", "end", mode=mode, items=[{"$ref": "make"}]),
                    ])
                    receipt, events = self.cscript(temp, native)
                    self.assertTrue(receipt["ok"], receipt)
                    self.assertIn("command:" + BLEND_ENVELOPE_ACTIONS[mode], events)

    @unittest.skipUnless(CSCRIPT, "Windows Script Host")
    def test_batch_es3_reopens_bound_text_and_exports_pdf_in_same_transaction(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source, draft, editable, pdf = [root / path for path in ("source.ai", "draft.ai", "new.ai", "print.pdf")]
            source.write_bytes(b"fixture")
            config = prepare_batch({"operation_key": "cscript", "source_ai": str(source), "output_path": str(root / "new.zip"),
                                    "expected_revision": DiskToken.capture(source).sha256,
                                    "rows": [{"variant_id": "A", "headline": "Quote \"and\" newline\n"}],
                                    "bindings": [{"kind": "text", "column": "headline", "target": target("label")}]})
            compiled = compile_batch_variant(config, source=source, draft=draft, editable=editable, pdf=pdf,
                                             dataset_name=None, bindings=[
                                                 {"kind": "text", "target": target("label"), "value": "sku text"},
                                             ])
            receipt, events = self.cscript(temp, compiled)
            self.assertTrue(receipt["ok"], receipt)
            self.assertTrue(receipt["reopened_ai"])
            self.assertEqual(receipt["fonts"], ["ExampleFont"])
            self.assertLess(events.index("open:" + editable.as_posix()), events.index("save:" + pdf.as_posix()))
