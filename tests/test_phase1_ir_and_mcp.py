import copy
import json
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from xml.etree import ElementTree

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from pydantic import ValidationError

from backends.recipes import live_effect_xml
from core.handoff import write_handoff
from core.plan_jobs import CALLER_SCOPE, apply_plan_job
from core.session import DiskToken
from core.wal import CancelState, IdempotencyConflictError, JobLedger
from ir.compiler import compile_plan
from ir.validator import validate_plan
from phase1_fixtures import good_scene, write_print_pdf
from test_mcp_compat import NAMES, ROOT


PHASE1_TOOLS = {
    "ai_discover_ops": True, "ai_plan_and_validate": True, "ai_apply_plan": False,
    "ai_prepress_drc": True, "ai_verify_deliverable": True, "ai_embed_pdfx_icc": False,
    "ai_render_diff": True, "ai_job_status": True, "ai_job_cancel": False,
}


def plan(steps, **overrides):
    return {"schema_version": "1.0", "document_id": "package.ai", "expected_revision": "a" * 64,
            "operation_key": "operation-a", "unit": "mm", "artboard_index": 0, "ops": steps, **overrides}


def rect(step_id="rect", **fields):
    return {"step_id": step_id, "op": "create_rect", "x": 2, "y": 4, "width": 20, "height": 10, **fields}


def step(step_id, operation, **fields):
    return {"step_id": step_id, "op": operation, **fields}


def ref(step_id):
    return {"$ref": step_id}


def issues(report):
    return {entry["check_id"] for entry in report.issues}


def compiled_config(script):
    invocation = script.splitlines()[-1]
    assert invocation.startswith("})(") and invocation.endswith(")")
    return json.loads(invocation[3:-1])


