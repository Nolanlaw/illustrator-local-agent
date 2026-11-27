"""Fixed work orders and independent readback criteria for IllustratorProBench."""

from __future__ import annotations

import hashlib
import json
import math
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable
from xml.etree import ElementTree

from lxml import etree
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import ValidationError
from pypdf import PdfReader
from pypdf.generic import BooleanObject, NameObject

from backends.recipes import live_effect_xml
from backends.reimport_cleaner import SVG, audit_pdf_reimport, clean_svg
from benchmarks.fixtures import (
    ICC_NAME, PRINT_CONTENT, SVG_CLIPS, packaging_scene, pdf_dict, rectangle, spot_space,
    vector_plan, write_appearance_fixture, write_print_pdf,
)
from core.coords import Affine, ArtboardCoordinates
from core.handoff import read_handoff, write_handoff
from illustrator_appearance import inspect_appearance, patch_appearance
from illustrator_mcp import AppearanceEdit
from ir.compiler import compile_plan
from ir.validator import validate_plan
from verify.pdfx_checker import check_pdfx
from verify.pdfx_icc import embed_output_intent_icc, resolve_icc_profile
from verify.prepress_drc import check_pdf, check_scene
from verify.visual_lvs import compare_pdf_pages


@dataclass(frozen=True)
class Case:
    id: str
    domain: str
    task: str
    mode: str
    boundary: str
    run: Callable[[Path], dict]


def require(condition, detail):
    if not condition:
        raise AssertionError(detail)


def report_errors(report):
    return {item["check_id"]: item for item in report["checks"] if not item["passed"] and item["severity"] == "error"}


def compiled(root, raw_plan):
    validation = validate_plan(raw_plan)
    require(validation.passed, validation.report())
    script = compile_plan(validation, source_path=root / "source.ai", draft_path=root / "draft.ai",
                          output_path=root / "staged.ai")
    invocation = script.splitlines()[-1]
    require(invocation.startswith("})(") and invocation.endswith(")"), "Expected a complete ES3 invocation")
    return script.encode("utf-8"), json.loads(invocation[3:-1])


def protect_tooling(_root):
    scene = packaging_scene()
    for selector in ({"item_uuid": "box-cut-uuid"}, {"agent_id": "tooling"}):
        request = vector_plan([{"step_id": "shift-cut", "op": "transform_item", "target": selector,
                                "matrix": [1, 0, 0, 1, 2, 0]}])
        blocked = validate_plan(request, scene=scene)
        require(not blocked.passed and {item["check_id"] for item in blocked.issues} == {"dieline_lock"},
                blocked.report())
        approved = validate_plan(request, scene=scene, authorized_steps=["shift-cut"])
        require(approved.passed, approved.report())
    return {"protected_targets_tested": 2, "authorization": "shift-cut"}


def cut_plate(root):
    lock = {"step_id": "cut-plate", "op": "set_dieline_lock", "target": {"$ref": "panel"},
            "locked": True, "recipe": {"spot_name": "CutContour", "alternate_cmyk": [0, 100, 0, 0]}}
    _, config = compiled(root, vector_plan([rectangle(), lock]))
    style = config["steps"][1]["dieline_style"]
    expected = {"fill": None, "fill_overprint": False, "stroke_overprint": True, "stroke_width_pt": 0.25,
                "stroke": {"space": "SPOT", "name": "CutContour", "alternate_cmyk": [0, 100, 0, 0],
                           "tint_percent": 100}}
    require(style == expected, style)
    incompatible = validate_plan(vector_plan([rectangle(), lock | {"recipe": {"spot_name": "White Ink"}}]))
    require({item["check_id"] for item in incompatible.issues} == {"dieline_recipe"}, incompatible.report())
    return {"compiled_cut_style": style, "rejected_plate_alias": "White Ink"}


def white_underbase(_root):
    scene = packaging_scene()
    clean = check_scene(scene)
    require(clean["passed"] and clean["separations"] == ["CutContour", "White Ink"], clean)
    scene["items"][3]["fill"] = {"space": "CMYK", "channels": [0, 0, 0, 0]}
    mutated = check_scene(scene)
    errors = report_errors(mutated)
    require(not mutated["passed"] and set(errors) == {"white_overprint"}, mutated)
    return {"accepted_separations": clean["separations"], "rejected_process_white": errors["white_overprint"]["evidence"]}


