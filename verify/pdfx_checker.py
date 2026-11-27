"""Inspect selected PDF/X-4 structures independently of Illustrator."""

from __future__ import annotations

import hashlib
import math
from pathlib import Path
from xml.etree import ElementTree

from pypdf import PdfReader
from pypdf.errors import PyPdfError
from pypdf.generic import ArrayObject, ContentStream, DictionaryObject, IndirectObject, StreamObject


PDFX_NAMESPACE = "{http://www.npes.org/pdfx/ns/id/}"
FONT_FILES = ("/FontFile", "/FontFile2", "/FontFile3")
COLOR_OPERATORS = {
    b"g": "/DeviceGray", b"G": "/DeviceGray", b"rg": "/DeviceRGB", b"RG": "/DeviceRGB",
    b"k": "/DeviceCMYK", b"K": "/DeviceCMYK",
}


def _resolve(value):
    return value.get_object() if isinstance(value, IndirectObject) else value


def _dictionary(value):
    resolved = _resolve(value)
    return resolved if isinstance(resolved, DictionaryObject) else {}


def _declarations(reader: PdfReader) -> dict:
    slug = "/GTS_PDFX"
    info = reader.metadata or {}
    metadata = _resolve(reader.root_object.get("/Metadata"))
    declarations = {}
    xmp = ElementTree.fromstring(metadata.get_data()) if isinstance(metadata, StreamObject) else None
    for field in ("Version", "Conformance"):
        key = "GTS_PDFX" + field
        tag = PDFX_NAMESPACE + key
        values = set()
        if xmp is not None:
            for element in xmp.iter():
                if element.tag == tag and element.text:
                    values.add(element.text.strip())
                if tag in element.attrib:
                    values.add(element.attrib[tag].strip())
        legacy = info.get(slug + field)
        declarations[key] = {"info": str(legacy).strip() if legacy is not None else None, "xmp": sorted(values)}
    return declarations


def _icc_profile(value):
    stream = _resolve(value)
    if not isinstance(stream, StreamObject):
        return None
    data = stream.get_data()
    tag_count = int.from_bytes(data[128:132], "big")
    table_end = 132 + 12 * tag_count
    valid = (len(data) >= table_end and tag_count > 0 and data[36:40] == b"acsp"
             and int.from_bytes(data[:4], "big") == len(data))
    if valid:
        for index in range(132, table_end, 12):
            offset = int.from_bytes(data[index + 4:index + 8], "big")
            size = int.from_bytes(data[index + 8:index + 12], "big")
            if offset < table_end or not size or offset + size > len(data):
                valid = False
                break
    return {"bytes": len(data), "sha256": hashlib.sha256(data).hexdigest(),
            "color_space": data[16:20].decode("ascii", "replace").strip(), "header_and_tag_table_valid": valid}


def _box(page, key):
    raw = _resolve(page.get(key))
    if not isinstance(raw, ArrayObject) or len(raw) != 4:
        return None
    try:
        box = [float(_resolve(value)) for value in raw]
    except (TypeError, ValueError):
        return None
    return box if all(math.isfinite(value) for value in box) and box[0] < box[2] and box[1] < box[3] else None


def _contains(outer, inner):
    return (outer is not None and inner is not None
            and outer[0] <= inner[0] and outer[1] <= inner[1] and outer[2] >= inner[2] and outer[3] >= inner[3])


def _embedded(font):
    subtype = font.get("/Subtype")
    if subtype == "/Type3":
        glyphs = _dictionary(font.get("/CharProcs"))
        return bool(glyphs) and all(isinstance(_resolve(glyph), StreamObject) for glyph in glyphs.values())
    if subtype == "/Type0":
        descendants = _resolve(font.get("/DescendantFonts"))
        return bool(descendants) and isinstance(descendants, ArrayObject) and all(
            child.get("/Subtype") in ("/CIDFontType0", "/CIDFontType2") and _embedded(child)
            for child in map(_dictionary, descendants)
        )
    descriptor = _dictionary(font.get("/FontDescriptor"))
    return any(isinstance(stream, StreamObject) and bool(stream.get_data())
               for key in FONT_FILES if (stream := _resolve(descriptor.get(key))) is not None)


