"""Paired clean controls and deliberately faulty local verifier inputs."""

from __future__ import annotations

import json
import math
from pathlib import Path

from pypdf.generic import BooleanObject, FloatObject, NameObject, RectangleObject

from benchmarks.fixtures import ICC_NAME, pdf_dict, pdf_stream, write_print_pdf
from core.handoff import read_handoff, write_handoff
from verify.pdfx_checker import check_pdfx
from verify.pdfx_icc import resolve_icc_profile
from verify.prepress_drc import check_pdf
from verify.visual_lvs import compare_pdf_pages


def trial(name, verifier, *, expect_accept, accepted, signal, observed):
    return {"id": name, "verifier": verifier, "expected_accept": expect_accept, "accepted": accepted,
            "observed": observed, "passed": accepted == expect_accept and signal}


def pdfx_trials(root):
    profile = resolve_icc_profile(ICC_NAME).read_bytes()
    invalid_length = (len(profile) + 4).to_bytes(4, "big") + profile[4:]
    bad_count = profile[:128] + b"\xff\xff\xff\xff" + profile[132:]
    offset = int.from_bytes(profile[136:140], "big")
    bad_offset = profile[:136] + (offset | 1).to_bytes(4, "big") + profile[140:]
    duplicate_tag = profile[:144] + profile[132:136] + profile[148:]
    icc_check = "OutputIntents.embedded_icc"
    for name, fixtures, expected in (
        ("valid-output-intent", {}, None),
        ("false-icc-length", {"icc": invalid_length}, icc_check),
        ("malformed-icc-tag-count", {"icc": bad_count}, icc_check),
        ("unaligned-icc-tag-offset", {"icc": bad_offset}, icc_check),
        ("duplicate-icc-tag-name", {"icc": duplicate_tag}, icc_check),
        ("wrong-icc-channel-count", {"channels": 3}, icc_check),
        ("bleed-inside-trim", {"bleed": (20, 20, 160, 124)}, "page.1.BleedBox"),
    ):
        path = root / (name + ".pdf")
        write_print_pdf(path, **({"icc": profile} | fixtures))
        report = check_pdfx(path, use_pdfium=True)
        failed = sorted(entry["id"] for entry in report["assertions"] if not entry["passed"])
        yield trial(name, "pdfx_checker", expect_accept=expected is None, accepted=report["passed"],
                    signal=failed == ([expected] if expected else []),
                    observed={"failed_checks": failed, "expected_check": expected})


def drc_trials(root):
    def white_resources(overprint):
        def resources(writer):
            inside = pdf_stream(writer, b"0 0 0 0 k 40 60 10 10 re f\n",
                                Type=NameObject("/XObject"), Subtype=NameObject("/Form"),
                                BBox=RectangleObject((0, 0, 180, 144)))
            return pdf_dict(XObject=pdf_dict(Latent=inside),
                            ExtGState=pdf_dict(Proof=pdf_dict(op=BooleanObject(overprint), ca=FloatObject(0))))
        return resources

    for name, content, resources, expected in (
        ("transparent-process-white-knockout", b"q /Proof gs /Latent Do Q", white_resources(False), None),
        ("hidden-white-overprint-in-form", b"q /Proof gs /Latent Do Q", white_resources(True), "white_overprint"),
        ("300-percent-tac-boundary", b".75 .75 .75 .75 k 40 60 20 20 re f", None, None),
        ("340-percent-tac", b".90 .90 .80 .80 k 40 60 20 20 re f", None, "tac"),
    ):
        path = root / (name + ".pdf")
        write_print_pdf(path, content, resources=resources)
        report = check_pdf(path)
        errors = {check["check_id"]: check for check in report["checks"]
                  if not check["passed"] and check["severity"] == "error"}
        exact = sorted(errors) == ([expected] if expected else [])
        observed = {"error_checks": sorted(errors), "expected_check": expected}
        if exact and expected == "white_overprint":
            exact = any("/Latent@" in item["where"] and item["role"] == "fill"
                        for item in errors[expected]["evidence"]["findings"])
        if exact and expected == "tac":
            observed["tac_percent"] = errors[expected]["evidence"]["findings"][0]["tac_percent"]
            exact = math.isclose(observed["tac_percent"], 340, rel_tol=0, abs_tol=1e-9)
        yield trial(name, "prepress_drc", expect_accept=expected is None, accepted=report["passed"],
                    signal=exact, observed=observed)


