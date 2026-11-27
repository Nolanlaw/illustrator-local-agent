import asyncio
import hashlib
import json
import os
import sys
import tempfile
import unittest
from contextlib import asynccontextmanager
from email.message import Message
from pathlib import Path
from types import SimpleNamespace

from packaging.utils import canonicalize_name

from benchmarks.fixtures import packaging_scene, rectangle, vector_plan, write_print_pdf
from core.plan_jobs import CALLER_SCOPE
from core.wal import JobLedger
from scripts.generate_sbom import build_sbom, license_evidence, read_pins
from test_mcp_compat import NAMES


ROOT = Path(__file__).resolve().parents[1]
PROTOCOL = "2026-07-28"
VERSION_KEY = "io.modelcontextprotocol/protocolVersion"
CAPABILITIES_KEY = "io.modelcontextprotocol/clientCapabilities"
TASKS = "io.modelcontextprotocol/tasks"
META = {VERSION_KEY: PROTOCOL, CAPABILITIES_KEY: {},
        "io.modelcontextprotocol/clientInfo": {"name": "phase4-raw-stdio", "version": "1"}}
ADDITIONAL_TOOLS = {
    "ai_discover_ops", "ai_plan_and_validate", "ai_apply_plan", "ai_prepress_drc", "ai_verify_deliverable",
    "ai_embed_pdfx_icc", "ai_render_diff", "ai_job_status", "ai_job_cancel", "ai_query_scene",
    "ai_batch_produce", "ai_clean_svg_or_audit_reimport", "ai_recolor_from_tokens", "ai_native_bridge_status",
}


class WireSession:
    def __init__(self, process):
        self.process = process
        self.request_id = 0

    async def request(self, method, *, meta=META, **params):
        self.request_id += 1
        message = {"jsonrpc": "2.0", "id": self.request_id, "method": method, "params": params | {"_meta": meta}}
        self.process.stdin.write(json.dumps(message).encode("utf-8") + b"\n")
        await self.process.stdin.drain()
        line = await asyncio.wait_for(self.process.stdout.readline(), 20)
        if not line:
            raise AssertionError(f"Unexpected EOF from stdio during {method}")
        reply = json.loads(line)
        if (reply.get("jsonrpc"), reply.get("id")) != ("2.0", self.request_id):
            raise AssertionError(f"Unexpected JSON-RPC envelope: {reply!r}")
        return reply

    async def call(self, name, arguments):
        response = await self.request("tools/call", name=name, arguments=arguments)
        return response["result"]


@asynccontextmanager
async def stdio_server(ledger_path):
    environment = {name: os.environ[name] for name in ("PATH", "SystemRoot", "WINDIR", "TEMP", "TMP", "COMSPEC")
                   if name in os.environ}
    environment["ILLUSTRATOR_JOB_LEDGER"] = str(ledger_path)
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-B", "-X", "utf8", str(ROOT / "illustrator_mcp.py"), cwd=ROOT, env=environment,
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        limit=2 * 1024 * 1024,
    )
    try:
        yield WireSession(process)
    finally:
        process.stdin.close()
        try:
            _, stderr = await asyncio.wait_for(process.communicate(), 10)
        except TimeoutError:
            process.kill()
            await process.wait()
            raise AssertionError("Stdio server did not exit when its input closed")
        if process.returncode != 0:
            raise AssertionError(f"Stdio server exited {process.returncode}: {stderr.decode('utf-8', 'replace')}")


