"""Conservative SVG normalization and evidence from supplier-returned PDFs."""

from __future__ import annotations

import os
import re
import unicodedata
from collections import Counter
from decimal import Decimal, localcontext
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit

from lxml import etree
from pypdf import PdfReader

from core.session import DiskToken, RevisionConflictError, create_staging_file, destination_path, publish_atomic
from verify.pdf_content import PROCESS_INKS, scan_page
from verify.pdfx_checker import _dictionary, _resolve

SVG = "{http://www.w3.org/2000/svg}"
XLINK = "{http://www.w3.org/1999/xlink}"
XML_BASE = "{http://www.w3.org/XML/1998/namespace}base"
ABSOLUTE_LENGTH = re.compile(r"([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)(px|pt|pc|mm|cm|in|Q)?\Z")
CLIP_REF = re.compile(r"url\(\s*#([^\s)'\"(]+)\s*\)\Z")
ABSOLUTE_TO_PT = {
    "px": (72, 96), "pt": (1, 1), "pc": (12, 1), "mm": (720, 254),
    "cm": (7200, 254), "in": (72, 1), "Q": (180, 254),
}
LENGTH_ATTRIBUTES = frozenset({
    "x", "y", "x1", "y1", "x2", "y2", "cx", "cy", "r", "rx", "ry",
    "width", "height", "stroke-width", "stroke-dashoffset", "font-size", "textLength",
})
PAINT_ATTRIBUTES = frozenset({"fill", "stroke", "stop-color", "flood-color", "lighting-color"})
ANIMATION = frozenset(SVG + name for name in ("animate", "animateMotion", "animateTransform", "set"))
KEEP_SCOPED = ANIMATION | {SVG + name for name in ("title", "desc", "metadata")}


def _absolute_points(text, unit, *, root_dimension=False):
    match = ABSOLUTE_LENGTH.fullmatch(text.strip())
    if match is None:
        return text
    value, source_unit = match.groups()
    if source_unit is None and not root_dimension:
        return text  # Unitless geometry is already in SVG user units.
    value = Decimal(value)
    if value and abs(value.adjusted()) > 30:
        raise ValueError("SVG length is outside the supported numeric range")
    numerator, denominator = ABSOLUTE_TO_PT[source_unit or "px"]
    with localcontext() as context:
        context.prec = 24
        converted = value * numerator / denominator
        if unit == "mm":
            converted = converted * 254 / 720
        number = format(converted, "f")
    return (number.rstrip("0").rstrip(".") if "." in number else number) + unit


def _flatten(group):
    parent = group.getparent()
    at = parent.index(group)
    for child in list(group):
        parent.insert(at, child)
        at += 1
    parent.remove(group)


def _rebase_image_link(value, source_dir, output_dir):
    if value.startswith(("#", "data:")):
        return value
    uri = urlsplit(value)
    if uri.scheme or uri.netloc or uri.path.startswith("/"):
        return value
    if not uri.path or "\\" in uri.path:
        raise ValueError("Use an SVG URI for a relative image link")
    relative = Path(unquote(uri.path))
    if relative.is_absolute() or relative.drive:
        raise ValueError("Invalid relative SVG image URI")
    path = quote(Path(os.path.relpath(source_dir / relative, output_dir)).as_posix(), safe="/")
    return uri._replace(path=path).geturl()