def independent_overprint_flags(root):
    def resources(explicit_fill):
        def make(_writer):
            gs = pdf_dict(OP=BooleanObject(True))
            if explicit_fill:
                gs[NameObject("/op")] = BooleanObject(False)
            return pdf_dict(ColorSpace=pdf_dict(Cut=spot_space("CutContour", (0, 1, 0, 0))),
                            ExtGState=pdf_dict(Proof=gs))
        return make

    paint = b"q /Proof gs .25 w /Cut CS 1 SCN 24 24 m 70 24 l S 0 0 0 0 k 25 30 20 30 re f Q"
    good, inherited = root / "role-override.pdf", root / "inherited.pdf"
    write_print_pdf(good, paint, resources=resources(True))
    write_print_pdf(inherited, paint, resources=resources(False))
    accepted, rejected = check_pdf(good), check_pdf(inherited)
    require(accepted["passed"] and accepted["separations"] == ["CutContour"], accepted)
    errors = report_errors(rejected)
    require(not rejected["passed"] and set(errors) == {"white_overprint"}, rejected)
    require(errors["white_overprint"]["evidence"]["findings"][0]["role"] == "fill", errors)
    return {"accepted_stroke_plate": "CutContour", "rejected_fill_without_override": True}


def correct_press_limits(_root):
    scene = packaging_scene()
    scene["items"][2]["fill"]["channels"] = [90, 90, 80, 80]
    scene["items"][4]["image"]["width_px"] = 1499
    start = time.perf_counter()
    bad = check_scene(scene)
    initial_ms = (time.perf_counter() - start) * 1000
    errors = report_errors(bad)
    require(not bad["passed"] and set(errors) == {"tac", "effective_dpi"}, bad)
    observed = errors["effective_dpi"]["evidence"]["findings"][0]["dpi"]
    require(math.isclose(observed[0], 299.8) and observed[1] == 300, observed)
    start = time.perf_counter()
    scene["items"][2]["fill"]["channels"] = [75, 75, 75, 75]
    scene["items"][4]["image"]["width_px"] = 1500
    fixed = check_scene(scene)
    recovery_ms = (time.perf_counter() - start) * 1000
    require(fixed["passed"] and not report_errors(fixed), fixed)
    return {"initial_dpi": observed, "initial_tac_percent": errors["tac"]["evidence"]["findings"][0]["tac_percent"],
            "recovery": {"from": sorted(errors), "action": "Correct to 300% TAC and 300 dpi",
                         "initial_ms": initial_ms, "elapsed_ms": recovery_ms}}


def isolated_paint_edit(root):
    source, candidate = root / "label.ai", root / "revised.ai"
    write_appearance_fixture(source)
    original = source.read_bytes()
    before = inspect_appearance(source, "Target")
    edit = AppearanceEdit(layer_index=2, width_pt=1.875, cmyk=(0.1, 0.4, 0.5, 0), visible=False)
    patch_appearance(source, candidate, "Target", "Private Label", [edit], before["revision"])
    readback = inspect_appearance(candidate, "Target")
    first, second, radius, opaque = readback["layers"]
    require(second["width_pt"] == 1.875 and second["visible"] is False and second["cmyk"] == [0.1, 0.4, 0.5, 0],
            second)
    require([first, radius, opaque] == [before["layers"][index] for index in (0, 2, 3)], readback)
    require(inspect_appearance(candidate, "Sibling") == before and source.read_bytes() == original,
            "Source bytes or sibling style changed")
    with PdfReader(candidate) as reader:
        private = reader.pages[0]["/PieceInfo"]["/Illustrator"]["/Private"]
        native = private["/AIPrivateData1"].get_data()
        require(native.count(b"42 /Integer (opaqueFixtureData)") == 2, "Opaque vendor record lost")
        require(reader.pages[0].get_contents().get_data() == PRINT_CONTENT, "PDF preview stream changed")
    return {"edited_layer": 2, "saved_width_pt": second["width_pt"], "sibling_untouched": True}