class Phase4ProtocolTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        workspace = tempfile.TemporaryDirectory(prefix="illustrator-stdio-test-")
        self.addCleanup(workspace.cleanup)
        self.root = Path(workspace.name)
        self.ledger_path = self.root / "jobs.sqlite"

    async def test_raw_stateless_discovery_and_protocol_error_codes(self):
        async with stdio_server(self.ledger_path) as pipe:
            # Issue a request on a fresh transport before any discover/initialize.
            catalog = (await pipe.request("tools/list"))["result"]
            self.assertEqual(catalog["resultType"], "complete")
            self.assertEqual(len(catalog["tools"]), 31)
            self.assertEqual({tool["name"] for tool in catalog["tools"]}, NAMES | ADDITIONAL_TOOLS)
            server = (await pipe.request("server/discover"))["result"]
            self.assertEqual(server["supportedVersions"], [PROTOCOL])
            self.assertEqual(server["_meta"]["io.modelcontextprotocol/serverInfo"]["name"], "illustrator-local")
            self.assertIn("tools", server["capabilities"])
            self.assertNotIn(TASKS, server["capabilities"].get("extensions", {}))

            invalid = await pipe.request("tools/list", meta={VERSION_KEY: PROTOCOL})
            self.assertEqual(invalid["error"]["code"], -32602)
            self.assertIn(CAPABILITIES_KEY, invalid["error"]["message"])
            unsupported = await pipe.request("tools/list", meta=META | {VERSION_KEY: "1999-01-01"})
            self.assertEqual(unsupported["error"]["code"], -32022)
            self.assertEqual(unsupported["error"]["data"], {"supported": [PROTOCOL], "requested": "1999-01-01"})
            no_extension = await pipe.request(
                "tasks/get", meta=META | {CAPABILITIES_KEY: {"extensions": {TASKS: {}}}}, taskId="local-job")
            self.assertEqual(no_extension["error"]["code"], -32601)

    async def test_strict_nested_ir_and_observed_outer_wrapper(self):
        async with stdio_server(self.ledger_path) as pipe:
            catalog = (await pipe.request("tools/list"))["result"]["tools"]
            wrapper = next(tool["inputSchema"] for tool in catalog if tool["name"] == "ai_plan_and_validate")
            self.assertNotIn("additionalProperties", wrapper)
            schema = (await pipe.call("ai_discover_ops", {}))["structuredContent"]["plan_schema"]
            ops = schema["properties"]["ops"]["items"]
            self.assertIs(schema["additionalProperties"], False)
            self.assertEqual(ops["discriminator"]["propertyName"], "op")
            self.assertIn("oneOf", ops)
            for model in ("CreateRect", "ApplyLiveEffect", "RoundCorners"):
                self.assertIs(schema["$defs"][model]["additionalProperties"], False)
            effects = schema["$defs"]["ApplyLiveEffect"]["properties"]["effect"]
            self.assertEqual(effects["discriminator"]["propertyName"], "name")

            clean = vector_plan([rectangle()])
            ordinary = await pipe.call("ai_plan_and_validate", {"plan": clean})
            extra_outer = await pipe.call("ai_plan_and_validate", {"plan": clean, "unknown_outer_field": 1})
            self.assertTrue(ordinary["structuredContent"]["passed"])
            self.assertEqual(extra_outer["structuredContent"], ordinary["structuredContent"])
            effect = {"step_id": "corners", "op": "apply_live_effect", "target": {"$ref": "panel"},
                      "effect": {"name": "Adobe Round Corners", "radius_pt": 4.5, "offset_pt": -1}}
            invalid_plans = (
                (clean | {"unexpected": True}, "unexpected"),
                (vector_plan([rectangle() | {"op": "execute_jsx"}]), "ops"),
                (vector_plan([rectangle(), effect]), "offset_pt"),
            )
            for plan, location in invalid_plans:
                with self.subTest(location=location):
                    result = await pipe.call("ai_plan_and_validate", {"plan": plan})
                    self.assertFalse(result["isError"])
                    report = result["structuredContent"]
                    self.assertFalse(report["passed"], report)
                    self.assertTrue(any(issue["check_id"] == "schema" and location in issue["location"]
                                        for issue in report["issues"]), report)
            effect["effect"].pop("offset_pt")
            accepted = await pipe.call("ai_plan_and_validate", {"plan": vector_plan([rectangle(), effect])})
            self.assertTrue(accepted["structuredContent"]["passed"])

    async def test_tool_error_and_actionable_work_order_recovery(self):
        async with stdio_server(self.ledger_path) as pipe:
            invalid = await pipe.call("ai_prepress_drc", {})
            self.assertTrue(invalid["isError"])
            self.assertIn("Provide one scene snapshot or one exported PDF", invalid["content"][0]["text"])
            specimen = packaging_scene()
            specimen["items"][2].update(fill={"space": "CMYK", "channels": [0, 0, 0, 0]}, fill_overprint=True)
            validated = await pipe.call("ai_prepress_drc", {"snapshot": specimen})
            self.assertFalse(validated["isError"])
            report = validated["structuredContent"]
            self.assertFalse(report["passed"])
            issue = next(check for check in report["checks"] if check["check_id"] == "white_overprint")
            self.assertFalse(issue["passed"])
            self.assertIn("knock out", issue["recovery_action"])
            specimen["items"][2]["fill_overprint"] = False
            corrected = await pipe.call("ai_prepress_drc", {"snapshot": specimen})
            self.assertTrue(corrected["structuredContent"]["passed"])

    async def test_ledger_reopens_from_a_new_stdio_process(self):
        ledger = JobLedger(self.ledger_path)
        queued = "phase4-queued"
        ledger.accept(CALLER_SCOPE, queued, {"fixture": "queued"})
        published = (CALLER_SCOPE, "phase4-published")
        staged, output = self.root / "staged.ai", self.root / "published.ai"
        write_print_pdf(staged)
        expected = hashlib.sha256(staged.read_bytes()).hexdigest()
        ledger.accept(*published, {"fixture": "publish"})
        ledger.start(*published)
        ledger.stage(*published, staged, output)
        ledger.mark_verified(*published)
        ledger.publish(*published)

        async with stdio_server(self.ledger_path) as pipe:
            cancelled = await pipe.call("ai_job_cancel", {"operation_key": queued})
            self.assertEqual(cancelled["structuredContent"]["cancellation"], "queued_cancelled")
            saved = await pipe.call("ai_job_status", {"operation_key": published[1]})
            self.assertEqual(saved["structuredContent"]["state"], "published")
            self.assertEqual(saved["structuredContent"]["output"]["sha256"], expected)
        async with stdio_server(self.ledger_path) as fresh_pipe:
            readback = await fresh_pipe.call("ai_job_status", {"operation_key": queued})
            self.assertEqual(readback["structuredContent"]["cancellation"], "queued_cancelled")
            saved = await fresh_pipe.call("ai_job_status", {"operation_key": published[1]})
            self.assertEqual(saved["structuredContent"]["output"]["sha256"], expected)
            self.assertEqual(saved["resultType"], "complete")