def _resources(page, reader):
    fonts, colors, seen = [], set(), set()

    def color(spec):
        spec = _resolve(spec)
        if isinstance(spec, ArrayObject) and spec:
            spec = _resolve(spec[0])
        if isinstance(spec, str):
            colors.add(str(spec).lstrip("/"))

    def visit(container, contents, label, inherited=None):
        identity = getattr(container, "indirect_reference", None)
        key = (identity.idnum, identity.generation) if identity else id(container)
        if key in seen:
            return
        seen.add(key)
        resources = _dictionary(container.get("/Resources")) or inherited or {}
        spaces = _dictionary(resources.get("/ColorSpace"))
        color(_dictionary(container.get("/Group")).get("/CS"))
        for entry in spaces.values():
            color(entry)
        for name, item in _dictionary(resources.get("/Font")).items():
            font = _dictionary(item)
            fonts.append({"resource": f"{label}{name}", "base_font": str(font.get("/BaseFont", "")),
                          "subtype": str(font.get("/Subtype", "")), "embedded": _embedded(font)})
        for name, raw in _dictionary(resources.get("/XObject")).items():
            item = _dictionary(raw)
            if item.get("/Subtype") == "/Form" and isinstance(item, StreamObject):
                visit(item, ContentStream(item, reader), f"{label}{name}", resources)
            elif item.get("/Subtype") == "/Image":
                space = item.get("/ColorSpace")
                color(spaces.get(space, space) if isinstance(space, str) else space)
        for name, raw in _dictionary(resources.get("/Pattern")).items():
            pattern = _resolve(raw)
            if isinstance(pattern, StreamObject):
                visit(pattern, ContentStream(pattern, reader), f"{label}{name}", resources)
            color(_dictionary(_dictionary(pattern).get("/Shading")).get("/ColorSpace"))
        for raw in _dictionary(resources.get("/Shading")).values():
            color(_dictionary(raw).get("/ColorSpace"))
        if contents is not None:
            for operands, operator in contents.operations:
                if operator in COLOR_OPERATORS:
                    color(spaces.get(COLOR_OPERATORS[operator], COLOR_OPERATORS[operator]))
                elif operator in (b"cs", b"CS") and operands:
                    color(spaces.get(operands[0], operands[0]))
                elif operator == b"INLINE IMAGE":
                    space = operands["settings"].get("/CS", operands["settings"].get("/ColorSpace"))
                    if isinstance(space, str):
                        space = {"/G": "/DeviceGray", "/RGB": "/DeviceRGB", "/CMYK": "/DeviceCMYK"}.get(space, space)
                        space = spaces.get(space, space)
                    color(space)

    visit(page, page.get_contents(), "page")
    return {"fonts": fonts, "color_spaces": sorted(colors)}


def check_pdfx(path: str | Path, *, require_bleed: bool = True, use_pdfium: bool = False) -> dict:
    """Return PDF/X-4 structural assertions and observations for a saved PDF.

    require_bleed enforces the P0 print recipe's explicit bleed-box policy.
    """
    assertions = []

    def check(name, passed, observed=None):
        assertions.append({"id": name, "passed": bool(passed), "observed": observed})

    pages, intents = [], []
    try:
        with PdfReader(path) as reader:
            check("pdf.unencrypted", not reader.is_encrypted)
            fields = _declarations(reader)
            version, conformance = fields["GTS_PDFXVersion"], fields["GTS_PDFXConformance"]
            check("GTS_PDFXVersion", version["xmp"] == ["PDF/X-4"] and version["info"] in (None, "PDF/X-4"), version)
            check("GTS_PDFXConformance", conformance["xmp"] in ([], ["PDF/X-4"])
                  and conformance["info"] in (None, "PDF/X-4"), conformance)

            raw_intents = _resolve(reader.root_object.get("/OutputIntents"))
            if isinstance(raw_intents, ArrayObject):
                for obj in raw_intents:
                    intent = _dictionary(obj)
                    if intent.get("/S") == "/GTS_PDFX":
                        intents.append({"condition": str(intent.get("/OutputCondition", "")),
                                        "condition_id": str(intent.get("/OutputConditionIdentifier", "")),
                                        "icc": _icc_profile(intent.get("/DestOutputProfile"))})
            check("OutputIntents.GTS_PDFX", len(intents) == 1, len(intents))
            check("OutputIntents.embedded_icc", bool(intents) and all(
                intent["icc"] and intent["icc"]["header_and_tag_table_valid"] for intent in intents
            ), [intent["icc"] for intent in intents])

            check("pdf.pages", len(reader.pages) > 0, len(reader.pages))
            for number, page in enumerate(reader.pages, 1):
                media, trim, bleed = (_box(page, key) for key in ("/MediaBox", "/TrimBox", "/BleedBox"))
                prefix = f"page.{number}"
                check(f"{prefix}.MediaBox", media is not None, media)
                check(f"{prefix}.TrimBox", _contains(media, trim), trim)
                check(f"{prefix}.BleedBox", (not require_bleed and "/BleedBox" not in page)
                      or (_contains(media, bleed) and _contains(bleed, trim)), bleed)
                resources = _resources(page, reader)
                check(f"{prefix}.fonts_embedded", all(font["embedded"] for font in resources["fonts"]),
                      resources["fonts"])
                pages.append({"number": number, "media_box": media, "trim_box": trim, "bleed_box": bleed, **resources})
    except (PyPdfError, ElementTree.ParseError, OSError, ValueError, TypeError, KeyError, IndexError) as error:
        check("pdf.readable", False, f"{type(error).__name__}: {error}")
    else:
        check("pdf.readable", True)

    if use_pdfium:
        try:
            import pypdfium2

            with pypdfium2.PdfDocument(path) as document:
                check("pdfium.page_count", len(pages) > 0 and len(document) == len(pages), len(document))
        except Exception as error:
            check("pdfium.page_count", False, f"{type(error).__name__}: {error}")

    return {"passed": all(assertion["passed"] for assertion in assertions), "assertions": assertions,
            "output_intents": intents, "pages": pages}