def refresh_appearance_revision(root):
    source, candidate = root / "source.ai", root / "radius.ai"
    write_appearance_fixture(source)
    requested = [AppearanceEdit(layer_index=3, radius_pt=9.25)]
    start = time.perf_counter()
    try:
        patch_appearance(source, candidate, "Target", "Rounded Label", requested, "e" * 64)
    except ToolError as error:
        require("inspect it again" in str(error) and not candidate.exists(), str(error))
    else:
        raise AssertionError("A stale appearance revision authorized a write")
    initial_ms = (time.perf_counter() - start) * 1000
    start = time.perf_counter()
    fresh = inspect_appearance(source, "Target")
    patch_appearance(source, candidate, "Target", "Rounded Label", requested, fresh["revision"])
    layers = inspect_appearance(candidate, "Target")["layers"]
    require(layers[2]["radius_pt"] == 9.25 and layers[3]["editable"] == [], layers)
    return {"radius_pt": layers[2]["radius_pt"], "unsupported_effect": layers[3]["name"],
            "recovery": {"from": "stale appearance revision", "action": "Inspect fresh revision and reapply",
                         "initial_ms": initial_ms, "elapsed_ms": (time.perf_counter() - start) * 1000}}


def verify_effect(recipe, plugin_name, fields, factor=1):
    element = ElementTree.fromstring(live_effect_xml(recipe, points_to_host=factor))
    words = element.find("Dict").attrib["data"].split()
    actual = {key: (kind, value) for kind, key, value in zip(words[::3], words[1::3], words[2::3])}
    require(element.tag == "LiveEffect" and element.attrib["name"] == plugin_name and len(actual) * 3 == len(words),
            "Invalid native effect dictionary")
    require(all(actual.get(key) == value for key, value in fields.items()), actual)
    return {"plugin": plugin_name, "fields": {key: actual[key] for key in fields}, "point_factor": factor}


def finishing_effects(_root):
    radius = verify_effect({"name": "Adobe Round Corners", "radius_pt": 12.5}, "Adobe Round Corners",
                           {"radius": ("R", "1.25")}, 0.1)
    offset = verify_effect({"name": "Adobe Offset Path", "offset_pt": -2.5, "join": "round"}, "Adobe Offset Path",
                           {"ofst": ("R", "-0.25"), "jntp": ("I", "1"), "mlim": ("R", "4")}, 0.1)
    return {"effects": [radius, offset]}


def soft_effects(_root):
    checks = [
        verify_effect({"name": "Adobe Drop Shadow", "opacity_percent": 40, "y_pt": -3, "mode": "normal"},
                      "Adobe Drop Shadow", {"blnd": ("I", "0"), "vert": ("R", "-3"), "opac": ("R", "0.4")}),
        verify_effect({"name": "Adobe Gaussian Blur", "radius_pt": 18}, "Adobe PSL Gaussian Blur",
                      {"blur": ("R", "18")}),
        verify_effect({"name": "Adobe Feather", "radius_pt": 2.5}, "Adobe Fuzzy Mask", {"Radius": ("R", "2.5")}),
    ]
    try:
        live_effect_xml({"name": "Adobe Gaussian Blur", "radius_pt": 251})
    except ValidationError as error:
        require(error.errors()[0]["loc"][-1] == "radius_pt", str(error))
    else:
        raise AssertionError("Out-of-range radius was accepted")
    return {"effects": checks, "rejected_radius_pt": 251}


def geometric_effects(_root):
    checks = [
        verify_effect({"name": "Adobe Transform", "x_pt": 20, "y_pt": 15, "rotate_deg": 90, "copies": 4},
                      "Adobe Transform", {"moveH_Pts": ("R", "2"), "moveV_Pts": ("R", "-1.5"),
                                          "rotate_Degrees": ("R", "-90"), "numCopies": ("I", "4")}, 0.1),
        verify_effect({"name": "Adobe Roughen", "size": 6, "size_mode": "relative_percent", "smooth": True},
                      "Adobe Roughen", {"asiz": ("R", "0"), "size": ("R", "6"), "roundness": ("R", "1")}, 0.1),
        verify_effect({"name": "Adobe Zig Zag", "size": 8, "ridges": 5}, "Adobe Zigzag",
                      {"amount": ("R", "0.8"), "relAmount": ("R", "0"), "ridges": ("R", "5")}, 0.1),
    ]
    return {"effects": checks}


