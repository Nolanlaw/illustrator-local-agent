"""Durable execution and publication for one VectorOpPlan artifact."""

from __future__ import annotations

import json
import shutil
import tempfile
from dataclasses import asdict
from pathlib import Path

from pypdf import PdfReader

from core.session import DiskToken, RevisionConflictError, destination_path
from core.wal import Job, JobLedger, JobState, InvalidTransitionError
from ir.compiler import compile_plan
from ir.schema import ExportPdfxPreset, RelinkOrEmbedImage
from ir.validator import PlanValidation
from verify.pdfx_icc import embed_output_intent_icc, resolve_icc_profile
from verify.prepress_drc import check_pdf

CALLER_SCOPE = "local"


def job_report(job: Job) -> dict:
    report = asdict(job)
    if job.state == JobState.PUBLISHED:
        try:
            published = DiskToken.capture(job.destination)
            if job.candidate is None or not job.candidate.same_artifact(published):
                raise RevisionConflictError("the published artifact has changed")
        except (OSError, ValueError, RevisionConflictError) as error:
            report.update(output=None, output_error=str(error))
        else:
            report["output"] = asdict(published)
    return report


def _cleanup(directory: Path, files: tuple[Path, ...]) -> None:
    for path in files:
        path.unlink(missing_ok=True)
    directory.rmdir()