def clean_svg(source_svg, output_svg=None, *, unit="pt", max_report_items=100):
    """Inspect or publish cleaned XML while preserving editable text, IDs and layers."""
    if unit not in ("pt", "mm") or not 1 <= max_report_items <= 250:
        raise ValueError("Choose pt or mm and a report limit of 1–250")
    source = DiskToken.capture(source_svg)
    path = Path(source.path)
    if path.suffix.lower() != ".svg" or source.size > 32 * 1024 * 1024:
        raise ValueError("Provide a local .svg file up to 32 MiB")
    destination = destination_path(output_svg) if output_svg is not None else None
    if destination is not None and (destination.suffix.lower() != ".svg" or
                                    destination == path or destination.exists() or destination.is_symlink()):
        raise ValueError("Choose a new .svg output path")

    parser = etree.XMLParser(load_dtd=False, no_network=True, resolve_entities=False, huge_tree=False)
    tree = etree.parse(str(path), parser)
    root = tree.getroot()
    if tree.docinfo.doctype or root.tag != SVG + "svg" or tree.xpath("//processing-instruction('xml-stylesheet')"):
        raise ValueError("Provide an SVG with inline content and without a DTD")
    nodes = [element for element in root.iter() if isinstance(element.tag, str)]
    forbidden = {SVG + "script", SVG + "foreignObject"}
    if any(element.tag in forbidden or any(etree.QName(key).localname.lower().startswith("on")
                                           for key in element.attrib) for element in nodes):
        raise ValueError("SVG script, event handlers and foreign content are unsupported")

    stylesheets = any(node.tag == SVG + "style" for node in nodes)
    animation = any(node.tag in ANIMATION for node in nodes)
    clip_ids = Counter(node.get("id") for node in nodes if node.get("id"))
    user_space_clips = {node.get("id") for node in nodes if node.tag == SVG + "clipPath"
                        and node.get("clipPathUnits", "userSpaceOnUse") == "userSpaceOnUse"
                        and clip_ids[node.get("id")] == 1}
    groups = clip_groups = converted = relinked = 0
    paints = Counter()
    text_nodes, layers = [], []
    moving = destination is not None and destination.parent != path.parent
    for node in nodes:
        if moving and (XML_BASE in node.attrib or stylesheets or any(
            not link.strip(" \t'\"").startswith("#")
            for value in node.attrib.values() for link in re.findall(r"url\(([^)]*)\)", value, flags=re.I)
        )):
            raise ValueError("Keep the cleaned SVG next to its source when CSS or xml:base controls relative URLs")
        for attribute, original in list(node.attrib.items()):
            if attribute in LENGTH_ATTRIBUTES and node.tag.startswith(SVG) and not stylesheets and not animation:
                value = _absolute_points(original, unit, root_dimension=node is root and attribute in {"width", "height"})
                if value != original:
                    node.set(attribute, value)
                    converted += 1
            if attribute in PAINT_ATTRIBUTES and not original.strip().lower().startswith("url("):
                paints[original.strip()] += 1
            if attribute in ("href", XLINK + "href"):
                if original.strip().lower().startswith(("javascript:", "vbscript:")):
                    raise ValueError("Scripted SVG links are unsupported")
                if moving and not original.startswith(("#", "data:")):
                    value = _rebase_image_link(original, path.parent, destination.parent)
                    if value != original:
                        node.set(attribute, value)
                        relinked += 1
        for css_name, css_value in re.findall(r"(?:^|;)\s*([\w-]+)\s*:\s*([^;]+)", node.get("style", "")):
            if css_name.lower() in PAINT_ATTRIBUTES and not css_value.strip().lower().startswith("url("):
                paints[css_value.strip()] += 1
        if node.tag == SVG + "text":
            text_nodes.append({"id": node.get("id"), "text": "".join(node.itertext())[:512]})
        if node.tag == SVG + "g":
            label = next((value for key, value in node.attrib.items() if etree.QName(key).localname == "label"), None)
            if label is not None or any(etree.QName(key).localname == "groupmode" and value == "layer"
                                        for key, value in node.attrib.items()):
                layers.append({"id": node.get("id"), "label": label})

    if not stylesheets and not animation:
        while nodes:
            node = nodes.pop()
            if node.tag != SVG + "g" or node.getparent() is None:
                continue
            parent = node.getparent()
            if (parent.tag not in (SVG + "svg", SVG + "g") or (node.text or "").strip() or (node.tail or "").strip()
                    or any(child.tag in KEEP_SCOPED for child in node)):
                continue
            if not node.attrib:
                groups += 1
            elif set(node.attrib) == {"clip-path"} and parent.tag == SVG + "g":
                clip = CLIP_REF.fullmatch(node.get("clip-path"))
                if not (clip and clip[1] in user_space_clips and parent.get("clip-path") == node.get("clip-path")
                        and parent.get("style") is None):
                    continue
                clip_groups += 1
            else:
                continue
            # A promoted group may now share a clip with its new parent.
            nodes.extend(child for child in node if child.tag == SVG + "g")
            _flatten(node)

    if DiskToken.capture(path) != source:
        raise RevisionConflictError("SVG changed during normalization")
    published = None
    if destination is not None:
        staged = create_staging_file(destination)
        try:
            tree.write(str(staged), encoding="UTF-8", xml_declaration=True)
            published = publish_atomic(DiskToken.capture(staged), destination)
        finally:
            staged.unlink(missing_ok=True)
    return {"source_sha256": source.sha256, "output": published.path if published else None,
            "output_sha256": published.sha256 if published else None, "unit": unit,
            "flattened_groups": groups, "flattened_duplicate_clips": clip_groups, "converted_lengths": converted,
            "rebased_links": relinked, "stylesheet_preserved": stylesheets, "text_count": len(text_nodes),
            "layer_count": len(layers), "swatch_count": len(paints),
            "text_nodes": text_nodes[:max_report_items], "layers": layers[:max_report_items],
            "swatches": dict(sorted(paints.items())[:max_report_items])}


