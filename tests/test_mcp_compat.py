import hashlib
import json
import sys
import unittest
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

import illustrator_mcp


NAMES = {
    "illustrator_status", "illustrator_document_info", "illustrator_create_document", "illustrator_open_document",
    "illustrator_run_jsx", "illustrator_save_document", "illustrator_export_preview", "illustrator_print_preflight",
    "illustrator_export_artboards", "illustrator_create_datasets", "illustrator_list_graphic_styles",
    "illustrator_apply_graphic_style", "illustrator_add_round_corners_effect", "illustrator_inspect_appearance",
    "illustrator_edit_appearance", "illustrator_set_opacity_mask_clip", "illustrator_close_document",
}
# tools/list catalog captured before the P0 edit at 35f6a8d5, with the pinned dependencies.
CATALOG_SHA256 = "e25c06b85fe15914c09a5f013c0b650058a67a69213c147abc194d1194a7fabc"
ROOT = Path(__file__).resolve().parents[1]


class MCPCompatibilityTests(unittest.IsolatedAsyncioTestCase):
    def assert_catalog(self, tools):
        tools = [tool for tool in tools if tool.name in NAMES]
        self.assertEqual(len(tools), 17)
        self.assertEqual({tool.name for tool in tools}, NAMES)
        catalog = [tool.model_dump(mode="json") for tool in sorted(tools, key=lambda tool: tool.name)]
        payload = json.dumps(catalog, sort_keys=True, ensure_ascii=True).encode()
        self.assertEqual(hashlib.sha256(payload).hexdigest(), CATALOG_SHA256)

    async def test_import_and_catalog_uses_no_disallowed_module(self):
        self.assert_catalog(await illustrator_mcp.mcp.list_tools())
        unsupported = {"py" + "mupdf", "fi" + "tz"}
        loaded = {name.partition(".")[0] for name in sys.modules}
        self.assertFalse(loaded & unsupported)

    async def test_stdio_initialize_and_list_tools(self):
        server = StdioServerParameters(command=sys.executable, args=["-B", str(ROOT / "illustrator_mcp.py")], cwd=ROOT)
        async with stdio_client(server) as (incoming, outgoing):
            async with ClientSession(incoming, outgoing, read_timeout_seconds=15) as session:
                initialized = await session.initialize()
                self.assertEqual(initialized.server_info.name, "illustrator-local")
                self.assert_catalog((await session.list_tools()).tools)


if __name__ == "__main__":
    unittest.main()
