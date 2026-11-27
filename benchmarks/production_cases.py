"""Filesystem, WAL, concurrent revision and simulated native-bridge work orders."""

from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
import struct
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from zipfile import ZipFile

from pypdf import PdfReader

from backends.batch_production import run_batch, submit_batch
from backends.native_pipe import HostStateSuspect, NativeBridge, NativeProfile, TransportError
from benchmarks.cases import Case, require
from benchmarks.fixtures import write_print_pdf
from core.batch_jobs import BatchLedger
from core.plan_jobs import CALLER_SCOPE
from core.session import DiskToken, HostToken, RevisionConflictError, verify_expected_revision
from core.wal import JobLedger


def wal_receipt(path, operation, variants=None):
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        require(db.execute("PRAGMA journal_mode").fetchone() == ("wal",), "Expected SQLite WAL")
        integrity = [row[0] for row in db.execute("PRAGMA quick_check")]
        require(integrity == ["ok"], integrity)
        jobs = db.execute("SELECT operation_key, state FROM jobs").fetchall()
        require(jobs == [(operation, "published")], jobs)
        records = {"jobs": len(jobs)}
        if variants is not None:
            batches = db.execute("SELECT operation_key, total, in_host FROM batches").fetchall()
            outcomes = db.execute("SELECT name, outcome FROM batch_variants ORDER BY position").fetchall()
            require(batches == [(operation, len(variants), 0)], batches)
            require(outcomes == [(sku, "produced") for sku in variants], outcomes)
            records.update(batches=len(batches), variant_checkpoints=len(outcomes))
    return {"sqlite_quick_check": "ok", "records": records, "checked_records": sum(records.values()),
            "corrupt_or_missing_records": 0}


def carton_variants(root):
    template, output, ledger = (root / name for name in ("template.ai", "supplier.zip", "batch.sqlite"))
    write_print_pdf(template)
    template_bytes = template.read_bytes()
    variants = [f"SKU-{number:02d}" for number in range(1, 13)]
    params = {"operation_key": "carton-line", "source_ai": str(template), "output_path": str(output),
              "expected_revision": hashlib.sha256(template_bytes).hexdigest(), "proof_pixels": 64,
              "dataset_column": "dataset",
              "rows": [{"variant_id": sku, "dataset": f"Carton {index:02d}"} for index, sku in enumerate(variants, 1)]}
    calls, cancellations = [], []

    def simulate_host(task):
        calls.append(task.dataset_name)
        if len(calls) == 4:
            cancellations.append(BatchLedger(ledger).cancel_batch(params["operation_key"]).cancellation)
        shutil.copyfile(task.draft, task.editable)
        write_print_pdf(task.native_pdf, f"0 .{len(calls):02d} .5 0 k 40 60 20 20 re f\n".encode("ascii"), pdfx=True)
        with PdfReader(task.editable, strict=True) as reopened:
            return {"reopened_ai": len(reopened.pages) == 1, "illustrator_version": "simulated-fixture",
                    "links": [], "fonts": []}

    start = time.perf_counter()
    paused = submit_batch(params, ledger, simulate_host)
    initial_ms = (time.perf_counter() - start) * 1000
    require(cancellations == ["awaiting_host"] and paused["batch"]["processed"] == 4 and not output.exists(), paused)
    require(paused["cancellation"] == "stopped_between_steps", paused)
    start = time.perf_counter()
    done = run_batch(ledger, params["operation_key"], simulate_host, resume=True)
    recovery_ms = (time.perf_counter() - start) * 1000
    require(done["passed"] and done["state"] == "published" and done["batch"]["produced"] == 12, done)
    require(calls == [f"Carton {index:02d}" for index in range(1, 13)], "A checkpointed variant replayed")
    require(template.read_bytes() == template_bytes, "Original template changed")
    manifest_name = "handoff.manifest.v1.json"
    kinds = ("editable.ai", "print.pdf", "links.json", "fonts.json", "screen-proof.png")
    with ZipFile(output) as bundle:
        entries = json.loads(bundle.read(manifest_name))["artifacts"]
        expected = {"batch-results.json"} | {f"variants/{sku}/{kind}" for sku in variants for kind in kinds}
        require(set(bundle.namelist()) == expected | {manifest_name}, "Unexpected supplier archive members")
        require(len(entries) == len(expected) and {entry["path"] for entry in entries} == expected, entries)
        for entry in entries:
            raw = bundle.read(entry["path"])
            require((len(raw), hashlib.sha256(raw).hexdigest()) == (entry["size"], entry["sha256"]), entry)
    return {"published_variants": 12, "repeated_variants": 0, "manifest_artifacts": len(entries),
            "zip_bytes": output.stat().st_size,
            "wal": wal_receipt(ledger, params["operation_key"], variants),
            "recovery": {"from": "stopped_between_steps", "action": "Resume from the persisted fourth variant",
                         "initial_ms": initial_ms, "elapsed_ms": recovery_ms}}


