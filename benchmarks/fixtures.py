"""Deterministic input generators for the public benchmark and its controls."""

from pypdf import PdfWriter
from pypdf.generic import (
    ArrayObject, DecodedStreamObject, DictionaryObject, FloatObject, NameObject, NumberObject,
    RectangleObject, TextStringObject,
)


ICC_NAME = "JapanColor2001Coated.icc"
DOCUMENT_ID = "carton-template.ai"
REVISION = "a" * 64
PRINT_CONTENT = b"0.3 0.1 0 0 k 40 60 20 20 re f\n"
SVG_CLIPS = """<svg xmlns="http://www.w3.org/2000/svg"><defs><clipPath id="C">
<rect width="34" height="39"/></clipPath></defs><g clip-path="url(#C)"><g>
<g clip-path="url(#C)"><path d="M0 0L2 2"/></g></g></g></svg>"""


def pdf_dict(**entries):
    return DictionaryObject({NameObject("/" + key): value for key, value in entries.items()})


def pdf_stream(writer, content, **entries):
    stream = DecodedStreamObject()
    stream.set_data(content)
    stream.update(pdf_dict(**entries))
    return writer._add_object(stream)


def write_print_pdf(path, content=PRINT_CONTENT, *, size=(180, 144), bleed=(9, 9, 171, 135),
                    resources=None, pdfx=False, icc=None, channels=4, title="Carton proof"):
    writer = PdfWriter()
    writer.pdf_header = "%PDF-1.6"
    width, height = size
    page = writer.add_blank_page(width, height)
    page.update(pdf_dict(TrimBox=RectangleObject((18, 18, width - 18, height - 18)),
                         Contents=pdf_stream(writer, content)))
    if bleed is not None:
        page[NameObject("/BleedBox")] = RectangleObject(bleed)
    if resources is not None:
        page[NameObject("/Resources")] = resources(writer)
    writer.add_metadata({"/Title": title})
    if pdfx or icc is not None:
        writer.add_metadata({"/GTS_PDFXVersion": "PDF/X-4"})
        metadata = pdf_stream(writer, b"""<x:xmpmeta xmlns:x="adobe:ns:meta/">
<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">
<rdf:Description xmlns:pdfxid="http://www.npes.org/pdfx/ns/id/" pdfxid:GTS_PDFXVersion="PDF/X-4"/>
</rdf:RDF></x:xmpmeta>""", Type=NameObject("/Metadata"), Subtype=NameObject("/XML"))
        intent = pdf_dict(Type=NameObject("/OutputIntent"), S=NameObject("/GTS_PDFX"),
                          OutputConditionIdentifier=TextStringObject("JC200103"))
        if icc is not None:
            intent[NameObject("/DestOutputProfile")] = pdf_stream(writer, icc, N=NumberObject(channels))
        writer.root_object.update(pdf_dict(Metadata=metadata, OutputIntents=ArrayObject([intent])))
    writer.write(path)


def spot_space(name, alternate):
    return ArrayObject([NameObject("/Separation"), NameObject("/" + name), NameObject("/DeviceCMYK"),
                        pdf_dict(FunctionType=NumberObject(2), Domain=ArrayObject([NumberObject(0), NumberObject(1)]),
                                 C0=ArrayObject([NumberObject(0)] * 4),
                                 C1=ArrayObject([FloatObject(value) for value in alternate]), N=NumberObject(1))])


def packaging_scene():
    return {
        "document_id": DOCUMENT_ID, "revision": REVISION,
        "artboards": [{"index": 0, "bleed_mm": [3.5, 4, 3.5, 4]}],
        "protected_items": [{"item_uuid": "box-cut-uuid"}],
        "protected_spots": ["CutContour"],
        "items": [
            {"agent_id": "tooling", "kind": "group"},
            {"agent_id": "carton-cut", "item_uuid": "box-cut-uuid", "parent": {"agent_id": "tooling"},
             "stroke": {"space": "SPOT", "name": "CutContour"}, "stroke_overprint": True,
             "stroke_width_pt": 0.25},
            {"agent_id": "printed-panel", "fill": {"space": "CMYK", "channels": [65, 40, 15, 0]}},
            {"agent_id": "white-underbase", "fill": {"space": "SPOT", "name": "White Ink"},
             "fill_overprint": True},
            {"agent_id": "packshot", "kind": "image", "image": {
                "width_px": 1500, "height_px": 1200, "matrix": [0, 360, -288, 0, 16, 40],
                "color_space": "CMYK", "source": "packshot.tif", "link_available": True,
            }},
        ],
    }


def vector_plan(steps, **fields):
    return {"schema_version": "1.0", "document_id": DOCUMENT_ID, "expected_revision": REVISION,
            "operation_key": "illustrator-pro-bench", "unit": "mm", "artboard_index": 0, "ops": steps} | fields


def rectangle(step_id="panel", **fields):
    return {"step_id": step_id, "op": "create_rect", "x": 2, "y": 4, "width": 20, "height": 10} | fields


# A small PDF-compatible container with invented native style records. It
# exercises parsing and byte preservation without shipping any proprietary AI.
APPEARANCE_BODY = b""" /BasicFilter dummy
/BasicFilter :
(Stroke Style Filter) 0 0 /Filter ,
1 /Visible ,
3 w
0.2 0.4 0.2 0.1 K
/BasicFilter :
(Stroke Style Filter) 0 0 /Filter ,
1 /Visible ,
1 w
0 0 0 1 K
/BasicFilter :
(Adobe Round Corners) 0 0 /Filter ,
1 /Visible ,
5 /Real (radius) ,
/BasicFilter :
(Vendor Texture) 0 0 /Filter ,
1 /Visible ,
42 /Integer (opaqueFixtureData) ,
"""


def write_appearance_fixture(path):
    program = (b"%!PS-Adobe-3.0\n%AI9_BeginArtStyles\n/KnownStyle :\n(Shared) /Name ,\n"
               + APPEARANCE_BODY + b"%AI9_EndArtStyles\n%AI9_BeginArtStyleList\n(Shared)\n%AI9_EndArtStyleList\n"
               + b"%_/XMLUID : (Target) ; (AI10_ArtUID) ,\n%_body\n1 (Shared) XW\n"
               + b"%_/XMLUID : (Sibling) ; (AI10_ArtUID) ,\n%_body\n1 (Shared) XW\n")
    writer = PdfWriter()
    writer.pdf_header = "%PDF-1.6"
    page = writer.add_blank_page(180, 144)
    private = pdf_dict(CreatorVersion=NumberObject(30), ContainerVersion=NumberObject(12),
                       NumBlock=NumberObject(1), AIPrivateData1=pdf_stream(writer, program))
    page.update(pdf_dict(Contents=pdf_stream(writer, PRINT_CONTENT),
                         PieceInfo=pdf_dict(Illustrator=pdf_dict(Private=writer._add_object(private)))))
    writer.write(path)
