import hashlib
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from PIL import ImageCms
from pypdf import PdfWriter
from pypdf.generic import ArrayObject, DecodedStreamObject, DictionaryObject, NameObject, NumberObject, RectangleObject, TextStringObject

from core.coords import POINTS_PER_UNIT, Affine, ArtboardCoordinates
from core.identity import UUIDStatus, capture_identity, resolve_identity
from core.session import DiskToken, HostToken, RevisionConflictError, create_staging_file, verify_expected_revision
from core.wal import CancelState, IdempotencyConflictError, InvalidTransitionError, JobLedger, JobState
from verify.pdfx_checker import check_pdfx


ROOT = Path(__file__).resolve().parents[1]


class TemporaryFiles(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)


class WALTests(TemporaryFiles):
    key = "client", "operation"

    def setUp(self):
        super().setUp()
        self.path = self.root / "jobs.sqlite"
        self.ledger = JobLedger(self.path)
        self.final = self.root / "output.ai"

    def accept(self, key=None):
        return self.ledger.accept(*(key or self.key), {"destination": "output.ai", "params": {"a": 1, "b": 2}})

    def stage(self):
        job = self.accept()
        self.assertEqual(job.state, JobState.ACCEPTED)
        self.assertEqual(self.ledger.start(*self.key).state, JobState.APPLYING)
        staged = create_staging_file(self.final)
        self.assertEqual(staged.parent, self.final.parent.resolve())
        staged.write_bytes(b"verified candidate")
        job = self.ledger.stage(*self.key, staged, self.final)
        self.assertEqual(job.state, JobState.STAGED)
        self.assertEqual(job.candidate, DiskToken.capture(staged))
        return staged

    def verify(self):
        staged = self.stage()
        self.assertEqual(self.ledger.mark_verified(*self.key).state, JobState.VERIFIED)
        return staged

    def test_wal_state_machine_and_no_second_publication(self):
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("PRAGMA journal_mode").fetchone()[0], "wal")
        staged = self.verify()
        job = self.ledger.publish(*self.key)
        self.assertEqual(job.state, JobState.PUBLISHED)
        self.assertFalse(staged.exists())
        self.assertEqual(self.final.read_bytes(), b"verified candidate")
        self.assertTrue(job.candidate.same_artifact(DiskToken.capture(self.final)))
        self.assertEqual(self.accept(), job)
        self.assertEqual(JobLedger(self.path).reconcile(*self.key), job)
        with self.assertRaises(InvalidTransitionError):
            self.ledger.publish(*self.key)

    def test_idempotency_normalizes_request_and_is_scoped(self):
        first = self.accept()
        again = JobLedger(self.path).accept(*self.key, {"params": {"b": 2, "a": 1}, "destination": "output.ai"})
        self.assertEqual(first, again)
        with self.assertRaises(IdempotencyConflictError):
            self.ledger.accept(*self.key, {"params": {"a": 2}})
        other = self.ledger.accept("other-client", self.key[1], {"params": {"a": 2}})
        self.assertNotEqual(first.request_sha256, other.request_sha256)
        self.assertEqual(self.ledger.get(*self.key), first)

    def test_concurrent_starts_single_winner(self):
        def submit_and_start(_):
            ledger = JobLedger(self.path)
            ledger.accept(*self.key, {"shared": True})
            try:
                return ledger.start(*self.key).state
            except InvalidTransitionError:
                return None

        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(submit_and_start, range(4)))
        self.assertEqual(results.count(JobState.APPLYING), 1)
        self.assertEqual(self.ledger.get(*self.key).state, JobState.APPLYING)

    def test_reconcile_after_process_dies_between_file_move_and_commit(self):
        staged = self.verify()
        code = """
import os, sys
import core.wal as wal
publish = wal.publish_atomic
def publish_then_die(*args):
    publish(*args)
    os._exit(71)
wal.publish_atomic = publish_then_die
wal.JobLedger(sys.argv[1]).publish(sys.argv[2], sys.argv[3])
"""
        execution = subprocess.run([sys.executable, "-B", "-c", code, str(self.path), *self.key],
                                   cwd=ROOT, capture_output=True, timeout=15, check=False)
        self.assertEqual(execution.returncode, 71, execution.stderr.decode(errors="replace"))
        self.assertFalse(staged.exists())
        ledger = JobLedger(self.path)
        self.assertEqual(ledger.get(*self.key).state, JobState.NEEDS_RECONCILE)
        self.assertEqual(ledger.cancel(*self.key).cancellation, CancelState.AWAITING_HOST)
        job = ledger.reconcile(*self.key)
        self.assertEqual(job.state, JobState.PUBLISHED)
        self.assertEqual(job.cancellation, CancelState.ALREADY_PUBLISHED)

    def test_reconcile_before_file_move_resumes_from_verified(self):
        staged = self.verify()
        with patch("core.wal.publish_atomic", side_effect=OSError("interrupted before file move")):
            with self.assertRaises(OSError):
                self.ledger.publish(*self.key)
        self.assertEqual(self.ledger.get(*self.key).state, JobState.NEEDS_RECONCILE)
        self.assertTrue(staged.is_file())
        self.assertFalse(self.final.exists())
        self.assertEqual(self.ledger.reconcile(*self.key).state, JobState.VERIFIED)
        self.assertEqual(self.ledger.publish(*self.key).state, JobState.PUBLISHED)

    def test_reconcile_unknown_applying_and_resumable_staged(self):
        self.stage()
        self.assertEqual(self.ledger.mark_needs_reconcile(*self.key, "worker exited").state, JobState.NEEDS_RECONCILE)
        self.assertEqual(self.ledger.reconcile(*self.key).state, JobState.STAGED)
        other = ("client", "unfinished")
        self.accept(other)
        self.ledger.start(*other)
        job = self.ledger.mark_needs_reconcile(*other, "host result unknown")
        self.assertEqual(self.ledger.reconcile(*other), job)

    def test_existing_destination_with_identical_bytes_is_never_claimed_or_replaced(self):
        staged = self.verify()
        self.final.write_bytes(staged.read_bytes())
        foreign = DiskToken.capture(self.final)
        with self.assertRaises(FileExistsError):
            self.ledger.publish(*self.key)
        job = self.ledger.reconcile(*self.key)
        self.assertEqual(job.state, JobState.NEEDS_RECONCILE)
        self.assertIn("does not match", job.reason)
        self.assertEqual(DiskToken.capture(self.final), foreign)
        self.assertTrue(staged.is_file())

    def test_changed_candidate_cannot_be_verified_or_published(self):
        staged = self.stage()
        staged.write_bytes(b"another candidate")
        with self.assertRaisesRegex(RevisionConflictError, "candidate changed"):
            self.ledger.mark_verified(*self.key)
        self.ledger.mark_needs_reconcile(*self.key, "verification failed")
        self.assertEqual(self.ledger.reconcile(*self.key).state, JobState.NEEDS_RECONCILE)
        self.assertFalse(self.final.exists())

    def test_four_cancellation_states_and_safe_checkpoint(self):
        queue = ("client", "queued")
        applying = ("client", "applying")
        self.accept(queue)
        self.assertEqual(self.ledger.cancel(*queue).cancellation, CancelState.QUEUED_CANCELLED)
        with self.assertRaises(InvalidTransitionError):
            self.ledger.start(*queue)
        self.accept(applying)
        self.ledger.start(*applying)
        self.assertEqual(self.ledger.cancel(*applying).cancellation, CancelState.AWAITING_HOST)
        self.assertEqual(self.ledger.checkpoint(*applying).cancellation, CancelState.STOPPED_BETWEEN_STEPS)
        self.verify()
        self.assertEqual(self.ledger.publish(*self.key).state, JobState.PUBLISHED)
        self.assertEqual(self.ledger.cancel(*self.key).cancellation, CancelState.ALREADY_PUBLISHED)

    def test_verified_cancellation_prevents_any_file_move(self):
        staged = self.verify()
        self.assertEqual(self.ledger.cancel(*self.key).cancellation, CancelState.STOPPED_BETWEEN_STEPS)
        with self.assertRaises(InvalidTransitionError):
            self.ledger.publish(*self.key)
        self.assertTrue(staged.is_file())
        self.assertFalse(self.final.exists())