class Phase4SBOMTests(unittest.TestCase):
    def test_committed_bom_matches_the_pinned_windows_venv(self):
        committed = json.loads((ROOT / "SBOM.json").read_text(encoding="utf-8"))
        live = build_sbom()
        self.assertEqual(committed, live)
        self.assertEqual((live["bomFormat"], live["specVersion"]), ("CycloneDX", "1.6"))
        direct = {canonicalize_name(component["name"]): component["version"] for component in live["components"]
                  if {"name": "illustrator:sbom:role", "value": "direct"} in component["properties"]}
        self.assertEqual(direct, read_pins((ROOT / "requirements.txt").read_text(encoding="utf-8")))
        findings = {entry["name"]: entry["value"] for entry in live["metadata"]["properties"]}
        self.assertEqual(findings["illustrator:sbom:agpl-findings"], "0")
        self.assertEqual(findings["illustrator:sbom:pymupdf-family-distributions"], "0")
        components = {component["bom-ref"] for component in live["components"]}
        self.assertEqual({item["ref"] for item in live["dependencies"]}, components | {"illustrator-local-agent"})
        self.assertTrue(all(set(item["dependsOn"]) <= components for item in live["dependencies"]))

    def test_disallowed_dependency_and_agpl_declaration_fail_closed(self):
        for row in ("PyMuPDF==1.0", "fitz==1.0"):
            with self.subTest(pin=row), self.assertRaisesRegex(ValueError, "prohibited"):
                read_pins(row)
        header = Message()
        header["License-Expression"] = "MIT OR AGPL-3.0-only"
        with self.assertRaisesRegex(ValueError, "AGPL declaration"):
            license_evidence("synthetic-policy-test", SimpleNamespace(metadata=header))


if __name__ == "__main__":
    unittest.main()
