"""Render revision-pinned CSV/JSON variants and atomically publish a supplier ZIP."""

from __future__ import annotations

import csv
import gc
import hashlib
import json
import os
import shutil
import tempfile
import zipfile
from contextlib import closing, nullcontext
from dataclasses import dataclass
from importlib.metadata import version
from pathlib import Path, PureWindowsPath
from typing import Annotated, Literal

import pypdfium2 as pdfium
from pydantic import Field, StringConstraints, TypeAdapter, model_validator
from pypdf import PdfReader
from pypdf.errors import PdfReadError

from core.batch_jobs import SCOPE, BatchLedger
from core.handoff import read_handoff, write_handoff
from core.plan_jobs import job_report
from core.prepress_model import AgentId, ItemSelector, Sha256, parse_scene, selector_key
from core.session import DiskToken, RevisionConflictError, destination_path
from core.wal import InvalidTransitionError, JobState
from ir.compiler import compile_batch_variant
from profiles.loader import Name, OutputIntentRecipe, PrepressProfile, ProfileId, StrictModel, load_profile
from verify.pdfium_runtime import PDFIUM_LOCK
from verify.pdfx_icc import embed_output_intent_icc, resolve_icc_profile
from verify.prepress_drc import check_pdf

MANIFEST = "handoff.manifest.v1.json"
FILES = ("editable.ai", "print.pdf", "links.json", "fonts.json", "screen-proof.png")
VariantId = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")]
VARIANT_ID = TypeAdapter(VariantId)
Cell = str | bool


class BatchBinding(StrictModel):
    column: Name
    target: ItemSelector
    kind: Literal["text", "image", "visibility"]


class BatchRequest(StrictModel):
    operation_key: AgentId
    source_ai: str
    expected_revision: Sha256
    output_path: str
    data_path: str | None = None
    rows: list[dict[str, Cell]] | None = Field(default=None, min_length=1, max_length=5000)
    name_column: Name = "variant_id"
    dataset_column: Name | None = None
    bindings: list[BatchBinding] = Field(default_factory=list, max_length=128)
    profile: ProfileId = "offset_packaging_v1"
    output_intent: OutputIntentRecipe | None = None
    artboard_index: int = Field(default=0, ge=0)
    bleed_mm: float | None = Field(default=None, ge=0, le=100)
    sample_every: int = Field(default=25, ge=1, le=250)
    memory_limit_mib: int | None = Field(default=None, ge=1)
    proof_pixels: int = Field(default=800, ge=64, le=2400)
    scene: dict | None = None
    allow_dieline_changes: bool = False

    @model_validator(mode="after")
    def validate_inputs(self):
        if (self.data_path is None) == (self.rows is None):
            raise ValueError("Provide one UTF-8 CSV/JSON file or inline JSON rows")
        if self.dataset_column is not None and self.bindings:
            raise ValueError("Choose a native dataset column or direct bindings")
        keys = [(selector_key(binding.target), binding.kind == "visibility") for binding in self.bindings]
        if len(set(keys)) != len(keys):
            raise ValueError("An item can have one content binding and one visibility binding")
        return self


class HostOutcomeUnknown(RuntimeError):
    """A host call might still own its private files or application state."""


class VariantRejected(ValueError):
    """The host confirmed it closed its private document without publishing."""


@dataclass(frozen=True)
class VariantTask:
    source: Path
    draft: Path
    editable: Path
    native_pdf: Path
    bindings: list[dict]
    dataset_name: str | None
    config: dict


def _json_object(pairs):
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError("Duplicate JSON field in the variant data")
    return data


def _load_rows(params):
    if params.rows is not None:
        return params.rows, None
    path = Path(params.data_path)
    if not path.is_absolute() or path.suffix.lower() not in (".csv", ".json"):
        raise ValueError("Use an absolute local CSV or JSON path")
    token = DiskToken.capture(path)
    if token.size > 16 * 1024 * 1024:
        raise ValueError("CSV/JSON data exceeds 16 MiB")
    with Path(token.path).open(encoding="utf-8-sig", newline="") as stream:
        if path.suffix.lower() == ".json":
            rows = json.load(stream, object_pairs_hook=_json_object)
        else:
            records = csv.DictReader(stream, strict=True)
            headers = records.fieldnames or []
            if len(headers) != len(set(headers)):
                raise ValueError("CSV headers must be unique")
            rows = list(records)
    if DiskToken.capture(path) != token:
        raise RevisionConflictError("Batch data changed while it was read")
    return rows, Path(token.path).parent


