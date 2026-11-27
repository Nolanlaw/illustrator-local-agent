"""Edit a verified Illustrator 30 native appearance definition on a private AI copy."""

from __future__ import annotations

import hashlib
import re
from contextlib import contextmanager
from pathlib import Path

from mcp.server.mcpserver.exceptions import ToolError
from pypdf import PdfReader, PdfWriter
from pypdf.errors import PyPdfError
from pypdf.generic import DecodedStreamObject, DictionaryObject, IndirectObject, StreamObject


BLOCK_SIZE = 65536
END_STYLES = b"%AI9_EndArtStyles"
END_STYLE_LIST = b"%AI9_EndArtStyleList"
PS_NAME = rb"\((?:[^\\(\)\r\n]|\\.)*\)"
NUMBER = rb"[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?"
STYLE = re.compile(rb"^/KnownStyle :\r?\n(?P<name>" + PS_NAME + rb") /Name ,\r?\n", re.M)
FILTER = re.compile(rb"^/(?P<kind>Basic|Compound)Filter :\r?\n\((?P<name>[^\r\n]+)\) \d+ \d+ /Filter ,\r?\n", re.M)
VISIBLE = re.compile(rb"^([01]) /Visible ,", re.M)
WIDTH = re.compile(rb"(?<!\S)(" + NUMBER + rb") w(?=\s)")
RADIUS = re.compile(rb"^(" + NUMBER + rb") /Real \(radius\) ,", re.M)
OPACITY = re.compile(rb"(?<!\S)\d+ (" + NUMBER + rb") \d+ \d+ \d+ Xy(?=\s)")


@contextmanager
def _pdf_operation():
    try:
        yield
    except (PyPdfError, OSError, ValueError, TypeError, KeyError, IndexError) as error:
        raise ToolError(f"Could not read or write the PDF-compatible AI: {error}") from error


def _native_program(document: PdfReader):
    if document.is_encrypted:
        raise ToolError("An encrypted PDF-compatible AI is not supported")
    xrefs = {(number, generation) for generation, entries in document.xref.items()
             for number in entries if number and not document.xref_free_entry.get(generation, {}).get(number)}
    xrefs.update((number, 0) for number in document.xref_objStm)
    hits = []
    for number, generation in sorted(xrefs):
        obj = document.get_object(IndirectObject(number, generation, document))
        if isinstance(obj, DictionaryObject) and not isinstance(obj, StreamObject) and "/AIPrivateData1" in obj:
            hits.append(obj)
    if len(hits) != 1:
        raise ToolError("This AI must have one Illustrator editing stream")
    private = hits[0]
    version = tuple(str(private[key]) if key in private else None
                    for key in ("/ContainerVersion", "/CreatorVersion"))
    if version != ("12", "30"):
        raise ToolError("Use Illustrator 30 to resave this PDF-compatible AI")
    count = str(private["/NumBlock"]) if "/NumBlock" in private else ""
    if not re.fullmatch(r"[0-9]{1,4}", count) or not 1 <= int(count) <= 4096:
        raise ToolError("Unrecognized or oversized Illustrator edit stream")

    refs, chunks = [], []
    seen = set()
    for index in range(1, int(count) + 1):
        key = f"/AIPrivateData{index}"
        ref = private.get(key)
        if not isinstance(ref, IndirectObject):
            raise ToolError(f"Missing or invalid Illustrator editing stream {key}")
        identity = (ref.idnum, ref.generation)
        stream = ref.get_object()
        if identity in seen or not isinstance(stream, StreamObject):
            raise ToolError(f"Missing, invalid or repeated Illustrator editing stream {key}")
        if not isinstance(stream, DecodedStreamObject) or "/Filter" in stream:
            raise ToolError(f"Illustrator editing stream {key} must be uncompressed")
        seen.add(identity)
        refs.append(ref)
        chunks.append(stream.get_data())
    if not chunks[0].startswith(b"%!PS-Adobe") or any(len(chunk) != BLOCK_SIZE for chunk in chunks[:-1]):
        raise ToolError("Illustrator did not write the expected uncompressed editing stream")
    return refs, b"".join(chunks)


def _select_style(program, marker):
    block = re.compile(
        rb"%_/XMLUID : \(" + re.escape(marker.encode("ascii")) + rb"\) ; \(AI10_ArtUID\) ,\r?\n"
        rb"(?:%_[^\r\n]*\r?\n){1,200}1 (?P<style>" + PS_NAME + rb") XW"
    )
    refs = list(block.finditer(program))
    if len(refs) != 1:
        raise ToolError("The named object has no unambiguous compound appearance reference")
    ref = refs[0]
    start, end = program.find(b"%AI9_BeginArtStyles"), program.find(END_STYLES)
    if start < 0 or end <= start:
        raise ToolError("Illustrator appearance table was not found")
    definitions = list(STYLE.finditer(program, start, end))
    matches = [(match, definitions[i+1].start() if i+1 < len(definitions) else end)
               for i, match in enumerate(definitions) if match["name"] == ref["style"]]
    if len(matches) != 1:
        raise ToolError("The object references a missing or ambiguous appearance")
    entry, style_end = matches[0]
    return ref, entry, program[entry.end():style_end]


def _color_pattern(kind):
    operator = b"K" if kind == "stroke" else b"k"
    components = rb" ".join([b"(" + NUMBER + b")"] * 4)
    return re.compile(rb"(?<!\S)" + components + rb" " + operator + rb"(?=\s)")


def _one(pattern, body):
    matches = list(pattern.finditer(body))
    return matches[0] if len(matches) == 1 else None


