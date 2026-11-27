import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from pypdf import PdfReader

from core.handoff import read_handoff, write_handoff
from phase1_fixtures import write_print_pdf
from verify.pdfx_checker import check_pdfx
from verify.pdfx_icc import embed_output_intent_icc, resolve_icc_profile
from verify.visual_lvs import compare_pdf_pages


class Phase1PdfTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def test_real_icc_bytes_and_pdf_structure_survive_publication(self):
        source = self.root / "illustrator-export.pdf"
        write_print_pdf(source, other_intent=True)
        source_bytes = source.read_bytes()
        original_content = self._content(source)
        self.assertFalse(check_pdfx(source)["passed"])
        for name, condition, identifier in (
            ("JapanColor2001Coated.icc", "Japan Color 2001 Coated", "JC200103"),
            ("CoatedFOGRA39.icc", "Coated FOGRA39", "FOGRA39"),
        ):
            with self.subTest(profile=name):
                icc = resolve_icc_profile(name)
                original_icc = icc.read_bytes()
                expected = hashlib.sha256(original_icc).hexdigest()
                output = self.root / (icc.stem + ".pdf")
                report = embed_output_intent_icc(source, output, icc, condition, identifier, require_bleed=True)
                independent = check_pdfx(output, require_bleed=True, use_pdfium=True)
                self.assertTrue(all(check["passed"] for check in independent["assertions"]), independent)
                self.assertEqual(report["icc_sha256"], expected)
                self.assertEqual(independent["output_intents"][0]["icc"]["sha256"], expected)
                self.assertEqual(independent["output_intents"][0]["condition_id"], identifier)
                with PdfReader(output) as reader:
                    intents = [intent.get_object() for intent in reader.root_object["/OutputIntents"]]
                    self.assertEqual({str(intent["/S"]) for intent in intents}, {"/GTS_PDFX", "/GTS_PDFA1"})
                    press = next(intent for intent in intents if intent["/S"] == "/GTS_PDFX")
                    stream = press["/DestOutputProfile"]
                    self.assertEqual(stream["/Filter"], "/FlateDecode")
                    self.assertEqual(stream["/N"], 4)
                    self.assertEqual(stream.get_data(), original_icc)
                self.assertEqual(self._content(output), original_content)
                self.assertEqual(compare_pdf_pages(source, output)["changed_pixels"], 0)
                self.assertEqual(source.read_bytes(), source_bytes)

    def test_invalid_icc_and_non_pdfx_do_not_publish(self):
        source, output, broken = (self.root / name for name in ("source.pdf", "output.pdf", "broken.icc"))
        write_print_pdf(source)
        good = resolve_icc_profile("JapanColor2001Coated.icc")
        data = bytearray(good.read_bytes())
        data[136:140] = (len(data) + 4).to_bytes(4, "big")
        broken.write_bytes(data)
        with self.assertRaisesRegex(ValueError, "ICC"):
            embed_output_intent_icc(source, output, broken, "Japan", "JC200103")
        self.assertFalse(output.exists())
        write_print_pdf(source, declares_pdfx=False)
        with self.assertRaisesRegex(ValueError, "GTS_PDFXVersion"):
            embed_output_intent_icc(source, output, good, "Japan", "JC200103")
        self.assertFalse(output.exists())
        self.assertEqual(list(self.root.glob(".illustrator-stage-*")), [])
        output.write_bytes(b"existing")
        with self.assertRaises(FileExistsError):
            embed_output_intent_icc(source, output, good, "Japan", "JC200103")
        self.assertEqual(output.read_bytes(), b"existing")

    def test_exact_pixel_region_and_high_dpi_crop(self):
        before, after = self.root / "before.pdf", self.root / "after.pdf"
        write_print_pdf(before, b"")
        write_print_pdf(after, b"0 1 1 0 k 42 70 8 10 re f\n")
        same = compare_pdf_pages(after, after)
        self.assertTrue(same["passed"])
        self.assertEqual((same["similarity"], same["changed_pixels"], same["changed_bbox_px"]), (1, 0, None))
        diff = compare_pdf_pages(before, after)
        self.assertEqual(diff["changed_bbox_page_px"], (42, 64, 50, 74))
        self.assertEqual(diff["changed_pixels"], 80)
        self.assertAlmostEqual(diff["changed_fraction"], 80 / (180 * 144))
        self.assertGreater(diff["similarity"], 0.99)
        crop = compare_pdf_pages(before, after, rect=(40, 60, 80, 110), dpi=144)
        self.assertEqual(crop["window_px"], (80, 120, 160, 220))
        self.assertEqual(crop["changed_bbox_px"], (4, 8, 20, 28))
        self.assertEqual(crop["changed_bbox_page_px"], (84, 128, 100, 148))
        self.assertEqual(crop["changed_pixels"], 320)
        self.assertEqual(compare_pdf_pages(before, after, tolerance=255)["changed_pixels"], 0)
        with self.assertRaises(ValueError):
            compare_pdf_pages(before, after, rect=(40, 60, 200, 110))

    def test_handoff_hash_and_rejection_of_untrusted_paths(self):
        output = self.root / "press.pdf"
        manifest = self.root / "package.json"
        write_print_pdf(output)
        record = write_handoff(manifest, self.root, {output.name: {"pypdf": "6.21.4", "pdfium": "test"}})
        self.assertEqual(read_handoff(manifest, self.root), record)
        self.assertEqual(record["schema"], "desktop-handoff-icd/v1")
        self.assertEqual(record["artifacts"][0]["sha256"], hashlib.sha256(output.read_bytes()).hexdigest())
        output.write_bytes(output.read_bytes() + b"\nchanged")
        with self.assertRaisesRegex(ValueError, "fingerprint"):
            read_handoff(manifest, self.root)
        for path in ("../press.pdf", "staged/../press.pdf", "/press.pdf", "C:/press.pdf",
                     r"..\press.pdf", "press.pdf:hidden", "NUL.pdf"):
            with self.subTest(path=path):
                record["artifacts"][0]["path"] = path
                manifest.write_text(json.dumps(record), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "portable relative"):
                    read_handoff(manifest, self.root)
        manifest.write_text('{"schema":"desktop-handoff-icd/v1","schema":"attacker"}', encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            read_handoff(manifest, self.root)

    @staticmethod
    def _content(path):
        with PdfReader(path) as reader:
            return reader.pages[0].get_contents().get_data()