def prepare_batch(raw_request: BatchRequest | dict) -> dict:
    """Freeze the work order, input rows and binding schema before allocating a job."""
    params = (raw_request if isinstance(raw_request, BatchRequest) else
              BatchRequest.model_validate_json(json.dumps(raw_request, allow_nan=False)))
    source, output = Path(params.source_ai), Path(params.output_path)
    if not source.is_absolute() or source.suffix.lower() != ".ai" or not output.is_absolute() or output.suffix.lower() != ".zip":
        raise ValueError("Supply a saved absolute .ai source and a new absolute .zip output filename")
    source, output = source.resolve(strict=True), destination_path(output)
    profile = load_profile(params.profile)
    recipe = params.output_intent or profile.output_intent
    bleed = profile.min_bleed_mm if params.bleed_mm is None else params.bleed_mm
    if recipe is None or bleed < profile.min_bleed_mm:
        raise ValueError("Supply a PDF/X-4 preset, real output ICC and at least the required work-order bleed")
    scene = parse_scene(params.scene) if params.scene is not None else None
    if scene is not None and (scene.document_id != str(source) or scene.revision != params.expected_revision):
        raise RevisionConflictError("The batch scene does not name the template's exact saved revision")
    if scene is not None and scene.artboards and not any(a.index == params.artboard_index for a in scene.artboards):
        raise ValueError("The requested artboard is absent in the batch scene")
    rows, base = _load_rows(params)
    if not isinstance(rows, list) or not 1 <= len(rows) <= 5000:
        raise ValueError("Provide between 1 and 5,000 variant rows")
    names = set()
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("Each JSON row must be an object")
        name = row.get(params.name_column)
        if (not isinstance(name, str) or not VARIANT_ID.validator.isinstance_python(name) or name.endswith(".")
                or PureWindowsPath(name).is_reserved() or name.casefold() in names):
            raise ValueError("Use unique, portable variant IDs of 1–64 characters")
        names.add(name.casefold())
    config = params.model_dump(mode="json", exclude={"rows", "data_path", "scene"})
    config.update(source_ai=str(source), output_path=str(output), rows=rows, data_dir=str(base) if base else None,
                  output_intent=recipe.model_dump(mode="json"), bleed_mm=bleed,
                  work_order=profile.model_dump(mode="json"), scene=scene.model_dump(mode="json") if scene else None)
    return config


def _variant_inputs(row, config):
    bindings, links = [], []
    if not config["bindings"]:
        dataset = row.get(config["dataset_column"] or "dataset_name")
        if not isinstance(dataset, str) or not dataset.strip() or len(dataset) > 1024 or "\x00" in dataset:
            raise VariantRejected("The variant needs a native dataset name")
        return bindings, dataset, links
    for binding in config["bindings"]:
        value = row.get(binding["column"])
        kind = binding["kind"]
        if kind == "visibility":
            if isinstance(value, str):
                text = value.casefold().strip()
                value = {"true": True, "false": False, "1": True, "0": False, "yes": True, "no": False}.get(text)
            if type(value) is not bool:
                raise VariantRejected(f"Invalid visibility in {binding['column']}")
        elif not isinstance(value, str) or "\x00" in value or len(value) > 65535:
            raise VariantRejected(f"Invalid text or image path in {binding['column']}")
        elif kind == "image":
            path = Path(value)
            if not path.is_absolute():
                if not config["data_dir"] or path.drive:
                    raise VariantRejected("Inline image bindings need an absolute local path")
                path = Path(config["data_dir"]) / path
            token = DiskToken.capture(path)
            links.append(token)
            value = Path(token.path).as_posix()
        else:
            value = value.replace("\r\n", "\r").replace("\n", "\r")
        bindings.append({"target": binding["target"], "kind": kind, "value": value})
    return bindings, None, links


def produce_native_variant(task: VariantTask, invoke) -> dict:
    script = compile_batch_variant(task.config, source=task.source, draft=task.draft, editable=task.editable,
                                   pdf=task.native_pdf, dataset_name=task.dataset_name, bindings=task.bindings)
    try:
        native = json.loads(invoke(script))
    except Exception as error:
        raise HostOutcomeUnknown("Illustrator did not return a confirmed variant receipt") from error
    if not isinstance(native, dict):
        raise HostOutcomeUnknown("Illustrator returned an invalid variant receipt")
    if native.get("ok") is False and native.get("rolled_back") is True:
        raise VariantRejected(f"{native.get('failed_step')}: {native.get('error')}")
    if native.get("ok") is not True or native.get("reopened_ai") is not True:
        raise HostOutcomeUnknown("Illustrator did not confirm save, reopen and close")
    return native