class Phase1IRTests(unittest.TestCase):
    def test_strict_schema_and_canonical_hash(self):
        base = plan([rect(style={"opacity_percent": 80})])
        result = validate_plan(base)
        self.assertTrue(result.passed, result.report())
        self.assertEqual(len(result.plan_sha256), 64)
        self.assertEqual(result.plan_sha256, validate_plan(dict(reversed(list(base.items())))).plan_sha256)
        remove_fill = plan([rect(style={"opacity_percent": 80, "fill": None})])
        self.assertTrue(validate_plan(remove_fill).passed)
        self.assertNotEqual(result.plan_sha256, validate_plan(remove_fill).plan_sha256)
        for incorrect in (
            {**base, "extra": 1}, plan([rect(width="1")]), plan([rect(ignored=True)]),
            plan([rect(), rect()]),
            plan([step("style", "set_style", target={"$ref": "rect", "agent_id": "rect"}, style={"fill": None})]),
            plan([step("scale", "transform_item", target=ref("r"), matrix=[1, 1, 1, 1, 0, 0])]),
        ):
            with self.subTest(value=incorrect):
                self.assertFalse(validate_plan(incorrect).passed)

    def test_reference_resolution_and_dieline_scope(self):
        clean = rect()
        use = step("move", "transform_item", target=ref("rect"), matrix=[1, 0, 0, 1, 4, -2])
        self.assertEqual(issues(validate_plan(plan([use, clean]))), {"unresolved_ref"})
        self.assertTrue(validate_plan(plan([clean, use])).passed)
        dataset = step("data", "apply_dataset_row", dataset_name="SKU 01")
        self.assertIn("unresolved_ref", issues(validate_plan(plan([dataset, {**use, "target": ref("data")}]))))
        scene = good_scene()
        for target in ({"item_uuid": "U-DIE"}, {"agent_id": "die"}, {"agent_id": "group-1"}):
            existing = plan([{**use, "target": target}])
            self.assertIn("dieline_lock", issues(validate_plan(existing, scene=scene)))
            self.assertTrue(validate_plan(existing, scene=scene, authorized_steps=["move"]).passed)
        clear = step("unlock", "set_dieline_lock", target={"agent_id": "die"}, locked=False)
        self.assertIn("dieline_lock", issues(validate_plan(plan([clear]), scene=scene)))
        self.assertIn("dieline_lock", issues(validate_plan(plan([dataset]), scene=scene)))
        aliased = step("group", "group_items", items=[{"agent_id": "die"}, {"item_uuid": "U-DIE"}])
        self.assertIn("duplicate_target", issues(validate_plan(plan([aliased]), scene=scene, authorized_steps=["group"])))
        new_lock = step("lock", "set_dieline_lock", target=ref("rect"), locked=True,
                        recipe={"spot_name": "CutContour", "alternate_cmyk": [0, 100, 0, 0]})
        self.assertTrue(validate_plan(plan([clean, new_lock])).passed)
        self.assertIn("dieline_lock", issues(validate_plan(plan([clean, new_lock, use]))))

    def test_dry_run_catches_tac_white_spot_and_invalid_effect(self):
        for check, style in (
            ("tac", {"fill": {"space": "CMYK", "channels": [90, 90, 80, 80]}}),
            ("white_overprint", {"fill": {"space": "GRAY", "black_percent": 0}, "fill_overprint": True}),
            ("spot_overprint", {"fill": {"space": "SPOT", "name": "CutContour"}}),
        ):
            self.assertIn(check, issues(validate_plan(plan([rect(style=style)]))))
        p = plan([rect(style={"fill": {"space": "GRAY", "black_percent": 0}}),
                  step("op-on", "set_overprint", target=ref("rect"), fill=True)])
        self.assertIn("white_overprint", issues(validate_plan(p)))
        effect = step("fx", "apply_live_effect", target=ref("rect"),
                      effect={"name": "Adobe Round Corners", "radius_pt": -2})
        self.assertEqual(issues(validate_plan(plan([rect(), effect]))), {"schema"})

    def test_typing_and_native_names_of_eight_live_effects(self):
        cases = (
            ({"name": "Adobe Round Corners", "radius_pt": 2.5}, "Adobe Round Corners", {"radius": ("R", "2.5")}),
            ({"name": "Adobe Drop Shadow", "x_pt": 4}, "Adobe Drop Shadow",
             {"blnd": ("I", "1"), "opac": ("R", "0.75"), "horz": ("R", "4"), "pair": ("B", "1")}),
            ({"name": "Adobe Offset Path", "offset_pt": -2, "join": "miter"}, "Adobe Offset Path",
             {"ofst": ("R", "-2"), "jntp": ("I", "2")}),
            ({"name": "Adobe Gaussian Blur", "radius_pt": 2}, "Adobe PSL Gaussian Blur", {"blur": ("R", "2")}),
            ({"name": "Adobe Feather", "radius_pt": 3}, "Adobe Fuzzy Mask", {"Radius": ("R", "3")}),
            ({"name": "Adobe Transform", "copies": 2, "reflect_x": True, "y_pt": 5}, "Adobe Transform",
             {"numCopies": ("I", "2"), "reflectX": ("B", "1"), "moveV_Pts": ("R", "-5")}),
            ({"name": "Adobe Roughen", "size": 4, "smooth": True}, "Adobe Roughen",
             {"size": ("R", "4"), "absoluteness": ("R", "0"), "roundness": ("R", "1")}),
            ({"name": "Adobe Zig Zag", "size": 2, "ridges": 5}, "Adobe Zigzag",
             {"amount": ("R", "2"), "ridges": ("R", "5"), "absoluteness": ("R", "1")}),
        )
        for effect, expected_name, fields in cases:
            with self.subTest(effect=effect["name"]):
                xml = ElementTree.fromstring(live_effect_xml(effect))
                self.assertEqual(xml.attrib, {"name": expected_name})
                words = xml.find("Dict").attrib["data"].split()
                typed = {key: (kind, value) for kind, key, value in zip(words[::3], words[1::3], words[2::3])}
                self.assertEqual(len(words), len(typed) * 3)
                self.assertTrue({"R", "I", "B"}.issuperset(kind for kind, _ in typed.values()))
                for key, value in fields.items():
                    self.assertEqual(typed[key], value)
                with self.assertRaises(ValidationError):
                    live_effect_xml({**effect, "raw_xml": "<untrusted />"})
        with self.assertRaises(ValidationError):
            live_effect_xml({"name": "Adobe Transform", "copies": True})

    def test_compiler_covers_all_operations_is_deterministic_and_escapes_data(self):
        text = '包装 " ;)\\\r\n线\u2028😀'
        steps = [
            rect(),
            step("oval", "create_ellipse", x=0, y=0, width=20, height=20),
            step("label", "create_text", x=2, y=4, contents=text),
            step("style", "set_style", target=ref("rect"), style={"fill": {"space": "CMYK", "channels": [1, 2, 3, 4]}}),
            step("overprint", "set_overprint", target=ref("style"), fill=True),
            step("fx", "apply_live_effect", target=ref("overprint"),
                 effect={"name": "Adobe Round Corners", "radius_pt": 2}),
            step("move", "transform_item", target=ref("fx"), matrix=[1, 0, 0, 1, 4, 2]),
            step("group", "group_items", items=[ref("oval"), ref("rect"), ref("label")]),
            step("clip", "set_clip_mask", group=ref("group"), mask=ref("oval")),
            step("variant", "apply_dataset_row", dataset_name="数据行 01"),
            step("lock", "set_dieline_lock", target=ref("rect"), locked=True),
            step("export", "export_pdfx_preset"),
        ]
        data = plan(steps)
        paths = {kind + "_path": ROOT / name for kind, name in
                 (("source", "source.ai"), ("draft", "draft.ai"), ("output", "proof.pdf"))}
        valid = validate_plan(data)
        self.assertTrue(valid.passed, valid.report())
        script = compile_plan(valid, **paths)
        self.assertEqual(script, compile_plan(validate_plan(copy.deepcopy(data)), **paths))
        self.assertTrue(script.isascii())
        self.assertNotIn("eval(", script)
        self.assertNotIn("=>", script)
        self.assertNotIn("JSON.stringify", script)
        payload = compiled_config(script)
        self.assertEqual(payload["steps"][2]["contents"], text)
        self.assertEqual([entry["op"] for entry in payload["steps"]], [entry["op"] for entry in steps])
        self.assertAlmostEqual(payload["steps"][0]["position_pt"][1], -4 * 72 / 25.4, places=9)
        self.assertIn("R radius 0.2", payload["steps"][5]["effect_xml"]["10"])
        self.assertAlmostEqual(payload["steps"][-1]["pdf"]["bleed_pt"], 3 * 72 / 25.4)