class RevisionTests(TemporaryFiles):
    def test_disk_and_host_tokens_reject_independent_conflicts(self):
        path = self.root / "document.ai"
        path.write_bytes(b"first")
        disk = DiskToken.capture(path)
        same = DiskToken.capture(self.root / "." / path.name)
        host = HostToken("document", 1, True)
        verify_expected_revision(disk, same, host, host)
        for updated in (replace(host, generation=2), replace(host, saved=False), replace(host, document_id="other")):
            with self.subTest(host=updated), self.assertRaisesRegex(RevisionConflictError, "REVISION_CONFLICT"):
                verify_expected_revision(disk, same, host, updated)
        for saved in (False, None):
            changed = replace(host, saved=saved)
            with self.assertRaises(RevisionConflictError):
                verify_expected_revision(disk, same, changed, changed)
        atime = path.stat().st_atime_ns
        path.write_bytes(b"other")
        os.utime(path, ns=(atime, disk.mtime_ns))
        changed = DiskToken.capture(path)
        self.assertEqual((changed.size, changed.mtime_ns), (disk.size, disk.mtime_ns))
        self.assertNotEqual(changed.sha256, disk.sha256)
        with self.assertRaisesRegex(RevisionConflictError, "source file"):
            verify_expected_revision(disk, changed, host, host)