def multi_artboard(_root):
    boards = [(0, 100, 200, -100), (400, 240, 600, 40)]
    expected = [(106, 18), (506, 158)]
    actual = [ArtboardCoordinates(board, document_origin=(30, -40), ruler_origin=(4, 6), unit="mm")
              .to_native((25.4, 12.7)) for board in boards]
    error = max(math.dist(got, target) for got, target in zip(actual, expected))
    require(error < 1e-6, actual)
    return {"per_artboard_native_anchor_pt": actual, "max_error_pt": error}


def rotated_envelope(_root):
    frame = ArtboardCoordinates((100, 140, 300, -40), affine=Affine.rotation(90, center=(30, 20)))
    actual = frame.bounds_to_native((14, 8, 44, 18))
    error = math.dist(actual, (132, 136, 142, 106))
    require(error < 1e-6, actual)
    return {"native_envelope_pt": actual, "error_pt": error}


def large_canvas(_root):
    frame = ArtboardCoordinates((120, -50, 1920, -950), document_origin=(10, 200), unit="mm", scale_factor=10)
    native = frame.to_native((254, 127))
    round_trip = frame.to_user((202, 114))
    error = max(math.dist(native, (202, 114)) * 10, math.dist(round_trip, (254, 127)) * 72 / 25.4)
    require(error < 1e-6, (native, round_trip))
    return {"physical_scale": 10, "native_pt": native, "error_full_size_pt": error}


def boolean_intersection(root):
    parents = [{"$ref": "panel"}, {"$ref": "window"}]
    cut = {"step_id": "ink-window", "op": "boolean_pathfinder", "mode": "intersect",
           "keep_originals": True, "items": parents}
    steps = [rectangle(), rectangle("window", x=10, y=6, width=8, height=6), cut]
    _, config = compiled(root, vector_plan(steps))
    lowered = config["steps"][-1]
    require(lowered["items"] == parents and lowered["keep_originals"] and lowered["action"] == "Live Pathfinder Intersect",
            lowered)
    rejected = validate_plan(vector_plan(steps[:-1] + [cut | {"mode": "arbitrary menu command"}]))
    require(not rejected.passed and rejected.issues[0]["check_id"] == "schema", rejected.report())
    return {"action": lowered["action"], "operands": lowered["items"], "keep_originals": True}


def repeat_variants(root):
    shapes = [{"mode": "grid", "rows": 3, "columns": 4, "step_x": 25, "step_y": 13},
              {"mode": "radial", "copies": 9, "center_x": 42, "center_y": 50, "sweep_degrees": 180},
              {"mode": "mirror", "axis": "vertical", "position": 65}]
    plan = vector_plan([rectangle()] + [
        {"step_id": layout["mode"], "op": "create_repeat", "target": {"$ref": "panel"}, "repeat": layout}
        for layout in shapes
    ])
    first, config = compiled(root, plan)
    second, _ = compiled(root, plan)
    require(first == second, "Repeated IR compile changed bytes")
    repeat = [step["repeat"] for step in config["steps"][1:]]
    require(all(layout.items() <= parsed.items() for layout, parsed in zip(shapes, repeat)), repeat)
    require(len(set(config["agent_ids"].values())) == 4, config["agent_ids"])
    invalid = plan["ops"][1] | {"repeat": shapes[0] | {"rows": 17, "columns": 16}}
    rejected = validate_plan(vector_plan([rectangle(), invalid]))
    require(not rejected.passed and "256 cells" in rejected.issues[0]["message"], rejected.report())
    return {"repeat_modes": [spec["mode"] for spec in repeat], "script_sha256": hashlib.sha256(first).hexdigest()}