class Phase1JobTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.source = self.root / "source.ai"
        write_print_pdf(self.source)
        self.source_token = DiskToken.capture(self.source)
        self.ledger = self.root / "ledger.sqlite3"
        self.host_lock = threading.Lock()

    def make_plan(self, steps):
        return validate_plan(plan(steps, document_id=str(self.source), expected_revision=self.source_token.sha256))

    def run_plan(self, validated, output, invoke):
        return apply_plan_job(validated, str(output), self.ledger, invoke, self.host_lock)

    def simulate_host(self, script):
        cfg = compiled_config(script)
        self.assertEqual(DiskToken.capture(cfg["draft"]).sha256, self.source_token.sha256)
        self.assertNotEqual(cfg["draft"], cfg["source"])
        write_print_pdf(Path(cfg["output"]))
        return '{"ok":true,"reopened_ai":true,"steps":[]}'

    def test_atomic_pdf_job_retries_without_running_host_twice(self):
        output = self.root / "press.pdf"
        validated = self.make_plan([rect(), step("export", "export_pdfx_preset")])
        applied = self.run_plan(validated, output, self.simulate_host)
        self.assertTrue(applied["passed"], applied)
        self.assertEqual(applied["job"]["state"], "published")
        self.assertTrue(applied["print_verification"]["drc"]["passed"])
        self.assertTrue(applied["print_verification"]["icc"]["passed"])
        self.assertEqual(DiskToken.capture(self.source), self.source_token)
        self.assertEqual(list(self.root.glob(".illustrator-plan-*")), [])
        replay = self.run_plan(validated, output, lambda _: self.fail("A replay must bypass Illustrator"))
        self.assertEqual(replay["job"]["output"], applied["job"]["output"])
        with self.assertRaises(IdempotencyConflictError):
            self.run_plan(validated, self.root / "another.pdf", self.simulate_host)
        readback = JobLedger.inspect(self.ledger, CALLER_SCOPE, validated.plan.operation_key)
        self.assertEqual(readback.state, "published")
        output.write_bytes(b"unexpected replacement")
        changed = self.run_plan(validated, output, lambda _: self.fail("A replay must bypass Illustrator"))
        self.assertFalse(changed["passed"])
        self.assertIn("published artifact has changed", changed["job"]["output_error"])

    def test_inflight_cancel_discards_completed_native_copy(self):
        output = self.root / "edit.ai"
        validated = self.make_plan([rect()])
        started = threading.Event()
        resume = threading.Event()

        def invoke(script):
            started.set()
            if not resume.wait(10):
                raise TimeoutError("Waited too long for the test cancellation")
            return self.simulate_host(script)

        with ThreadPoolExecutor(1) as pool:
            job = pool.submit(self.run_plan, validated, output, invoke)
            try:
                self.assertTrue(started.wait(10))
                cancelled = JobLedger(self.ledger).cancel(CALLER_SCOPE, validated.plan.operation_key)
                self.assertEqual(cancelled.cancellation, CancelState.AWAITING_HOST)
            finally:
                resume.set()
            result = job.result(timeout=10)
        self.assertFalse(result["passed"])
        self.assertEqual(result["job"]["cancellation"], CancelState.STOPPED_BETWEEN_STEPS)
        self.assertFalse(output.exists())
        self.assertEqual(list(self.root.glob(".illustrator-plan-*")), [])
        self.assertEqual(DiskToken.capture(self.source), self.source_token)

    def test_native_failure_and_source_conflict_cannot_publish(self):
        validated = self.make_plan([rect()])
        output = self.root / "edit.ai"
        failure = self.run_plan(validated, output, lambda _: '{"ok":false,"rolled_back":true,'
                                                            '"failed_step":"rect","error":"injected"}')
        self.assertIn("Illustrator step rect", failure["error"])
        self.assertFalse(output.exists())
        self.assertEqual(list(self.root.glob(".illustrator-plan-*")), [])
        stale = validate_plan(plan([rect()], document_id=str(self.source), operation_key="stale-revision"))
        refused = self.run_plan(stale, output, lambda _: self.fail("A stale revision must bypass Illustrator"))
        self.assertFalse(refused["passed"])
        self.assertIn("REVISION_CONFLICT", refused["error"])
        self.assertEqual(DiskToken.capture(self.source), self.source_token)