class CoordinateTests(unittest.TestCase):
    def test_origin_scale_and_user_units_have_independent_expected_native_values(self):
        for unit, point in (("pt", (72, 144)), ("in", (1, 2)), ("mm", (25.4, 50.8)), ("px", (96, 192))):
            with self.subTest(unit=unit):
                frame = ArtboardCoordinates((100, 300, 500, 0), document_origin=(-30, 20), ruler_origin=(11, 25),
                                            scale_factor=10, unit=unit)
                for actual, expected in zip(frame.to_native(point), (88.2, 280.6), strict=True):
                    self.assertAlmostEqual(actual, expected, delta=1e-10)
                for actual, expected in zip(frame.to_user((88.2, 280.6)), point, strict=True):
                    self.assertLess(abs(actual - expected) * POINTS_PER_UNIT[unit], 1e-6)

    def test_affine_roundtrip_with_two_artboards_and_large_canvas(self):
        points = ((0.0, 0.0), (11.27, -15.976), (1000.731, 1750.42))
        for rect in ((100, 300, 500, 0), (1500, -700, 7100, -9000)):
            for scale in (1.0, 10.0):
                with self.subTest(rect=rect, scale=scale):
                    affine = Affine(0.4, -0.3, 0.12, 1.5, 12.8, 14.1)
                    frame = ArtboardCoordinates(rect, (57.5, -70.3), (4.1, 6.6), affine, scale, "mm")
                    for point in points:
                        for actual, expected in zip(frame.to_user(frame.to_native(point)), point, strict=True):
                            self.assertLess(abs(actual - expected) * POINTS_PER_UNIT["mm"], 1e-6)

    def test_rotated_envelope_uses_all_corners(self):
        frame = ArtboardCoordinates((10, 20, 110, -100), affine=Affine.rotation(90, (2, 2)))
        for actual, expected in zip(frame.bounds_to_native((0, 0, 4, 2)), (12, 20, 14, 16), strict=True):
            self.assertAlmostEqual(actual, expected, delta=1e-10)
        for actual, expected in zip(frame.bounds_to_user((12, 20, 14, 16)), (0, 0, 4, 2), strict=True):
            self.assertAlmostEqual(actual, expected, delta=1e-10)
        with self.assertRaises(ValueError):
            ArtboardCoordinates((0, 10, 10, 0), affine=Affine(a=0))