def _layers(body):
    records = []
    filters = list(FILTER.finditer(body))
    for i, node in enumerate(filters):
        if node["kind"] != b"Basic" or node["name"] == b"Conduit Filter":
            continue
        end = filters[i+1].start() if i+1 < len(filters) else len(body)
        location = node.end(), end
        options = body[slice(*location)]
        name = node["name"].decode("utf-8", "replace")
        kind = {"Stroke Style Filter": "stroke", "Fill Style Filter": "fill",
                "Blend Style Filter": "opacity"}.get(name, "effect")
        row = {"index": len(records) + 1, "kind": kind, "name": name}
        editable = {}
        checks = {"visible": VISIBLE}
        if kind == "stroke":
            checks["width_pt"] = WIDTH
        if kind in {"stroke", "fill"}:
            checks["cmyk"] = _color_pattern(kind)
        if kind == "opacity":
            checks["opacity"] = OPACITY
        if name == "Adobe Round Corners":
            checks["radius_pt"] = RADIUS
        for key, pattern in checks.items():
            match = _one(pattern, options)
            if match is None:
                continue
            if key == "cmyk":
                row[key] = [float(value) for value in match.groups()]
                span = match.start(1), match.end(4)
            else:
                row[key] = match[1] == b"1" if key == "visible" else float(match[1])
                span = match.span(1)
            # Visibility of the compositing record itself is not a paint-row
            # control, and third-party filter toggles need plugin validation.
            if key != "visible" or kind in {"stroke", "fill"} or name == "Adobe Round Corners":
                editable[key] = tuple(offset + location[0] for offset in span)
        row["editable"] = list(editable)
        records.append((row, editable))
    if not records:
        raise ToolError("This object does not have a supported layered appearance")
    return records


def _report(body):
    return {"revision": hashlib.sha256(body).hexdigest(), "layers": [record for record, _ in _layers(body)]}


def inspect_appearance(path: Path, marker: str) -> dict:
    with _pdf_operation(), PdfReader(path) as document:
        _, program = _native_program(document)
    return _report(_select_style(program, marker)[2])


def patch_appearance(source: Path, candidate: Path, marker: str, style: str, edits, revision: str | None) -> dict:
    with _pdf_operation(), PdfReader(source) as document:
        refs, program = _native_program(document)
        ref, _, body = _select_style(program, marker)
        before = _report(body)
        if revision is not None and before["revision"] != revision:
            raise ToolError("Appearance changed; inspect it again before editing")
        rows = _layers(body)
        changes = {}
        for edit in edits:
            if not 1 <= edit.layer_index <= len(rows):
                raise ToolError(f"Appearance layer must be between 1 and {len(rows)}")
            row, editable = rows[edit.layer_index - 1]
            for key, value in edit.model_dump(exclude_none=True, exclude={"layer_index"}).items():
                if key not in editable:
                    if key == "cmyk" and row["kind"] in {"stroke", "fill"}:
                        raise ToolError(f"Cannot edit color on layer {edit.layer_index} ({row['name']}): "
                                        "only a single native CMYK K/k color is supported")
                    raise ToolError(f"Cannot edit {key} on layer {edit.layer_index} ({row['name']})")
                start, end = editable[key]
                if (start, end) in changes:
                    raise ToolError(f"Duplicate edit for {key} on layer {edit.layer_index}")
                if isinstance(value, bool):
                    encoded = b"1" if value else b"0"
                else:
                    values = value if isinstance(value, (list, tuple)) else [value]
                    encoded = " ".join(f"{number:.6f}".rstrip("0").rstrip(".") or "0" for number in values).encode("ascii")
                changes[start, end] = encoded
        changed = body
        for (start, end), replacement in sorted(changes.items(), reverse=True):
            changed = changed[:start] + replacement + changed[end:]
        expected = _report(changed)
        if expected["layers"] == before["layers"]:
            raise ToolError("The requested properties already have these values")
        name = b"(" + style.encode("ascii") + b")"
        new_definition = b"/KnownStyle :\r\n" + name + b" /Name ,\r\n" + changed
        if program.count(END_STYLES) != 1 or program.count(END_STYLE_LIST) != 1 or name in program:
            raise ToolError("Could not add a private appearance definition")
        start, end = ref.span("style")
        program = program[:start] + name + program[end:]
        program = program.replace(END_STYLES, new_definition + END_STYLES)
        program = program.replace(END_STYLE_LIST, name + b"\r\n" + END_STYLE_LIST)
        # The full clone keeps Illustrator's opaque objects even when they are
        # outside the PDF page tree, and writes a conventional cross-reference table.
        writer = PdfWriter(document, full=True)
        for index, ref in enumerate(refs):
            stream = writer.get_object(ref.idnum)
            if ref.generation != 0 or not isinstance(stream, DecodedStreamObject):
                raise ToolError("Could not preserve an uncompressed Illustrator editing stream")
            end = None if index == len(refs) - 1 else (index + 1) * BLOCK_SIZE
            stream.set_data(program[index * BLOCK_SIZE:end])

        created = False
        try:
            with candidate.open("xb") as output:
                created = True
                writer.write(output)
            with PdfReader(candidate) as saved:
                _, readback = _native_program(saved)
            if readback != program or _report(_select_style(readback, marker)[2]) != expected:
                raise ToolError("Candidate readback changed the Illustrator editing stream")
        except Exception:
            if created:
                candidate.unlink(missing_ok=True)
            raise
    return {"before": before, "expected": expected}