def embed_icc(root):
    source, output = root / "declared.pdf", root / "press.pdf"
    write_print_pdf(source, pdfx=True)
    original = source.read_bytes()
    profile = resolve_icc_profile(ICC_NAME)
    raw_icc = profile.read_bytes()
    embed_output_intent_icc(source, output, profile, "Japan Color 2001 Coated", "JC200103")
    receipt = check_pdfx(output, use_pdfium=True)
    require(receipt["passed"], receipt)
    with PdfReader(output, strict=True) as reader:
        intent = reader.root_object["/OutputIntents"][0].get_object()
        stream = intent["/DestOutputProfile"]
        require(stream["/N"] == 4 and stream.get_data() == raw_icc and intent["/OutputConditionIdentifier"] == "JC200103",
                "Published PDF did not round-trip the CMYK profile and condition")
        require(reader.pages[0].get_contents().get_data() == PRINT_CONTENT, "Embedding altered page content")
    require(source.read_bytes() == original, "Source PDF changed")
    return {"source_icc": ICC_NAME, "embedded_icc_bytes": len(raw_icc), "sha256": hashlib.sha256(raw_icc).hexdigest()}


def locate_proof_delta(root):
    reference, candidate = root / "reference.pdf", root / "supplier.pdf"
    write_print_pdf(reference)
    write_print_pdf(candidate, PRINT_CONTENT + b"0 1 1 0 k 90 30 12 5 re f\n")
    report = compare_pdf_pages(reference, candidate, rect=(80, 100, 110, 120), dpi=144)
    require(report["comparable"] and not report["passed"] and report["changed_pixels"] == 240, report)
    require(report["changed_bbox_page_px"] == (180, 218, 204, 228), report)
    blank_region = compare_pdf_pages(reference, candidate, rect=(0, 0, 30, 25), dpi=144)
    require(blank_region["passed"] and blank_region["changed_pixels"] == 0, blank_region)
    return {"changed_pixels": report["changed_pixels"], "page_bbox_px": report["changed_bbox_page_px"], "dpi": 144}


def supplier_text_and_plates(root):
    source, candidate = root / "editable-text.pdf", root / "supplier-outlined.pdf"

    def resources(_writer):
        return pdf_dict(Font=pdf_dict(F1=pdf_dict(Type=NameObject("/Font"), Subtype=NameObject("/Type1"),
                                                 BaseFont=NameObject("/Helvetica"))),
                        ColorSpace=pdf_dict(B=spot_space("BrandRed", (0, 1, 1, 0))))

    write_print_pdf(source, b"/B cs .8 scn BT /F1 10 Tf 30 50 Td (LOT24) Tj ET\n", resources=resources)
    write_print_pdf(candidate, b"0 .8 .8 0 k 30 50 m 40 50 l 40 60 l h f\n")
    report = audit_pdf_reimport(source, candidate)
    text = report["text_retention"]
    require(text["reference_characters"] == 5 and text["retained_characters"] == 0 and text["fraction"] == 0, text)
    require(report["changes"]["observed_separations"]["removed"] == ["BrandRed"], report["changes"])
    return {"lost_spot": "BrandRed", "reference_chars": 5, "retained_chars": 0}


def supplier_manifest(root):
    source, manifest = root / "wrapper.pdf", root / "manifest.json"
    write_print_pdf(source)
    initial = source.read_bytes()
    previous = write_handoff(manifest, root, {source.name: {"proof": "fixed-fixture"}})
    entries = read_handoff(manifest, root)["artifacts"]
    require(entries == previous["artifacts"] and len(entries) == 1, entries)
    require((entries[0]["size"], entries[0]["sha256"]) == (len(initial), hashlib.sha256(initial).hexdigest()), entries)
    write_print_pdf(source, title="Carton spoof")
    require(len(source.read_bytes()) == len(initial) and source.read_bytes() != initial, "Fixture must retain file length")
    try:
        read_handoff(manifest, root)
    except ValueError as error:
        require("fingerprint mismatch" in str(error), str(error))
    else:
        raise AssertionError("Changed PDF still passed its prior manifest")
    return {"matched_before_change": True, "same_length_substitution_rejected": True}


