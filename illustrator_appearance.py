"""Edit a verified Illustrator 30 native appearance definition on a private AI copy."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

import pymupdf
from mcp.server.mcpserver.exceptions import ToolError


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


def _native_program(document):
    hits = [xref for xref in range(1, document.xref_length())
            if not document.xref_is_stream(xref) and "AIPrivateData1" in document.xref_get_keys(xref)]
    if len(hits) != 1:
        raise ToolError("This AI must have one Illustrator editing stream")
    xref = hits[0]
    version = tuple(document.xref_get_key(xref, key)[1] for key in ("ContainerVersion", "CreatorVersion"))
    if version != ("12", "30"):
        raise ToolError("Use Illustrator 30 to resave this PDF-compatible AI")
    count = int(document.xref_get_key(xref, "NumBlock")[1])
    if not 1 <= count <= 4096:
        raise ToolError("Unrecognized or oversized Illustrator edit stream")
    refs = [int(document.xref_get_key(xref, f"AIPrivateData{i}")[1].split()[0]) for i in range(1, count + 1)]
    chunks = [document.xref_stream(child) for child in refs]
    if not chunks[0].startswith(b"%!PS-Adobe") or any(len(chunk) != 65536 for chunk in chunks[:-1]):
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
    with pymupdf.open(path) as document:
        _, program = _native_program(document)
    return _report(_select_style(program, marker)[2])


def patch_appearance(source: Path, candidate: Path, marker: str, style: str, edits, revision: str | None) -> dict:
    with pymupdf.open(source) as document:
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
        if changed == body:
            raise ToolError("The requested properties already have these values")
        name = b"(" + style.encode("ascii") + b")"
        new_definition = b"/KnownStyle :\r\n" + name + b" /Name ,\r\n" + changed
        if program.count(END_STYLES) != 1 or program.count(END_STYLE_LIST) != 1 or name in program:
            raise ToolError("Could not add a private appearance definition")
        start, end = ref.span("style")
        program = program[:start] + name + program[end:]
        program = program.replace(END_STYLES, new_definition + END_STYLES)
        program = program.replace(END_STYLE_LIST, name + b"\r\n" + END_STYLE_LIST)
        for i, xref in enumerate(refs):
            document.update_stream(xref, program[i*65536:None if i == len(refs)-1 else (i+1)*65536], compress=False)
        document.save(candidate, garbage=0)
    return {"before": before, "expected": _report(changed)}
