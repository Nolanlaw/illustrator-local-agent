import json
import tempfile
import unittest
from pathlib import Path

from pypdf.generic import BooleanObject, NameObject, NumberObject

from phase1_fixtures import dictionary, good_scene, stream, write_print_pdf
from profiles.loader import load_profile
from verify.prepress_drc import check_pdf, check_scene


def failures(report):
    return {check["check_id"]: check for check in report["checks"] if not check["passed"]}


class WorkOrderTests(unittest.TestCase):
    def test_clean_scene_has_no_findings_and_lists_spot_plates(self):
        scene = good_scene()
        report = check_scene(json.dumps(scene))
        self.assertTrue(report["passed"], report)
        self.assertEqual(failures(report), {})
        self.assertEqual(report["separations"], ["CutContour", "White Ink"])
        self.assertEqual(load_profile("journal_figure_v1").min_font_pt, 5)

    def test_inject_each_of_eight_faults(self):
        changes = [{"step_id": "move-cut", "operation": "transform_item", "target": {"agent_id": "die"}}]
        traps = {
            "bleed": lambda scene: scene["artboards"][0].update(bleed_mm=[3.1, 3.1, 2, 3.1]),
            "stroke_width": lambda scene: scene["items"][2].update(stroke_width_pt=0.1),
            "tac": lambda scene: scene["items"][2]["fill"].update(channels=[90, 90, 80, 80]),
            "white_overprint": lambda scene: scene["items"][2].update(
                fill={"space": "CMYK", "channels": [0, 0, 0, 0]}, fill_overprint=True),
            "effective_dpi": lambda scene: scene["items"][3]["image"].update(width_px=1400),
            "dieline_lock": lambda scene: None,
            "overset_text": lambda scene: scene["items"][4].update(overset=True),
            "color_space": lambda scene: scene["items"][2].update(fill={"space": "RGB", "channels": [70, 20, 30]}),
        }
        for check_id, inject in traps.items():
            with self.subTest(check=check_id):
                scene = good_scene()
                inject(scene)
                report = check_scene(scene, proposed_changes=changes if check_id == "dieline_lock" else None)
                self.assertFalse(report["passed"], report)
                self.assertEqual(set(failures(report)), {check_id})
                check = failures(report)[check_id]
                self.assertEqual(check["severity"], "error")
                self.assertTrue(check["recovery_action"])
                self.assertTrue(check["evidence"]["findings"])
                if check_id == "effective_dpi":
                    self.assertEqual(check["evidence"]["findings"][0]["dpi"], (140, 300))
                if check_id == "tac":
                    self.assertEqual(check["evidence"]["findings"][0]["tac_percent"], 340)
        self.assertTrue(check_scene(good_scene(), proposed_changes=changes, authorized_steps=["move-cut"])["passed"])

    def test_scene_link_fonts_and_heuristic_layer_clues(self):
        scene = good_scene()
        scene["items"][3]["image"]["link_available"] = False
        scene["items"][4]["fonts"][0].update(resolved="OtherFont", embedded=False)
        scene["items"][2]["layer"] = "Die preview"
        found = failures(check_scene(scene))
        self.assertEqual(set(found), {"missing_link", "missing_or_fallback_font", "font_embedding", "dieline_layer_hint"})
        self.assertEqual(found["dieline_layer_hint"]["severity"], "warning")
        change = [{"step_id": "scale", "operation": "transform_item", "target": {"agent_id": "group-1"}}]
        self.assertIn("dieline_lock", failures(check_scene(scene, proposed_changes=change)))

    def test_pdf_observes_paint_width_tac_white_bleed_and_image_ctm(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "print.pdf"

            def resources(writer):
                image = stream(writer, b"\0" * (140 * 140), Type=NameObject("/XObject"), Subtype=NameObject("/Image"),
                               Width=NumberObject(140), Height=NumberObject(140), BitsPerComponent=NumberObject(8),
                               ColorSpace=NameObject("/DeviceGray"))
                return dictionary(ExtGState=dictionary(OPOn=dictionary(op=BooleanObject(True))),
                                  XObject=dictionary(Im0=image))

            write_print_pdf(path, b"""0.1 w 0 0 0 1 K 9 20 m 20 20 l S
.90 .90 .80 .80 k 20 20 10 10 re f
q /OPOn gs 0 0 0 0 k 40 20 10 10 re f Q
0.1 0.2 0.3 rg 60 20 10 10 re f
q 0 72 -72 0 100 20 cm /Im0 Do Q
""", bleed=False, resources=resources)
            report = check_pdf(path)
            self.assertFalse(report["passed"], report)
            errors = {key for key, value in failures(report).items() if value["severity"] == "error"}
            self.assertEqual(errors, {"bleed", "stroke_width", "tac", "white_overprint", "color_space",
                                      "effective_dpi"})
            self.assertEqual(failures(report)["effective_dpi"]["evidence"]["findings"][0]["dpi"], (140, 140))
            write_print_pdf(path)
            report = check_pdf(path)
            self.assertTrue(report["passed"], report)
            self.assertEqual(set(failures(report)), {"source_observations"})