CRASH_AFTER_ATOMIC_MOVE = """
import os
import sys
import core.wal as wal

move = wal.publish_atomic

def move_then_lose_process(candidate, destination):
    move(candidate, destination)
    os._exit(86)

wal.publish_atomic = move_then_lose_process
wal.JobLedger(sys.argv[1]).publish(sys.argv[2], sys.argv[3])
"""


def recover_interrupted_publish(root):
    ledger_path, candidate, final = (root / name for name in ("jobs.sqlite", "stage.ai", "finished.ai"))
    write_print_pdf(candidate)
    expected = hashlib.sha256(candidate.read_bytes()).hexdigest()
    key = CALLER_SCOPE, "crash-publish"
    ledger = JobLedger(ledger_path)
    request = {"output_sha256": expected}
    before = ledger.accept(*key, request)
    ledger.start(*key)
    ledger.stage(*key, candidate, final)
    ledger.mark_verified(*key)
    start = time.perf_counter()
    child = subprocess.run([sys.executable, "-B", "-c", CRASH_AFTER_ATOMIC_MOVE, str(ledger_path), *key],
                           cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, timeout=30)
    initial_ms = (time.perf_counter() - start) * 1000
    require(child.returncode == 86 and final.is_file() and not candidate.exists(),
            {"child_exit": child.returncode, "stderr": child.stderr})
    require(hashlib.sha256(final.read_bytes()).hexdigest() == expected, "Move changed staged bytes")
    start = time.perf_counter()
    reopened = JobLedger(ledger_path)
    pending = reopened.get(*key)
    require(pending.state == "needs_reconcile" and pending.reason == "publication pending", pending)
    recovered = reopened.reconcile(*key)
    require(recovered.state == "published" and recovered.request_sha256 == before.request_sha256, recovered)
    require(reopened.accept(*key, request) == recovered, "Idempotent retry changed the recovered job")
    require(hashlib.sha256(final.read_bytes()).hexdigest() == expected, "Reconciliation changed published bytes")
    return {"child_exit": child.returncode, "published_sha256": expected, "wal": wal_receipt(ledger_path, key[1]),
            "recovery": {"from": pending.state, "action": "Verify the already moved candidate and reconcile",
                         "initial_ms": initial_ms, "elapsed_ms": (time.perf_counter() - start) * 1000}}