def _write_json(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")


def _proof(pdf, output, pixels):
    with PDFIUM_LOCK, pdfium.PdfDocument(pdf) as document, closing(document[0]) as page:
        scale = pixels / max(page.get_size())
        with closing(page.render(scale=scale, draw_annots=False)) as bitmap:
            bitmap.to_pil().convert("RGB").save(output, format="PNG")


def _finish_variant(task, native, icc):
    if native.get("reopened_ai") is not True or not native.get("illustrator_version"):
        raise VariantRejected("The editable AI has no native readback receipt")
    with PdfReader(task.editable) as reader:
        if reader.is_encrypted or not reader.pages:
            raise VariantRejected("The reopened AI lacks a readable PDF-compatible part")
    config = task.config
    profile = PrepressProfile.model_validate_json(json.dumps(config["work_order"]))
    recipe = config["output_intent"]
    output = task.editable.parent
    indexed = embed_output_intent_icc(task.native_pdf, output / "print.pdf", icc.path, recipe["condition"],
                                    recipe["condition_id"], require_bleed=profile.min_bleed_mm > 0)
    if indexed["icc_sha256"] != icc.sha256:
        raise RevisionConflictError("Output ICC changed during variant production")
    drc = check_pdf(output / "print.pdf", profile)
    if not drc["passed"]:
        violations = [row["check_id"] for row in drc["checks"] if row["severity"] == "error" and not row["passed"]]
        raise VariantRejected("Print DRC: " + ", ".join(violations))
    _proof(output / "print.pdf", output / "screen-proof.png", config["proof_pixels"])
    links = []
    for field in ("links", "fonts"):
        if not isinstance(native.get(field), list) or any(not isinstance(value, str) for value in native[field]):
            raise VariantRejected(f"Invalid native {field} inventory")
    for path in sorted(set(native["links"])):
        token = DiskToken.capture(path)
        links.append({"filename": Path(path).name, "sha256": token.sha256, "bytes": token.size,
                      "distributed": False})
    _write_json(output / "links.json", {"links": links})
    _write_json(output / "fonts.json", {"fonts": [{"postscript_name": name, "redistributed": False,
                                                  "license_status": "verify_with_font_licensor"}
                                                 for name in sorted(set(native["fonts"]))]})
    return {"illustrator_version": native["illustrator_version"], "icc_sha256": icc.sha256,
            "artifacts": {name: DiskToken.capture(output / name).sha256 for name in FILES}}


def sample_memory():
    """Sample RSS for the worker and Illustrator processes in this Windows session."""
    if os.name != "nt":
        return {"worker_rss_bytes": None, "illustrator_rss_bytes": None, "illustrator_processes": 0}
    import ctypes
    from ctypes import wintypes

    import win32api
    import win32process
    from pywintypes import error as WindowsError

    class ProcessEntry(ctypes.Structure):
        _fields_ = [("size", wintypes.DWORD), ("usage", wintypes.DWORD), ("pid", wintypes.DWORD),
                    ("heap", ctypes.c_size_t), ("module", wintypes.DWORD), ("threads", wintypes.DWORD),
                    ("parent", wintypes.DWORD), ("priority", wintypes.LONG), ("flags", wintypes.DWORD),
                    ("name", wintypes.WCHAR * 260)]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateToolhelp32Snapshot.argtypes = (wintypes.DWORD, wintypes.DWORD)
    kernel.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel.ProcessIdToSessionId.argtypes = (wintypes.DWORD, ctypes.POINTER(wintypes.DWORD))
    session = wintypes.DWORD()
    workers = win32process.GetProcessMemoryInfo(win32api.GetCurrentProcess())["WorkingSetSize"]
    matches = []
    snapshot = kernel.CreateToolhelp32Snapshot(2, 0)
    if snapshot != ctypes.c_void_p(-1).value:
        try:
            entry = ProcessEntry(size=ctypes.sizeof(ProcessEntry))
            first, advance = kernel.Process32FirstW, kernel.Process32NextW
            for function in (first, advance):
                function.argtypes = (wintypes.HANDLE, ctypes.POINTER(ProcessEntry))
                function.restype = wintypes.BOOL
            if kernel.ProcessIdToSessionId(os.getpid(), ctypes.byref(session)) and first(snapshot, ctypes.byref(entry)):
                while True:
                    other = wintypes.DWORD()
                    if (entry.name.casefold() == "illustrator.exe"
                            and kernel.ProcessIdToSessionId(entry.pid, ctypes.byref(other))
                            and other.value == session.value):
                        try:
                            process = win32api.OpenProcess(0x1000, False, entry.pid)
                            try:
                                matches.append(win32process.GetProcessMemoryInfo(process)["WorkingSetSize"])
                            finally:
                                process.Close()
                        except WindowsError:
                            pass
                    if not advance(snapshot, ctypes.byref(entry)):
                        break
        finally:
            kernel.CloseHandle(snapshot)
    return {"worker_rss_bytes": workers, "illustrator_rss_bytes": sum(matches) if matches else None,
            "illustrator_processes": len(matches)}


def batch_report(ledger_path, operation_key):
    job, progress = BatchLedger.read_progress(ledger_path, operation_key)
    observed = job_report(job)
    return {"found": True, **observed, "batch": progress,
            "passed": bool(observed.get("output")) and not progress["failed"]}


def _archive(staging, rows):
    artifacts = {}
    version_info = {"pypdf": version("pypdf"), "pypdfium2": version("pypdfium2")}
    results = []
    for row in rows:
        if row["outcome"] == "produced":
            detail = row["detail"]
            for filename in FILES:
                relative = f"variants/{row['name']}/{filename}"
                token = DiskToken.capture(staging / relative)
                if token.sha256 != detail["artifacts"][filename] or Path(token.path) != staging / relative:
                    raise RevisionConflictError("A checkpointed artifact changed: " + relative)
                artifacts[relative] = {"illustrator": detail["illustrator_version"], **version_info}
            results.append({"variant_id": row["name"], "status": "produced", "icc_sha256": detail["icc_sha256"]})
        else:
            results.append({"variant_id": row["name"], "status": "failed", **row["detail"]})
    _write_json(staging / "batch-results.json", {"variants": results})
    artifacts["batch-results.json"] = {"batch_production": "1"}
    (staging / MANIFEST).unlink(missing_ok=True)
    manifest = write_handoff(staging / MANIFEST, staging, artifacts)
    archive = staging / "supplier.zip"
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=3) as bundle:
        for name in [MANIFEST, *artifacts]:
            bundle.write(staging / name, name)
    with zipfile.ZipFile(archive) as bundle:
        if json.loads(bundle.read(MANIFEST)) != manifest or len(bundle.infolist()) != len(artifacts) + 1:
            raise ValueError("The packaged inventory differs from the verified handoff manifest")
        for entry in manifest["artifacts"]:
            with bundle.open(entry["path"]) as artifact:
                if (bundle.getinfo(entry["path"]).file_size != entry["size"]
                        or hashlib.file_digest(artifact, "sha256").hexdigest() != entry["sha256"]):
                    raise RevisionConflictError("The supplier archive failed its artifact checksum")
    return archive