def lvs_trials(root):
    reference = root / "reference.pdf"
    same = b"0 1 1 0 k 40 50 10 10 re f\n"
    write_print_pdf(reference, same)
    for name, content, size, expected_comparable, expected_pixels, expected_box in (
        ("different-metadata-identical-pixels", same, (180, 144), True, 0, None),
        ("same-area-one-point-shift", b"0 1 1 0 k 41 50 10 10 re f\n", (180, 144), True, 20, (40, 84, 51, 94)),
        ("changed-page-extent", same, (181, 144), False, None, None),
    ):
        candidate = root / (name + ".pdf")
        write_print_pdf(candidate, content, size=size, title=name)
        diff = compare_pdf_pages(reference, candidate)
        observed = (diff["comparable"], diff["changed_pixels"], diff["changed_bbox_page_px"])
        yield trial(name, "visual_lvs", expect_accept=expected_pixels == 0, accepted=diff["passed"],
                    signal=observed == (expected_comparable, expected_pixels, expected_box),
                    observed=dict(zip(("comparable", "changed_pixels", "bbox"), observed)))


def handoff_trials(root):
    folder = root / "handoff"
    folder.mkdir()
    candidate = folder / "press.pdf"
    write_print_pdf(candidate)
    original = candidate.read_bytes()
    manifest = folder / "manifest.json"
    clean = write_handoff(manifest, folder, {"press.pdf": {"fixture": "1"}})
    reread = read_handoff(manifest, folder)
    yield trial("valid-manifest", "handoff", expect_accept=True, accepted=True, signal=reread == clean,
                observed={"returned_artifacts": len(reread["artifacts"])})

    (root / "outside.pdf").write_bytes(original)  # The forbidden relative path names existing, matching bytes.
    for name, entry_fields, duplicate, expected in (
        ("relative-path-escape", {"path": "../outside.pdf"}, False, "portable relative"),
        ("sha256-claim-replaced", {"sha256": "f" * 64}, False, "fingerprint mismatch"),
        ("duplicate-schema-key", {}, True, "Duplicate handoff key"),
        ("same-size-artifact-replaced", {}, False, "fingerprint mismatch"),
    ):
        data = clean | {"artifacts": [clean["artifacts"][0] | entry_fields]}
        payload = json.dumps(data)
        if duplicate:
            payload = '{"schema":"forged",' + payload[1:]
        if name == "same-size-artifact-replaced":
            altered = original.replace(b"Carton proof", b"Carton spoof")
            if altered == original or len(altered) != len(original):
                raise AssertionError("The fixture must change the PDF without changing its length")
            candidate.write_bytes(altered)
        manifest.write_text(payload, encoding="utf-8")
        try:
            read_handoff(manifest, folder)
        except ValueError as error:
            accepted, message = False, str(error)
        else:
            accepted, message = True, ""
        yield trial(name, "handoff", expect_accept=False, accepted=accepted, signal=expected in message,
                    observed={"expected_message": expected, "message": message})


def run_challenges(root: Path) -> list[dict]:
    return [result for exercise in (pdfx_trials, drc_trials, lvs_trials, handoff_trials) for result in exercise(root)]


def challenge_metrics(trials):
    faults = [specimen for specimen in trials if not specimen["expected_accept"]]
    controls = [specimen for specimen in trials if specimen["expected_accept"]]
    detected = sum(specimen["passed"] for specimen in faults)
    false_positives = sum(not specimen["accepted"] for specimen in controls)
    return {"faults": len(faults), "faults_detected": detected, "detection_rate": detected / len(faults),
            "clean_controls": len(controls), "false_positives": false_positives,
            "false_positive_rate": false_positives / len(controls), "passed": all(item["passed"] for item in trials)}