def _used_plates(observations):
    observed = set()
    conversion_dependent = False
    for _, _, ink, _, _ in observations.paints:
        if ink.inks:
            observed.update(name[1:] for name, value in zip(ink.inks, ink.components) if value > 0 and name != "/None")
        elif ink.space == "CMYK":
            observed.update(name[1:] for name, value in zip(PROCESS_INKS, ink.components) if value > 0)
        elif ink.space == "GRAY":
            if ink.components and ink.components[0] < 1:
                observed.add("Black")
        else:
            conversion_dependent = True
    return observed, conversion_dependent


def _pdf_inventory(path):
    token = DiskToken.capture(path)
    fonts = {}
    pages, glyphs = [], []
    plates, spots, image_spots, partial = set(), set(), set(), set()
    conversion = False
    with PdfReader(token.path) as reader:
        if reader.is_encrypted or not reader.pages:
            raise ValueError("Supply a readable, unencrypted PDF with at least one page")
        catalog = reader.root_object
        ocg = _dictionary(catalog.get("/OCProperties")).get("/OCGs")
        layers = sorted(str(_dictionary(entry).get("/Name", "")) for entry in (_resolve(ocg) or []))
        tagged = "/StructTreeRoot" in catalog
        for index, page in enumerate(reader.pages, 1):
            page_data = scan_page(page, reader, index, sample_images=False)
            text = unicodedata.normalize("NFC", page.extract_text() or "")
            glyphs.append(Counter(character for character in text if not character.isspace()))
            for _, font_key, base_name, resolved, embedded, _ in page_data.fonts:
                name = re.sub(r"^[A-Z]{6}\+", "", base_name.lstrip("/")) or font_key or "(unresolved)"
                row = fonts.setdefault(name, {"text_operators": 0, "embedded_on_all_uses": True, "resolved": True})
                row["text_operators"] += 1
                row["embedded_on_all_uses"] &= embedded
                row["resolved"] &= resolved
            seen, depends = _used_plates(page_data)
            plates.update(seen)
            spots.update(spot for _, _, ink, _, _ in page_data.paints for spot in ink.spots)
            for _, _, _, _, ink, _ in page_data.images:
                image_spots.update(ink.spots)
            conversion |= depends or bool(page_data.images)
            partial.update(page_data.partial)
            pages.append({"page": index, **page_data.structure,
                          "extractable_characters": glyphs[-1].total(),
                          "distinct_fonts": len({row[2] or row[1] for row in page_data.fonts})})
    if DiskToken.capture(path) != token:
        raise RevisionConflictError("PDF changed during structural audit")
    return ({"sha256": token.sha256, "pages": pages, "pdf_layers": layers, "tagged": tagged,
             "non_outlined_fonts": dict(sorted(fonts.items())), "spot_inks": sorted(spots | image_spots),
             "observed_separations": sorted(plates - {"All"}), "registration_color_used": "All" in plates,
             "conversion_or_image_sampling_required": conversion, "partial": sorted(partial)}, glyphs)


def audit_pdf_reimport(reference_pdf, supplier_pdf):
    """Compare exported PDF structure and extractable text signals without modifying either file."""
    before, before_glyphs = _pdf_inventory(reference_pdf)
    after, after_glyphs = _pdf_inventory(supplier_pdf)
    original = sum(counts.total() for counts in before_glyphs)
    retained = sum((old & new).total() for old, new in zip(before_glyphs, after_glyphs))
    page_changes = []
    for old, new in zip(before["pages"], after["pages"]):
        deltas = {name: new[name] - value for name, value in old.items() if new[name] != value}
        if deltas:
            page_changes.append({"page": old["page"], "count_deltas": deltas})
    return {
        "reference": before, "supplier": after,
        "text_retention": {"method": "NFC non-whitespace extractable character overlap on corresponding PDF pages",
                           "reference_characters": original, "retained_characters": retained,
                           "fraction": retained / original if original else None,
                           "same_character_inventory_by_page": before_glyphs == after_glyphs,
                           "native_text_frame_editability": "unobserved"},
        "changes": {field: {"added": sorted(set(after[field]) - set(before[field])),
                            "removed": sorted(set(before[field]) - set(after[field]))}
                    for field in ("pdf_layers", "non_outlined_fonts", "spot_inks", "observed_separations")},
        "page_count_delta": len(after["pages"]) - len(before["pages"]),
        "page_structure_changes": page_changes,
    }