def run_batch(ledger_path, operation_key, produce, *, resume=False, host_lock=None,
              memory_sampler=sample_memory, cleanup_hook=gc.collect):
    ledger = BatchLedger(ledger_path)
    key = SCOPE, operation_key
    report = lambda: batch_report(ledger.path, operation_key)
    with ledger.runner(operation_key) as acquired:
        if not acquired:
            return report()
        previous = ledger.get(*key)
        if previous.state == JobState.NEEDS_RECONCILE and previous.reason == "publication pending":
            ledger.reconcile(*key)
        job = ledger.begin(operation_key, resume=resume)
        if job.state in (JobState.PUBLISHED, JobState.NEEDS_RECONCILE) or job.cancellation:
            return report()
        progress = ledger.progress(operation_key)
        config = progress["request"]
        final = destination_path(config["output_path"])
        if final.exists() or final.is_symlink():
            raise FileExistsError(final)
        source = DiskToken.capture(config["source_ai"])
        if source.sha256 != config["expected_revision"]:
            raise RevisionConflictError("Batch template SHA-256 differs from expected_revision")
        icc = DiskToken.capture(resolve_icc_profile(config["output_intent"]["icc_profile"]))
        if progress["staging"]:
            staging = Path(progress["staging"])
            if staging.resolve(strict=True) != staging or staging.parent != final.parent:
                raise RevisionConflictError("Batch staging is missing or moved")
        else:
            staging = Path(tempfile.mkdtemp(prefix=".illustrator-batch-", dir=final.parent))
            (staging / "variants").mkdir()
            ledger.set_staging(operation_key, staging)

        def sample(processed):
            before = memory_sampler()
            cleanup_hook()
            after = memory_sampler()
            limit = config["memory_limit_mib"]
            above = limit is not None and max((after[k] or 0 for k in ("worker_rss_bytes", "illustrator_rss_bytes"))) > limit * (1 << 20)
            ledger.sample(operation_key, {"processed": processed, "before_cleanup": before, "after_cleanup": after,
                                          "cleanup_invoked": True, "over_limit": above})
            return above

        if progress["samples"] and progress["samples"][-1]["over_limit"]:
            if sample(len(ledger.results(operation_key))):
                return report() | {"paused": "memory_high_water"}
        done = ledger.results(operation_key)
        for position in range(len(done), len(config["rows"])):
            if ledger.get(*key).cancellation:
                return report()
            row = config["rows"][position]
            name = row[config["name_column"]]
            attempt = Path(tempfile.mkdtemp(prefix=".variant-", dir=staging))
            retain = False
            try:
                bindings, dataset, links = _variant_inputs(row, config)
                folder = attempt / "package"
                folder.mkdir()
                task = VariantTask(Path(source.path), attempt / "draft.ai", folder / "editable.ai",
                                   attempt / "native.pdf", bindings, dataset, config)
                shutil.copyfile(source.path, task.draft)
                if DiskToken.capture(task.draft).sha256 != source.sha256:
                    raise RevisionConflictError("The batch template changed while making a private copy")
                with host_lock if host_lock is not None else nullcontext():
                    if not ledger.enter_host(operation_key):
                        return report()
                    try:
                        native = produce(task)
                    except HostOutcomeUnknown as error:
                        retain = True
                        ledger.mark_needs_reconcile(*key, f"{error}; private files: {attempt}")
                        return report()
                    except Exception:
                        ledger.leave_host(operation_key)
                        raise
                    ledger.leave_host(operation_key)
                if any(DiskToken.capture(token.path) != token for token in links):
                    raise RevisionConflictError("A variant image changed during native execution")
                detail = _finish_variant(task, native, icc)
                target = staging / "variants" / name
                if target.exists() or target.is_symlink():
                    # An interrupted checkpoint can leave a complete private directory.
                    # Keep it aside until this run publishes and cleans its staging.
                    target.rename(attempt / "interrupted-checkpoint")
                folder.rename(target)
                ledger.record(operation_key, position, name, "produced", detail)
            except (ValueError, OSError, RuntimeError, PdfReadError, pdfium.PdfiumError) as error:
                if isinstance(error, (InvalidTransitionError, HostOutcomeUnknown)):
                    raise
                ledger.record(operation_key, position, name, "failed", {"error": str(error)[:2048]})
            finally:
                if not retain:
                    shutil.rmtree(attempt)
            processed = position + 1
            if processed % config["sample_every"] == 0 or processed == len(config["rows"]):
                if sample(processed):
                    return report() | {"paused": "memory_high_water"}

        if ledger.get(*key).cancellation:
            return report()
        if DiskToken.capture(source.path) != source or DiskToken.capture(icc.path) != icc:
            raise RevisionConflictError("The template or output ICC changed before publication")
        try:
            if ledger.get(*key).state == JobState.APPLYING:
                archive = _archive(staging, ledger.results(operation_key))
                read_handoff(staging / MANIFEST, staging)
                ledger.stage(*key, archive, final)
            if ledger.get(*key).state == JobState.STAGED:
                ledger.mark_verified(*key)
            ledger.publish(*key)
        except InvalidTransitionError:
            if not ledger.get(*key).cancellation:
                raise
            return report()
        result = report()
        try:
            shutil.rmtree(staging)
        except OSError as error:
            result["cleanup_warning"] = str(error)
        return result


def submit_batch(raw_request, ledger_path, produce, *, queue_only=False, **options):
    config = prepare_batch(raw_request)
    ledger_path = Path(ledger_path)
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    ledger = BatchLedger(ledger_path)
    operation_key = config["operation_key"]
    ledger.enqueue(operation_key, config)
    if queue_only:
        return batch_report(ledger_path, operation_key)
    return run_batch(ledger_path, operation_key, produce, **options)