def independent_revision_tokens(root):
    source = root / "draft.ai"
    source.write_bytes(b"first")
    generation = 1
    lock = threading.Lock()
    conflicts = []

    def pair():
        return DiskToken.capture(source), HostToken(str(source), generation, True)

    def interleave(axis, ready):
        nonlocal generation
        ready.wait(timeout=10)
        with lock:
            if axis == "disk":
                source.write_bytes(b"later")
            else:
                generation += 1

    with ThreadPoolExecutor(max_workers=1) as executor:
        for axis, expected_detail in (("disk", "source file revision"), ("host", "host document")):
            with lock:
                disk, host = pair()
            ready = threading.Barrier(2)
            peer = executor.submit(interleave, axis, ready)
            ready.wait(timeout=10)
            peer.result(timeout=10)
            with lock:
                actual_disk, actual_host = pair()
                require((disk != actual_disk, host != actual_host) == (axis == "disk", axis == "host"), axis)
                try:
                    verify_expected_revision(disk, actual_disk, host, actual_host)
                except RevisionConflictError as error:
                    require(error.code == "REVISION_CONFLICT" and expected_detail in str(error), str(error))
                    conflicts.append(axis)
                else:
                    raise AssertionError(f"The stale {axis} token was accepted")
                verify_expected_revision(actual_disk, actual_disk, actual_host, actual_host)
    return {"conflicting_tokens": conflicts, "fresh_pair_verified": True}


PROFILE = NativeProfile(host_version="30.0.0.42", app_context_suite=3, art_style_suite=12,
                        art_style_parser_suite=9, evidence_id="benchmark-fixture")


def capability_fixture(art_style_suite):
    texts = (PROFILE.host_version.encode("ascii"), PROFILE.evidence_id.encode("ascii"))
    return (struct.pack("<4sBBH", b"AILB", 1, 1, 0)
            + struct.pack("<HHIIIII", 30, 64, 3, art_style_suite, 9, 63, 1)
            + b"".join(bytes([len(text)]) + text for text in texts))


def abi_drift(_root):
    commands, fallbacks = [], []

    def host(request):
        commands.append(request[5])
        return capability_fixture(13)

    def fallback():
        fallbacks.append("tier2")
        return {"style_id": "compatibility-fixture"}

    client = NativeBridge(host, PROFILE)
    status = client.status()
    require(status["tier"] == 2 and status["reason"] == "abi_profile_mismatch", status)
    result = client.execute("inspect_art_style", fallback=fallback)
    require(commands == [1, 1] and fallbacks == ["tier2"] and result == {"style_id": "compatibility-fixture"},
            (commands, fallbacks, result))
    return {"drifted_suite": "art_style 12 to 13", "native_commands": commands, "fallbacks": len(fallbacks)}


def uncertain_native_write(_root):
    commands, fallbacks = [], []

    def host(request):
        code = request[5]
        commands.append(code)
        if code == 1:
            return capability_fixture(12)
        raise TransportError("Fixture lost the response after sending the edit", sent=True)

    bridge = NativeBridge(host, PROFILE)
    for _ in range(2):
        try:
            bridge.execute("edit_art_style_layers", inspection_id=7, layer_index=1, stroke_width_pt=2,
                           fallback=lambda: fallbacks.append("unexpected replay"))
        except HostStateSuspect:
            pass
        else:
            raise AssertionError("Uncertain native write did not latch the session")
    status = bridge.status()
    require(commands == [1, 3] and not fallbacks and status["writes_blocked"], status)
    return {"native_commands": commands, "write_replays": 0, "writes_blocked": True}


PRODUCTION = (
    Case("P21", "batch_wal", "Publish 12 cartons after an in-flight cancellation and resume", "simulated",
         "Simulated Illustrator producer with actual SQLite WAL, PDF and ZIP verification", carton_variants),
    Case("P22", "batch_wal", "Recover an interrupted publish after an atomic file move", "offline",
         "Real local subprocess exit and persisted SQLite WAL recovery", recover_interrupted_publish),
    Case("P23", "concurrency_abi", "Reject disk and host token conflicts independently", "simulated",
         "Real concurrent threads and filesystem with a simulated saved-host generation", independent_revision_tokens),
    Case("P24", "concurrency_abi", "Use the compatibility backend after a single suite drifts", "simulated",
         "Native protocol reply fixture and observable fallback dispatch", abi_drift),
    Case("P25", "concurrency_abi", "Block replay when an in-flight native write loses its response", "simulated",
         "Native transport fixture after request dispatch", uncertain_native_write),
)