def supplier_svg(root):
    source, first, second = (root / f"{name}.svg" for name in ("supplier", "clean", "reclean"))
    raw = SVG_CLIPS.replace("<svg ", '<svg width="1in" height="96px" ').replace(
        "</svg>", '<text id="lot" x="2.54cm" fill="#001122">外箱 LOT24</text></svg>')
    source.write_text(raw, encoding="utf-8")
    report = clean_svg(source, first)
    clean_svg(first, second)
    cleaned = etree.parse(first).getroot()
    require((cleaned.get("width"), cleaned.get("height")) == ("72pt", "72pt"), "Canvas dimensions changed")
    text = cleaned.find(SVG + "text")
    require((text.get("id"), text.get("x"), text.text) == ("lot", "72pt", "外箱 LOT24"), "Live text changed")
    require(first.read_bytes() == second.read_bytes() and first.read_bytes().count(b"url(#C)") == 1,
            "The first pass did not reach a single-clip fixed point")
    require(report["swatches"] == {"#001122": 1} and source.read_text(encoding="utf-8") == raw, report)
    return {"editable_text_nodes": 1, "redundant_clips_removed": report["flattened_duplicate_clips"]}


DESIGN_AND_DELIVERY = (
    Case("P01", "tooling", "Protect a cut line through its UUID and containing group", "offline",
         "Scene-inventory and authorization checks", protect_tooling),
    Case("P02", "tooling", "Compile a dedicated overprinting CutContour stroke", "offline",
         "IR and work-order recipe readback", cut_plate),
    Case("P03", "ink", "Keep spot white underbase separate from process white", "offline",
         "Offline preflight of fixed plate observations", white_underbase),
    Case("P04", "ink", "Respect independent PDF fill and stroke overprint flags", "offline",
         "Actual PDF content scan, preflight policy only", independent_overprint_flags),
    Case("P05", "ink", "Correct out-of-limit TAC and rotated image placement", "offline",
         "Fixed scene measurements, corrected work-order input", correct_press_limits),
    Case("P06", "appearance", "Edit the second stroke while retaining a shared sibling style", "simulated",
         "Invented AI private records with byte and style readback", isolated_paint_edit),
    Case("P07", "appearance", "Refresh a stale style revision before changing a live radius", "simulated",
         "Invented AI private records with guarded write and correction", refresh_appearance_revision),
    Case("P08", "effects", "Serialize Round Corners and inset Offset Path at 10x", "offline",
         "Typed dictionaries before native application", finishing_effects),
    Case("P09", "effects", "Validate Shadow, Gaussian Blur and Feather inputs", "offline",
         "Typed dictionaries and radius range", soft_effects),
    Case("P10", "effects", "Serialize Transform, Roughen and Zig Zag at 10x", "offline",
         "Typed dictionaries including axes and unit modes", geometric_effects),
    Case("P11", "coordinates", "Position the same lockup on two offset artboards", "offline",
         "Numeric coordinate oracle", multi_artboard),
    Case("P12", "coordinates", "Compute the envelope of a 90-degree rotation about a chosen pivot", "offline",
         "Analytic rectangle oracle", rotated_envelope),
    Case("P13", "coordinates", "Round-trip final-size coordinates through a Large Canvas frame", "offline",
         "Known 10x scale in the coordinate model", large_canvas),
    Case("P14", "vector_ir", "Intersect two dieline-window operands while retaining both inputs", "offline",
         "Allowlisted Pathfinder command and ordered compiled payload", boolean_intersection),
    Case("P15", "vector_ir", "Compile grid, radial and mirror repeats with density bounds", "offline",
         "Typed IR, unique IDs and deterministic compiler output", repeat_variants),
    Case("P16", "pdfx_lvs", "Embed and reread a real CMYK ICC in a PDF/X-4 candidate", "offline",
         "Installed ICC, pypdf and PDFium structural readback", embed_icc),
    Case("P17", "pdfx_lvs", "Localize a supplier proof delta in a 144 dpi crop", "offline",
         "Actual PDFium pixels and known coordinates", locate_proof_delta),
    Case("P18", "supplier", "Identify a returned PDF's text and spot-plate loss", "offline",
         "PDF text and content signals", supplier_text_and_plates),
    Case("P19", "supplier", "Validate a supplier handoff against a same-length substitution", "offline",
         "Filesystem and SHA-256 readback", supplier_manifest),
    Case("P20", "supplier", "Normalize SVG clips and retain editable multilingual text", "offline",
         "Published SVG and byte-for-byte second pass", supplier_svg),
)
