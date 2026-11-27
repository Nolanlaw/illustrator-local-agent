"""Complete an existing PDF/X-4 export with a real, independently checked ICC."""

from __future__ import annotations

import os
from pathlib import Path

from pypdf import PdfReader, PdfWriter
from pypdf.generic import ArrayObject, DecodedStreamObject, DictionaryObject, NameObject, NumberObject, TextStringObject

from core.session import DiskToken, RevisionConflictError, create_staging_file, destination_path, publish_atomic
from verify.icc_profile import inspect_icc
from verify.pdfx_checker import check_pdfx


def resolve_icc_profile(name_or_path: str | Path) -> Path:
    """Look up an explicit local file or an installed Windows profile basename."""
    profile = Path(name_or_path)
    if profile.is_file():
        return profile.resolve(strict=True)
    if profile.name == str(profile):
        colors = Path(os.environ.get("SystemRoot", "C:/Windows")) / "System32/spool/drivers/color"
        names = (profile,) if profile.suffix else (profile.with_suffix(".icc"), profile.with_suffix(".icm"))
        for name in names:
            candidate = colors / name
            if candidate.is_file():
                return candidate.resolve(strict=True)
    raise FileNotFoundError(f"ICC profile not found: {name_or_path}")


def embed_output_intent_icc(source_pdf, output_pdf, icc_path, condition, condition_id,
                            registry_name="http://www.color.org", *, require_bleed=False) -> dict:
    """Clone the source PDF, verify the staging file and publish without overwrite.

    The source must already declare PDF/X-4. This does not recolor artwork or
    synthesize a conformance declaration.
    """
    if any(not isinstance(value, str) or not value.strip()
           for value in (condition, condition_id, registry_name)):
        raise ValueError("Output condition, identifier and registry must be nonempty strings")
    source = DiskToken.capture(source_pdf)
    output = destination_path(output_pdf)
    if output.exists() or output.is_symlink():
        raise FileExistsError(output)
    path = resolve_icc_profile(icc_path)
    data = path.read_bytes()
    profile = inspect_icc(data)
    if not profile["header_and_tag_table_valid"] or profile["profile_class"] not in ("prtr", "mntr"):
        raise ValueError(f"Invalid or unsupported output ICC profile: {path.name}")

    staged = create_staging_file(output)
    try:
        with PdfReader(source.path) as reader:
            if reader.is_encrypted:
                raise ValueError("An encrypted PDF cannot be completed as PDF/X-4")
            writer = PdfWriter(clone_from=reader, keep_initial_header=True)
            stream = DecodedStreamObject()
            stream.set_data(data)
            compressed = stream.flate_encode()
            compressed[NameObject("/N")] = NumberObject(profile["channels"])
            intent = DictionaryObject({
                NameObject("/Type"): NameObject("/OutputIntent"),
                NameObject("/S"): NameObject("/GTS_PDFX"),
                NameObject("/OutputCondition"): TextStringObject(condition),
                NameObject("/OutputConditionIdentifier"): TextStringObject(condition_id),
                NameObject("/RegistryName"): TextStringObject(registry_name),
                NameObject("/DestOutputProfile"): writer._add_object(compressed),
            })
            intents = writer.root_object.get("/OutputIntents", ArrayObject()).get_object()
            if not isinstance(intents, ArrayObject):
                raise ValueError("The source has a malformed OutputIntents array")
            others = [entry for entry in intents if entry.get_object().get("/S") != "/GTS_PDFX"]
            writer.root_object[NameObject("/OutputIntents")] = ArrayObject([*others, writer._add_object(intent)])
            with staged.open("wb") as handle:
                writer.write(handle)
                handle.flush()
                os.fsync(handle.fileno())
        if DiskToken.capture(source.path) != source:
            raise RevisionConflictError("the source PDF changed during ICC embedding")
        candidate = DiskToken.capture(staged)
        receipt = check_pdfx(staged, require_bleed=require_bleed, use_pdfium=True)
        if not receipt["passed"]:
            failures = ", ".join(check["id"] for check in receipt["assertions"] if not check["passed"])
            raise ValueError(f"The candidate failed PDF/X-4 structure checks: {failures}")
        if receipt["output_intents"][0]["icc"]["sha256"] != profile["sha256"]:
            raise ValueError("The decoded ICC stream differs from the source ICC")
        published = publish_atomic(candidate, output)
    finally:
        staged.unlink(missing_ok=True)
    return {"output_pdf": published.path, "pdf_sha256": published.sha256,
            "icc_sha256": profile["sha256"], "icc_channels": profile["channels"], "verification": receipt}