class Phase1MCPTests(unittest.IsolatedAsyncioTestCase):
    async def test_real_stdio_lists_all_tools_and_executes_offline_chain(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            ledger = root / "jobs.sqlite3"
            source = root / "original.pdf"
            output = root / "press.pdf"
            manifest = root / "handoff.json"
            write_print_pdf(source)
            server = StdioServerParameters(command=sys.executable, args=["-B", str(ROOT / "illustrator_mcp.py")],
                                           cwd=ROOT, env={"ILLUSTRATOR_JOB_LEDGER": str(ledger)})
            async with stdio_client(server) as (ingress, egress):
                async with ClientSession(ingress, egress, read_timeout_seconds=20) as session:
                    initialized = await session.initialize()
                    self.assertEqual(initialized.server_info.name, "illustrator-local")
                    tools = {tool.name: tool for tool in (await session.list_tools()).tools}
                    phase23 = {"ai_query_scene", "ai_batch_produce", "ai_clean_svg_or_audit_reimport",
                               "ai_recolor_from_tokens", "ai_native_bridge_status"}
                    self.assertEqual(set(tools), NAMES | PHASE1_TOOLS.keys() | phase23)
                    self.assertEqual(len(tools), 31)
                    for name, readonly in PHASE1_TOOLS.items():
                        self.assertEqual(tools[name].annotations.read_only_hint, readonly)
                        self.assertEqual(tools[name].output_schema["type"], "object")

                    async def call(name, args):
                        response = await session.call_tool(name, args)
                        self.assertFalse(response.is_error, response)
                        self.assertIsInstance(response.structured_content, dict)
                        return response.structured_content

                    catalog = await call("ai_discover_ops", {})
                    operations = catalog["plan_schema"]["properties"]["ops"]["items"]["discriminator"]["mapping"]
                    self.assertEqual(set(operations), {
                        "create_rect", "create_ellipse", "create_text", "set_style", "set_overprint",
                        "set_dieline_lock", "apply_live_effect", "transform_item", "group_items",
                        "set_clip_mask", "apply_dataset_row", "export_pdfx_preset",
                        "boolean_pathfinder", "offset_path", "create_repeat", "apply_variable_stroke_profile",
                        "edit_text_style_ate", "recolor_swatches", "relink_or_embed_image", "image_trace_expand",
                        "manage_blend_or_envelope",
                    })
                    self.assertTrue((await call("ai_plan_and_validate", {"plan": plan([rect()])}))["passed"])
                    rejected = await call("ai_apply_plan", {"plan": plan([rect(width=-1)]),
                                                           "output_path": str(root / "bad.ai")})
                    self.assertFalse(rejected["passed"])
                    self.assertFalse((await call("ai_job_status", {"operation_key": "missing"}))["found"])
                    self.assertFalse(ledger.exists())
                    key = "queued-job"
                    JobLedger(ledger).accept(CALLER_SCOPE, key, {"fixture": True})
                    self.assertEqual((await call("ai_job_status", {"operation_key": key}))["state"], "accepted")
                    self.assertEqual((await call("ai_job_cancel", {"operation_key": key}))["cancellation"],
                                     "queued_cancelled")

                    self.assertTrue((await call("ai_prepress_drc", {"snapshot": good_scene()}))["passed"])
                    inked = await call("ai_embed_pdfx_icc", {
                        "source_pdf": str(source), "output_pdf": str(output),
                        "icc_profile": "JapanColor2001Coated.icc", "condition": "Japan Color 2001 Coated",
                        "condition_id": "JC200103",
                    })
                    self.assertTrue(inked["verification"]["passed"])
                    write_handoff(manifest, root, {output.name: {"pypdf": "6.21.4"}})
                    checked = await call("ai_verify_deliverable", {"pdf_path": str(output),
                                                                  "manifest_path": str(manifest)})
                    self.assertTrue(checked["passed"], checked)
                    self.assertEqual(checked["pdfx"]["output_intents"][0]["icc"]["sha256"], inked["icc_sha256"])
                    mismatch = root / "unrelated.json"
                    write_handoff(mismatch, root, {source.name: {"pypdf": "6.21.4"}})
                    checked = await call("ai_verify_deliverable", {"pdf_path": str(output),
                                                                  "manifest_path": str(mismatch)})
                    self.assertFalse(checked["passed"])
                    diff = await call("ai_render_diff", {"reference_pdf": str(source), "candidate_pdf": str(output)})
                    self.assertEqual(diff["changed_pixels"], 0)