class IdentityTests(unittest.TestCase):
    def test_uuid_identity_survives_renaming_and_detects_wrong_revision(self):
        item = SimpleNamespace(Uuid="abc-123")
        first = capture_identity("file-1", "17", item, "before")
        renamed = capture_identity("file-1", "17", item, "after")
        self.assertEqual(first, renamed)
        self.assertEqual(first.key, ("file-1", "17", "abc-123"))
        document = SimpleNamespace(GetPageItemFromUuid=lambda uuid: item if uuid == "abc-123" else None)
        found = resolve_identity(document, renamed, document_id="file-1", revision="17")
        self.assertIs(found.item, item)
        self.assertEqual(found.status, UUIDStatus.NATIVE)
        self.assertEqual(resolve_identity(document, renamed, document_id="file-1", revision="18").status,
                         UUIDStatus.LOOKUP_FAILED)
        self.assertNotEqual(first, capture_identity("file-1", "17", SimpleNamespace(Uuid="other"), "before"))

    def test_explicit_fallback_and_missing_lookup(self):
        fallback = capture_identity("file-1", "17", SimpleNamespace(), "same")
        self.assertEqual(fallback.uuid_status, UUIDStatus.FALLBACK_REQUIRED)
        self.assertIsNone(fallback.key)
        self.assertEqual(resolve_identity(SimpleNamespace(), fallback, document_id="file-1", revision="17").status,
                         UUIDStatus.FALLBACK_REQUIRED)
        native = capture_identity("file-1", "17", SimpleNamespace(Uuid="uuid"), "same")
        self.assertEqual(resolve_identity(SimpleNamespace(), native, document_id="file-1", revision="17").status,
                         UUIDStatus.FALLBACK_REQUIRED)
        missing = SimpleNamespace(GetPageItemFromUuid=lambda _: None)
        self.assertEqual(resolve_identity(missing, native, document_id="file-1", revision="17").status,
                         UUIDStatus.LOOKUP_FAILED)


def dictionary(**entries):
    return DictionaryObject({NameObject("/" + key): value for key, value in entries.items()})


def stream(writer, data, *, compress=False):
    result = DecodedStreamObject()
    result.set_data(data)
    return writer._add_object(result.flate_encode() if compress else result)