def apply_plan_job(validated: PlanValidation, output_path: str, ledger_path: Path, invoke, host_lock) -> dict:
    """Open and mutate a private copy, verify it, and let the WAL publish one file."""
    if not validated.passed or validated.plan is None:
        return validated.report()
    plan, scene, work_order = validated.plan, validated.scene, validated.profile
    if scene is not None and (scene.document_id != plan.document_id or scene.revision != plan.expected_revision):
        raise RevisionConflictError("the source snapshot must name this document and exact saved revision")

    source_path, requested = Path(plan.document_id), Path(output_path)
    pdf_step = plan.ops[-1] if isinstance(plan.ops[-1], ExportPdfxPreset) else None
    suffix = ".pdf" if pdf_step else ".ai"
    if (not source_path.is_absolute() or source_path.suffix.lower() != ".ai"
            or not requested.is_absolute() or requested.suffix.lower() != suffix):
        raise ValueError(f"Use a saved absolute .ai source path and a new absolute {suffix} output path")
    final = destination_path(requested)
    source_path = source_path.resolve(strict=True)
    if final == source_path:
        raise ValueError("Use a different output filename from the source")

    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    ledger = JobLedger(ledger_path)
    key = CALLER_SCOPE, plan.operation_key
    job = ledger.accept(*key, {
        "plan": plan.canonical_data(), "output": str(final), "profile": work_order.model_dump(mode="json"),
        "scene": scene.model_dump(mode="json") if scene is not None else None,
        "authorized_steps": sorted(validated.authorized_steps),
    })
    result = {"plan_sha256": validated.plan_sha256, "created_agent_ids": validated.created_agent_ids}
    reply = None

    def receipt(current, **details):
        nonlocal reply
        observed = job_report(current)
        reply = {**result, "passed": bool(observed.get("output")), "job": observed, **details}
        return reply

    if job.state == JobState.NEEDS_RECONCILE and job.reason == "publication pending":
        job = ledger.reconcile(*key)
        if job.state == JobState.VERIFIED and job.cancellation is None:
            return receipt(ledger.publish(*key))
    if job.state != JobState.ACCEPTED or job.cancellation:
        return receipt(job)

    directory = None
    files = ()
    retain = False
    native = None
    print_verification = None
    with host_lock:
        try:
            ledger.start(*key)
        except InvalidTransitionError:
            return receipt(ledger.get(*key))
        try:
            source = DiskToken.capture(source_path)
            if source.sha256 != plan.expected_revision:
                raise RevisionConflictError("the saved source SHA-256 differs from expected_revision")
            if final.exists() or final.is_symlink():
                raise FileExistsError(f"Output already exists: {final}")
            inputs = [DiskToken.capture(step.path) for step in plan.ops
                      if isinstance(step, RelinkOrEmbedImage) and step.path]
            recipe = (pdf_step.output_intent or work_order.output_intent) if pdf_step else None
            icc = resolve_icc_profile(recipe.icc_profile) if recipe else None
            directory = Path(tempfile.mkdtemp(prefix=".illustrator-plan-", dir=final.parent))
            draft, native_file = directory / "source.ai", directory / ("native" + suffix)
            candidate = directory / "with-output-intent.pdf" if pdf_step else native_file
            files = (draft, native_file, candidate) if pdf_step else (draft, native_file)
            shutil.copyfile(source.path, draft)
            if DiskToken.capture(draft).sha256 != source.sha256 or DiskToken.capture(source.path) != source:
                raise RevisionConflictError("the saved source changed while staging the private copy")
            if (job := ledger.checkpoint(*key)).cancellation:
                return receipt(job)
            script = compile_plan(validated, source_path=source.path, draft_path=draft, output_path=native_file)
            retain = True
            native = json.loads(invoke(script))
            if not isinstance(native, dict) or type(native.get("ok")) is not bool:
                raise RuntimeError("Illustrator returned an invalid transaction receipt")
            retain = not (native["ok"] or native.get("rolled_back") is True)
            if not native["ok"]:
                raise RuntimeError(f"Illustrator step {native.get('failed_step')}: {native.get('error')}")
            if (job := ledger.checkpoint(*key)).cancellation:
                return receipt(job, native=native)
            if DiskToken.capture(source.path) != source:
                raise RevisionConflictError("the saved source changed while Illustrator was applying the plan")
            if DiskToken.capture(native_file).path != str(native_file):
                raise ValueError("Illustrator's staged output must be a regular file in the private directory")

            if recipe:
                icc_report = embed_output_intent_icc(
                    native_file, candidate, icc, recipe.condition, recipe.condition_id,
                    require_bleed=work_order.min_bleed_mm > 0,
                )
            else:
                icc_report = None
            if (job := ledger.checkpoint(*key)).cancellation:
                return receipt(job, native=native)

            job = ledger.stage(*key, candidate, final)
            if icc_report:
                if job.candidate.sha256 != icc_report["pdf_sha256"]:
                    raise RevisionConflictError("the ICC-verified candidate changed before WAL staging")
                drc = check_pdf(candidate, work_order)
                print_verification = {"icc": icc_report["verification"], "icc_sha256": icc_report["icc_sha256"],
                                      "drc": drc}
                if not drc["passed"]:
                    violations = [check["check_id"] for check in drc["checks"]
                                  if check["severity"] == "error" and not check["passed"]]
                    raise ValueError("Exported PDF fails work-order DRC: " + ", ".join(violations))
            else:
                with PdfReader(candidate) as reader:
                    if native.get("reopened_ai") is not True or reader.is_encrypted or not reader.pages:
                        raise ValueError("Illustrator did not reopen a readable, PDF-compatible AI")
            if DiskToken.capture(source.path) != source:
                raise RevisionConflictError("the source changed before publication")
            if any(DiskToken.capture(asset.path) != asset for asset in inputs):
                raise RevisionConflictError("a relinked source image changed before publication")
            ledger.mark_verified(*key)
            retain = True
            job = ledger.publish(*key)
            retain = False
            return receipt(job, native=native, print_verification=print_verification)
        except Exception as error:
            job = ledger.get(*key)
            if job.cancellation and not retain:
                return receipt(ledger.checkpoint(*key), native=native)
            detail = str(error)
            if retain and directory is not None:
                detail += f" | Private files retained for reconciliation: {directory}"
            job = ledger.mark_needs_reconcile(*key, detail)
            if job.cancellation and job.reason != "publication pending" and native and native.get("ok"):
                retain = False
            return receipt(job, native=native, print_verification=print_verification, error=detail)
        finally:
            if directory is not None and not retain:
                try:
                    _cleanup(directory, files)
                except OSError as error:
                    if reply is None:
                        raise
                    reply["cleanup_warning"] = f"{directory}: {error}"
