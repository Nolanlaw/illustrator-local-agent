import ast
import hashlib
import tempfile
import unittest
from pathlib import Path

from mcp.server.mcpserver.exceptions import ToolError
from pypdf import PdfReader, PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject, NumberObject, TextStringObject

from illustrator_appearance import BLOCK_SIZE, _native_program, inspect_appearance, patch_appearance
from illustrator_mcp import AppearanceEdit


ROOT = Path(__file__).resolve().parents[1]
UNSUPPORTED_IMPORTS = {"py" + "mupdf", "fi" + "tz"}
BODY = b""" /BasicFilter dummy
/BasicFilter :
(Stroke Style Filter) 0 0 /Filter ,
1 /Visible ,
2 w
0.1 0.2 0.3 0.4 K
/BasicFilter :
(Fill Style Filter) 0 0 /Filter ,
1 /Visible ,
0 0.2 0.4 0.6 k
/BasicFilter :
(Adobe Round Corners) 0 0 /Filter ,
1 /Visible ,
5 /Real (radius) ,
/BasicFilter :
(Blend Style Filter) 0 0 /Filter ,
0 0.8 0 0 0 Xy
"""


def native_bytes(*, fill=b"0 0.2 0.4 0.6 k", multiblock=False):
    prefix = b"%!PS-Adobe-3.0\n"
    if multiblock:
        prefix += b"%" + b"p" * (BLOCK_SIZE - len(prefix) - 28) + b"\n"
    return (prefix + b"%AI9_BeginArtStyles\n/KnownStyle :\n(Original) /Name ,\n"
            + BODY.replace(b"0 0.2 0.4 0.6 k", fill)
            + b"/KnownStyle :\n(Sibling) /Name ,\n" + BODY
            + b"%AI9_EndArtStyles\n%AI9_BeginArtStyleList\n(Original)\n(Sibling)\n%AI9_EndArtStyleList\n"
            + b"%_/XMLUID : (Target) ; (AI10_ArtUID) ,\n%_body\n1 (Original) XW\n"
            + b"%_/XMLUID : (Other) ; (AI10_ArtUID) ,\n%_body\n1 (Sibling) XW\n")


def write_ai(path, program, *, creator=30, container=12, count=None, omitted=None, filtered=False,
             duplicate=False, detached=False, short_first=False):
    writer = PdfWriter()
    writer.pdf_header = "%PDF-1.6"
    page = writer.add_blank_page(240, 160)
    page_content = DecodedStreamObject()
    page_content.set_data(b"0 0 0 1 k 12 21 40 50 re f\n")
    page[NameObject("/Contents")] = writer._add_object(page_content)
    chunks = [program[index:index + BLOCK_SIZE] for index in range(0, len(program), BLOCK_SIZE)]
    if short_first:
        chunks[0] = chunks[0][:-1]
    private = DictionaryObject({
        NameObject("/ContainerVersion"): NumberObject(container),
        NameObject("/CreatorVersion"): NumberObject(creator),
        NameObject("/NumBlock"): NumberObject(len(chunks) if count is None else count),
    })
    for index, chunk in enumerate(chunks, 1):
        if index == omitted:
            continue
        stream = DecodedStreamObject()
        stream.set_data(chunk)
        private[NameObject(f"/AIPrivateData{index}")] = writer._add_object(stream.flate_encode() if filtered else stream)
    ref = writer._add_object(private)
    if duplicate:
        writer._add_object(DictionaryObject(private))
    if not detached:
        page[NameObject("/PieceInfo")] = DictionaryObject({
            NameObject("/Illustrator"): DictionaryObject({NameObject("/Private"): ref}),
        })
    writer._add_object(DictionaryObject({NameObject("/OpaqueIllustratorData"): TextStringObject("keep me")}))
    writer.write(path)


class AppearanceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.source = Path(self.temp.name) / "source.ai"
        self.candidate = Path(self.temp.name) / "candidate.ai"

    def test_single_and_multiblock_styles_and_private_objects_roundtrip(self):
        for multi in (False, True):
            with self.subTest(multiblock=multi):
                program = native_bytes(multiblock=multi)
                write_ai(self.source, program, detached=multi)
                original_pdf = self.source.read_bytes()
                before = inspect_appearance(self.source, "Target")
                other = inspect_appearance(self.source, "Other")
                self.assertEqual(before["revision"], hashlib.sha256(BODY).hexdigest())
                self.assertEqual(before["layers"][0]["cmyk"], [0.1, 0.2, 0.3, 0.4])
                self.assertEqual(before["layers"][1]["cmyk"], [0, 0.2, 0.4, 0.6])
                changes = [
                    AppearanceEdit(layer_index=1, width_pt=3.25, cmyk=(0.7, 0.6, 0.5, 0.4), visible=False),
                    AppearanceEdit(layer_index=2, cmyk=(0.9, 0.8, 0.7, 0.6)),
                    AppearanceEdit(layer_index=3, radius_pt=8.75, visible=False),
                    AppearanceEdit(layer_index=4, opacity=0.42),
                ]
                result = patch_appearance(self.source, self.candidate, "Target", "P0 New Style", changes,
                                          before["revision"])
                readback = inspect_appearance(self.candidate, "Target")
                self.assertEqual(result, {"before": before, "expected": readback})
                layers = readback["layers"]
                self.assertEqual(layers[0]["width_pt"], 3.25)
                self.assertEqual(layers[0]["cmyk"], [0.7, 0.6, 0.5, 0.4])
                self.assertIs(layers[0]["visible"], False)
                self.assertEqual(layers[1]["cmyk"], [0.9, 0.8, 0.7, 0.6])
                self.assertEqual(layers[2]["radius_pt"], 8.75)
                self.assertIs(layers[2]["visible"], False)
                self.assertEqual(layers[3]["opacity"], 0.42)
                self.assertNotEqual(readback["revision"], before["revision"])
                self.assertEqual(inspect_appearance(self.candidate, "Other"), other)
                self.assertEqual(self.source.read_bytes(), original_pdf)
                with PdfReader(self.candidate, strict=True) as pdf:
                    refs, patched = _native_program(pdf)
                    self.assertEqual(len(refs), 2 if multi else 1)
                    for ref in refs:
                        stream = ref.get_object()
                        self.assertIsInstance(stream, DecodedStreamObject)
                        self.assertNotIn("/Filter", stream)
                    self.assertIn(BODY, patched)
                    self.assertEqual(pdf.pages[0].get_contents().get_data(), b"0 0 0 1 k 12 21 40 50 re f\n")
                    self.assertIn(b"/OpaqueIllustratorData", self.candidate.read_bytes())
                self.candidate.unlink()

    def test_wrong_versions_and_bad_private_streams_are_controlled_errors(self):
        cases = (
            ({"creator": 31}, "Illustrator 30"),
            ({"container": 13}, "Illustrator 30"),
            ({"count": 0}, "oversized"),
            ({"count": 4097}, "oversized"),
            ({"omitted": 1}, "one Illustrator editing stream"),
            ({"omitted": 2}, "/AIPrivateData2"),
            ({"filtered": True}, "must be uncompressed"),
            ({"duplicate": True}, "one Illustrator editing stream"),
            ({"short_first": True}, "expected uncompressed editing stream"),
        )
        edit = [AppearanceEdit(layer_index=1, width_pt=9.0)]
        for kwargs, message in cases:
            with self.subTest(kwargs=kwargs):
                write_ai(self.source, native_bytes(multiblock=True), **kwargs)
                with self.assertRaisesRegex(ToolError, message):
                    inspect_appearance(self.source, "Target")
                with self.assertRaisesRegex(ToolError, message):
                    patch_appearance(self.source, self.candidate, "Target", "P0 Style", edit, None)
                self.assertFalse(self.candidate.exists())

    def test_non_cmyk_colors_are_readable_but_reject_color_edits(self):
        for color in (b"1 0.3 0.4 rg", b"0.1 0.2 0.3 0.4 (Spot Ink) 0.7 x", b"(Gradient) 1 0 0 Bg"):
            with self.subTest(color=color):
                write_ai(self.source, native_bytes(fill=color))
                report = inspect_appearance(self.source, "Target")
                self.assertNotIn("cmyk", report["layers"][1]["editable"])
                edits = [AppearanceEdit(layer_index=2, cmyk=(0.1, 0.2, 0.3, 0.4))]
                with self.assertRaisesRegex(ToolError, "CMYK K/k"):
                    patch_appearance(self.source, self.candidate, "Target", "P0 Style", edits, report["revision"])
                self.assertFalse(self.candidate.exists())

    def test_duplicate_no_change_and_stale_revision_are_controlled_errors(self):
        write_ai(self.source, native_bytes().replace(b"2 w", b"2.000000 w"))
        edit = AppearanceEdit(layer_index=1, width_pt=4.0)
        before = inspect_appearance(self.source, "Target")
        for edits, revision, message in (
            ([edit, edit], before["revision"], "Duplicate edit"),
            ([AppearanceEdit(layer_index=1, width_pt=2.0)], before["revision"], "already have"),
            ([edit], "0" * 64, "Appearance changed"),
        ):
            with self.subTest(message=message), self.assertRaisesRegex(ToolError, message):
                patch_appearance(self.source, self.candidate, "Target", "P0 Style", edits, revision)
            self.assertFalse(self.candidate.exists())

    def test_missing_malformed_and_wrong_signature_inputs(self):
        with self.assertRaisesRegex(ToolError, "PDF-compatible AI"):
            inspect_appearance(self.source, "Target")
        self.source.write_bytes(b"")
        with self.assertRaisesRegex(ToolError, "PDF-compatible AI"):
            inspect_appearance(self.source, "Target")
        write_ai(self.source, native_bytes().replace(b"%!PS-Adobe", b"%!NOTPOSTS"))
        with self.assertRaisesRegex(ToolError, "expected uncompressed editing stream"):
            inspect_appearance(self.source, "Target")

    def test_existing_candidate_is_preserved(self):
        write_ai(self.source, native_bytes())
        self.candidate.write_bytes(b"existing output")
        with self.assertRaises(ToolError):
            patch_appearance(self.source, self.candidate, "Target", "P0 Style",
                             [AppearanceEdit(layer_index=1, width_pt=4.0)], None)
        self.assertEqual(self.candidate.read_bytes(), b"existing output")

    def test_repository_has_no_disallowed_imports_or_direct_dependencies(self):
        source_files = [path for path in ROOT.rglob("*.py")
                        if not set(path.relative_to(ROOT).parts).intersection({".git", ".venv", "__pycache__"})]
        self.assertIn(ROOT / "illustrator_appearance.py", source_files)
        for path in source_files:
            for node in ast.walk(ast.parse(path.read_bytes())):
                if isinstance(node, ast.Import):
                    imported = {alias.name.partition(".")[0] for alias in node.names}
                elif isinstance(node, ast.ImportFrom):
                    imported = {(node.module or "").partition(".")[0]}
                else:
                    continue
                self.assertFalse(imported & UNSUPPORTED_IMPORTS, f"{path}:{node.lineno}")
        dependencies = (ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines()
        self.assertFalse({line.partition("==")[0].lower() for line in dependencies} & UNSUPPORTED_IMPORTS)
        self.assertIn("pypdf==6.21.4", dependencies)
        self.assertIn("pypdfium2==5.15.2", dependencies)


if __name__ == "__main__":
    unittest.main()