def write_pdfx(path, *, icc=True, intent=True, bleed=True, font=True, info_version="PDF/X-4", xmp_version="PDF/X-4",
               conformance=None):
    writer = PdfWriter()
    writer.pdf_header = "%PDF-1.6"
    page = writer.add_blank_page(300, 200)
    page[NameObject("/TrimBox")] = RectangleObject((18, 18, 282, 182))
    if bleed is not False:
        page[NameObject("/BleedBox")] = RectangleObject((9, 9, 291, 191) if bleed is True else bleed)
    attributes = {"GTS_PDFXVersion": info_version}
    if conformance is not None:
        attributes["GTS_PDFXConformance"] = conformance
    writer.add_metadata({"/" + key: value for key, value in attributes.items()})
    xmp = f"""<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#"
      xmlns:pdfxid="http://www.npes.org/pdfx/ns/id/">
      <rdf:Description rdf:about="" pdfxid:GTS_PDFXVersion="{xmp_version}"/>
    </rdf:RDF>"""
    metadata = stream(writer, xmp.encode("utf-8"))
    metadata.get_object().update(dictionary(Type=NameObject("/Metadata"), Subtype=NameObject("/XML")))
    writer.root_object[NameObject("/Metadata")] = metadata
    profile = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
    if intent:
        output_intent = dictionary(Type=NameObject("/OutputIntent"), S=NameObject("/GTS_PDFX"),
                                   OutputConditionIdentifier=TextStringObject("Test sRGB"))
        if icc:
            data = profile if icc is True else icc
            profile_stream = stream(writer, data, compress=True)
            profile_stream.get_object()[NameObject("/N")] = NumberObject(3)
            output_intent[NameObject("/DestOutputProfile")] = profile_stream
        writer.root_object[NameObject("/OutputIntents")] = ArrayObject([writer._add_object(output_intent)])
    descriptor = dictionary(Type=NameObject("/FontDescriptor"))
    if font:
        descriptor[NameObject("/FontFile2")] = stream(writer, b"synthetic embedded TrueType payload")
    source_font = dictionary(Type=NameObject("/Font"), Subtype=NameObject("/TrueType"),
                             BaseFont=NameObject("/ABCDXY+TestFont"), FontDescriptor=writer._add_object(descriptor))
    form = stream(writer, b"/CS0 cs 0.5 scn BT /F1 10 Tf (text) Tj ET\n")
    form.get_object().update(dictionary(
        Type=NameObject("/XObject"), Subtype=NameObject("/Form"), BBox=RectangleObject((0, 0, 100, 100)),
        Resources=dictionary(Font=dictionary(F1=writer._add_object(source_font)),
                             ColorSpace=dictionary(CS0=NameObject("/DeviceGray"))),
    ))
    page[NameObject("/Resources")] = dictionary(XObject=dictionary(Fm1=form))
    page[NameObject("/Contents")] = stream(writer, b"0.1 0.2 0.3 rg 0 0 50 80 re f /Fm1 Do\n")
    writer.write(path)
    return profile


class PDFXTests(TemporaryFiles):
    def test_positive_pdfx_structure_reports_fonts_colors_and_icc(self):
        path = self.root / "print.pdf"
        profile = write_pdfx(path)
        report = check_pdfx(path, use_pdfium=True)
        self.assertTrue(report["passed"], report)
        self.assertEqual(report["output_intents"][0]["icc"]["sha256"], hashlib.sha256(profile).hexdigest())
        self.assertEqual(report["output_intents"][0]["icc"]["bytes"], len(profile))
        self.assertEqual(report["pages"][0]["color_spaces"], ["DeviceGray", "DeviceRGB"])
        self.assertTrue(report["pages"][0]["fonts"][0]["embedded"])
        self.assertIn("pdfium.page_count", {check["id"] for check in report["assertions"] if check["passed"]})

    def test_negative_pdfx_structure_identifies_specific_missing_or_invalid_evidence(self):
        path = self.root / "wrong.pdf"
        for options, assertion in (
            ({"intent": False}, "OutputIntents.GTS_PDFX"),
            ({"icc": False}, "OutputIntents.embedded_icc"),
            ({"icc": b"not an ICC profile"}, "OutputIntents.embedded_icc"),
            ({"bleed": False}, "page.1.BleedBox"),
            ({"bleed": (30, 30, 200, 100)}, "page.1.BleedBox"),
            ({"font": False}, "page.1.fonts_embedded"),
            ({"xmp_version": "PDF/X-4p"}, "GTS_PDFXVersion"),
            ({"info_version": "PDF/X-3"}, "GTS_PDFXVersion"),
            ({"conformance": "PDF/X-4p"}, "GTS_PDFXConformance"),
        ):
            with self.subTest(options=options):
                write_pdfx(path, **options)
                report = check_pdfx(path)
                self.assertFalse(report["passed"], report)
                self.assertIn(assertion, {check["id"] for check in report["assertions"] if not check["passed"]})
        write_pdfx(path, bleed=False)
        self.assertTrue(check_pdfx(path, require_bleed=False)["passed"])

    def test_invalid_pdf_produces_structured_failure(self):
        path = self.root / "invalid.pdf"
        path.write_bytes(b"")
        report = check_pdfx(path)
        self.assertFalse(report["passed"])
        self.assertEqual(report["assertions"][0]["id"], "pdf.readable")


if __name__ == "__main__":
    unittest.main()
