import itertools
import math
import tempfile
import unittest
from pathlib import Path

from lxml import etree

from backends.reimport_cleaner import clean_svg
from benchmarks.fixtures import SVG_CLIPS, rectangle, vector_plan
from benchmarks.verifier_challenges import challenge_metrics, run_challenges
from core.coords import Affine, ArtboardCoordinates
from ir.compiler import compile_plan
from ir.validator import validate_plan


class MetamorphicTests(unittest.TestCase):
    def test_forward_and_inverse_scale_rotation_round_trip_in_points(self):
        units = {"pt": 1, "mm": 72 / 25.4, "in": 72, "px": 0.75}
        points = ((0, 0), (2.5, -19.1), (-82.3, 900.7), (3511.001, -6047.85))
        for unit, angle, scale in itertools.product(units, (-173.5, 0, 43.25, 90), (1, 10)):
            with self.subTest(unit=unit, angle=angle, scale=scale):
                frame = ArtboardCoordinates((300, 144, 500, -144), document_origin=(-120, 800),
                                             ruler_origin=(7, 13), affine=Affine.rotation(angle), scale_factor=scale,
                                             unit=unit)
                factor = units[unit]
                radians = math.radians(angle)
                for original in points:
                    x, y = (value * factor for value in original)
                    rotated_x = x * math.cos(radians) - y * math.sin(radians)
                    rotated_y = x * math.sin(radians) + y * math.cos(radians)
                    oracle = (187 + rotated_x / scale, 931 - rotated_y / scale)
                    native = frame.to_native(original)
                    self.assertLess(math.dist(native, oracle) * scale, 1e-6)
                    self.assertLess(math.dist(frame.to_user(native), original) * factor, 1e-6)
                    self.assertLess(math.dist(frame.to_native(frame.to_user(oracle)), oracle) * scale, 1e-6)

    def test_svg_promoted_duplicate_clip_reaches_fixpoint(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for unit in ("pt", "mm"):
                with self.subTest(unit=unit):
                    source, once, twice = (root / f"{name}-{unit}.svg" for name in ("source", "once", "twice"))
                    source.write_text(SVG_CLIPS, encoding="utf-8")
                    first = clean_svg(source, once, unit=unit)
                    second = clean_svg(once, twice, unit=unit)
                    self.assertEqual((first["flattened_groups"], first["flattened_duplicate_clips"]), (1, 1))
                    self.assertEqual((second["flattened_groups"], second["flattened_duplicate_clips"]), (0, 0))
                    self.assertEqual(once.read_bytes(), twice.read_bytes())
                    root_element = etree.parse(once).getroot()
                    self.assertEqual(len(root_element.xpath("//*[@clip-path='url(#C)']")), 1)
                    self.assertEqual(root_element.xpath("//*[@d]/@d"), ["M0 0L2 2"])

    def test_svg_fixpoint_preserves_css_and_object_bounding_box(self):
        stylesheet = SVG_CLIPS.replace("<defs>", "<style>g > g { opacity: .5 }</style><defs>")
        bounding_box = SVG_CLIPS.replace('clipPath id="C"', 'clipPath id="C" clipPathUnits="objectBoundingBox"')
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name, content, groups, css in (
                ("stylesheet", stylesheet, 0, True),
                ("object-bounds", bounding_box, 1, False),
            ):
                with self.subTest(name=name):
                    original, once, twice = (root / f"{name}-{stage}.svg" for stage in ("source", "once", "twice"))
                    original.write_text(content, encoding="utf-8")
                    report = clean_svg(original, once)
                    clean_svg(once, twice)
                    self.assertEqual(once.read_bytes(), twice.read_bytes())
                    self.assertEqual(once.read_bytes().count(b"url(#C)"), 2)
                    self.assertEqual(report["flattened_groups"], groups)
                    self.assertTrue(report["stylesheet_preserved"] is css)
                    self.assertEqual(report["flattened_duplicate_clips"], 0)

    def test_compiler_determinism_for_same_plan_and_paths(self):
        raw = vector_plan([
            rectangle(),
            {"step_id": "ink", "op": "set_style", "target": {"$ref": "panel"},
             "style": {"fill": {"space": "CMYK", "channels": [50, 40, 10, 0]}}},
            {"step_id": "tiles", "op": "create_repeat", "target": {"$ref": "panel"},
             "repeat": {"mode": "grid", "rows": 2, "columns": 3, "step_x": 28, "step_y": 12}},
        ])
        # Object member ordering is semantically immaterial. The order of ops is not.
        def reverse_members(data):
            if isinstance(data, dict):
                return {key: reverse_members(value) for key, value in reversed(data.items())}
            if isinstance(data, list):
                return [reverse_members(value) for value in data]
            return data

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            paths = {"source_path": root / "source.ai", "draft_path": root / "draft.ai",
                     "output_path": root / "stage.ai"}
            left, right = validate_plan(raw), validate_plan(reverse_members(raw))
            self.assertTrue(left.passed, left.report())
            self.assertTrue(right.passed, right.report())
            self.assertEqual(left.plan_sha256, right.plan_sha256)
            first = compile_plan(left, **paths).encode("utf-8")
            second = compile_plan(right, **paths).encode("utf-8")
            self.assertEqual(first, second)
            self.assertIn(b'"step_id":"tiles"', first)
            self.assertNotIn(b"__VECTOR_OP_PLAN_CONFIG__", first)


class VerifierChaosTests(unittest.TestCase):
    def test_fault_blindness_and_clean_controls(self):
        with tempfile.TemporaryDirectory() as directory:
            trials = run_challenges(Path(directory))
        for result in trials:
            with self.subTest(verifier=result["verifier"], specimen=result["id"]):
                self.assertTrue(result["passed"], result)
        metrics = challenge_metrics(trials)
        self.assertGreaterEqual(metrics["faults"], 12)
        self.assertEqual(metrics["faults_detected"], metrics["faults"])
        self.assertEqual(metrics["false_positives"], 0)
        self.assertEqual({trial["verifier"] for trial in trials if trial["expected_accept"]},
                         {"prepress_drc", "pdfx_checker", "visual_lvs", "handoff"})


if __name__ == "__main__":
    unittest.main()
