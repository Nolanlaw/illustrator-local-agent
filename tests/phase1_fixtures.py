"""Small, independently constructed Phase 1 fixtures."""

from pathlib import Path

from pypdf import PdfWriter
from pypdf.generic import (
    ArrayObject, DecodedStreamObject, DictionaryObject, NameObject, RectangleObject, TextStringObject,
)


def dictionary(**entries):
    return DictionaryObject({NameObject("/" + key): value for key, value in entries.items()})


def stream(writer, data, **entries):
    value = DecodedStreamObject()
    value.set_data(data)
    value.update(dictionary(**entries))
    return writer._add_object(value)


def write_print_pdf(path, content=b"0.3 0.1 0 0 k 40 60 20 20 re f\n", *, width=180, height=144,
                    bleed=True, resources=None, other_intent=False, declares_pdfx=True):
    writer = PdfWriter()
    writer.pdf_header = "%PDF-1.6"
    page = writer.add_blank_page(width, height)
    page.update(dictionary(
        TrimBox=RectangleObject((18, 18, width - 18, height - 18)),
        Contents=stream(writer, content),
    ))
    if bleed:
        page.update(dictionary(BleedBox=RectangleObject((9, 9, width - 9, height - 9))))
    if resources is not None:
        page.update(dictionary(Resources=resources(writer)))
    if declares_pdfx:
        writer.add_metadata({"/GTS_PDFXVersion": "PDF/X-4"})
        metadata = stream(writer, b"""<x:xmpmeta xmlns:x="adobe:ns:meta/">
<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">
<rdf:Description xmlns:pdfxid="http://www.npes.org/pdfx/ns/id/"
                 pdfxid:GTS_PDFXVersion="PDF/X-4"/>
</rdf:RDF></x:xmpmeta>""", Type=NameObject("/Metadata"), Subtype=NameObject("/XML"))
        intents = [writer._add_object(dictionary(
            Type=NameObject("/OutputIntent"), S=NameObject("/GTS_PDFX"),
            OutputConditionIdentifier=TextStringObject("Initial condition"),
        ))]
        if other_intent:
            intents.append(writer._add_object(dictionary(
                Type=NameObject("/OutputIntent"), S=NameObject("/GTS_PDFA1"),
                OutputConditionIdentifier=TextStringObject("Other existing intent"),
            )))
        writer.root_object.update(dictionary(Metadata=metadata, OutputIntents=ArrayObject(intents)))
    with Path(path).open("wb") as handle:
        writer.write(handle)


def good_scene():
    return {
        "document_id": "package.ai", "revision": "a" * 64,
        "artboards": [{"index": 0, "bleed_mm": [3.1] * 4}],
        "protected_items": [{"item_uuid": "U-DIE"}],
        "protected_spots": ["CutContour"],
        "items": [
            {"agent_id": "group-1", "kind": "group"},
            {"agent_id": "die", "item_uuid": "U-DIE", "parent": {"agent_id": "group-1"}, "layer": "包装刀版",
             "stroke": {"space": "SPOT", "name": "CutContour"}, "stroke_overprint": True,
             "stroke_width_pt": 0.25},
            {"agent_id": "print", "fill": {"space": "CMYK", "channels": [60, 30, 20, 0]},
             "stroke": {"space": "CMYK", "channels": [0, 0, 0, 100]}, "stroke_width_pt": 0.3},
            {"agent_id": "photo", "kind": "image",
             "image": {"width_px": 3000, "height_px": 3000, "matrix": [0, 720, -720, 0, 20, 30],
                       "color_space": "CMYK", "source": "packshot.tif", "link_available": True}},
            {"agent_id": "label", "kind": "text", "overset": False,
             "fonts": [{"requested": "ArialMT", "resolved": "ArialMT", "size_pt": 8, "embedded": True}]},
            {"agent_id": "white-ink", "fill": {"space": "SPOT", "name": "White Ink"}, "fill_overprint": True},
        ],
    }
