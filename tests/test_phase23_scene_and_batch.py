import hashlib
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from zipfile import ZipFile

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from PIL import Image

from backends.batch_production import (
    FILES, MANIFEST, HostOutcomeUnknown, VariantRejected, run_batch, submit_batch,
)
from core.batch_jobs import BatchLedger
from core.session import DiskToken, RevisionConflictError
from core.wal import IdempotencyConflictError
from phase1_fixtures import write_print_pdf
from scene.graph import RetainedScenes, SceneGraph
from verify.pdfx_checker import check_pdfx
from verify.pdfx_icc import resolve_icc_profile

ROOT = Path(__file__).resolve().parents[1]


def inventory():
    return {
        "document_id": "phase23.ai", "revision": "a" * 64,
        "artboards": [{"index": 0, "name": "Box", "bounds": [0, 0, 499, 80]},
                      {"index": 1, "name": "Sleeve", "bounds": [500, 0, 999, 80]}],
        "protected_items": [{"agent_id": "die"}],
        "items": [
            {"agent_id": "group", "kind": "group", "layer_path": ["Packaging", "Graphics"], "bounds": [0, 0, 999, 80]},
            {"agent_id": "die", "kind": "mask", "item_uuid": "uuid-die",
             "human_name": "Cut outline", "parent": {"agent_id": "group"}, "bounds": [9, 9, 17, 17],
             "stroke": {"space": "SPOT", "name": "CutContour"}, "stroke_width_pt": 0.25},
            *({"agent_id": f"id-{index:04d}", "item_uuid": f"item-{index:04d}", "parent": {"agent_id": "group"},
               "human_name": f"SKU {index:04d}", "kind": "text" if index % 2 == 0 else "path",
               "bounds": [index, 30, index + 0.5, 38]} for index in range(1000)),
        ],
    }


class SceneTests(unittest.TestCase):
    def test_retained_1002_art_nodes_pagination_spatial_and_layers(self):
        retained = RetainedScenes()
        graph = retained.retain(inventory())
        selector = {"layer": "/Packaging/Graphics", "name_regex": "^SKU 0[5-9]", "kind": "text",
                    "artboard_index": 1, "bbox": [520, 31, 999, 37], "dieline_locked": False}
        cursor, rows = None, []
        while True:
            page = retained.get(graph.revision_etag).query(selector, limit=37, cursor=cursor, revision_etag=graph.revision_etag)
            self.assertEqual(page["hierarchy"][0]["layer_paths"], [("Packaging", "Graphics")])
            self.assertEqual(page["hierarchy"][0]["name"], "Sleeve")
            self.assertTrue(all(row["parent"] == {"agent_id": "group"} for row in page["items"]))
            rows.extend(page["items"])
            cursor = page["next_cursor"]
            self.assertEqual(page["has_more"], cursor is not None)
            if cursor is None:
                break
        self.assertEqual([row["agent_id"] for row in rows], [f"id-{i:04d}" for i in range(520, 1000, 2)])
        self.assertEqual(rows[0]["item_uuid"], "item-0520")
        self.assertEqual(rows[0]["document_id"], "phase23.ai")
        die = graph.query({"spot_ink": " cutcontour ", "dieline_locked": True, "kind": "mask"})["items"]
        self.assertEqual([item["agent_id"] for item in die], ["die"])
        self.assertEqual(die[0]["style_summary"]["spot_inks"], ("CutContour",))
        cursor = graph.query(limit=1)["next_cursor"]
        with self.assertRaisesRegex(ValueError, "another selector"):
            graph.query({"kind": "path"}, cursor=cursor)
        changed = inventory() | {"revision": "b" * 64}
        with self.assertRaises(RevisionConflictError):
            retained.retain(changed).query(cursor=cursor)
        with self.assertRaisesRegex(ValueError, "regex"):
            graph.query({"name_regex": r"(a)\1"})


class BatchTests(unittest.TestCase):
    def setup_fixture(self, root):
        source = root / "template.ai"
        baseline = root / "native.pdf"
        write_print_pdf(source)
        write_print_pdf(baseline)
        params = {"operation_key": "batch-test", "source_ai": str(source), "output_path": str(root / "supplier.zip"),
                  "expected_revision": DiskToken.capture(source).sha256, "proof_pixels": 64}
        return params, baseline

    def test_300_variants_after_failure_and_inflight_cancellation_reopen_from_wal(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            config, baseline = self.setup_fixture(root)
            ledger_path = root / "wal.sqlite3"
            csv_path = root / "variants.csv"
            csv_path.write_text("variant_id,dataset_name\n" + "".join(
                f"SKU-{i:03d},Variation {i}\n" for i in range(1, 301)), encoding="utf-8")
            config["data_path"] = str(csv_path)
            produced, cleanup, observed = [], [], []
            link = root / "photo.tif"
            link.write_bytes(b"local image fixture")

            def producer(task):
                number = int(task.dataset_name.split()[-1])
                produced.append(number)
                self.assertEqual(DiskToken.capture(task.draft).sha256, config["expected_revision"])
                if number == 120:
                    raise VariantRejected("injected variant 120 failure")
                if number == 151:
                    contender = run_batch(ledger_path, "batch-test", lambda _: self.fail("a second runner entered"))
                    self.assertTrue(contender["batch"]["host_in_flight"])
                    observed.append(BatchLedger(ledger_path).cancel_batch("batch-test").cancellation)
                shutil.copyfile(task.draft, task.editable)
                shutil.copyfile(baseline, task.native_pdf)
                return {"reopened_ai": True, "illustrator_version": "contract-fixture",
                        "links": [str(link)], "fonts": ["IllustrationFont"]}

            memory = lambda: {"worker_rss_bytes": 100, "illustrator_rss_bytes": 200, "illustrator_processes": 1}
            hooks = {"cleanup_hook": lambda: cleanup.append(len(produced)), "memory_sampler": memory}
            paused = submit_batch(config, ledger_path, producer, **hooks)
            self.assertEqual(observed, ["awaiting_host"])
            self.assertEqual(paused["cancellation"], "stopped_between_steps")
            self.assertEqual(paused["batch"]["processed"], 151)
            self.assertEqual(paused["batch"]["failed"], 1)
            self.assertFalse(Path(config["output_path"]).exists())
            self.assertEqual(paused["batch"]["failures"][0]["variant_id"], "SKU-120")
            csv_path.unlink()  # Resume uses the request frozen in WAL.
            finished = run_batch(ledger_path, "batch-test", producer, resume=True, **hooks)
            self.assertEqual(produced, list(range(1, 301)))
            self.assertEqual(cleanup, list(range(25, 301, 25)))
            self.assertEqual(finished["state"], "published")
            self.assertEqual(finished["batch"]["failed"], 1)
            self.assertEqual(finished["batch"]["produced"], 299)
            self.assertEqual([row["processed"] for row in finished["batch"]["memory_samples"]], cleanup)
            self.assertTrue(all(row["cleanup_invoked"] and row["after_cleanup"] == memory()
                                for row in finished["batch"]["memory_samples"]))
            self.assertEqual(BatchLedger(ledger_path).cancel_batch("batch-test").cancellation, "already_published")
            self.assertEqual(run_batch(ledger_path, "batch-test", producer, resume=True)["batch"]["processed"], 300)
            self.assertFalse(list(root.glob(".illustrator-batch-*")))
            with ZipFile(config["output_path"]) as archive:
                manifest = json.loads(archive.read(MANIFEST))
                self.assertEqual(manifest["schema"], "desktop-handoff-icd/v1")
                self.assertEqual(len(manifest["artifacts"]), 299 * len(FILES) + 1)
                self.assertFalse(any("SKU-120/" in member for member in archive.namelist()))
                inventory_names = {row["path"] for row in manifest["artifacts"]}
                self.assertEqual(inventory_names | {MANIFEST}, set(archive.namelist()))
                for row in manifest["artifacts"]:
                    self.assertEqual(hashlib.sha256(archive.read(row["path"])).hexdigest(), row["sha256"])
                for name in FILES:
                    self.assertIn("variants/SKU-300/" + name, archive.namelist())
                with archive.open("variants/SKU-300/screen-proof.png") as handle, Image.open(handle) as proof:
                    self.assertEqual(max(proof.size), 64)
                output = root / "checked.pdf"
                output.write_bytes(archive.read("variants/SKU-300/print.pdf"))
                fonts = json.loads(archive.read("variants/SKU-300/fonts.json"))
                links = json.loads(archive.read("variants/SKU-300/links.json"))
                self.assertEqual(fonts["fonts"][0]["postscript_name"], "IllustrationFont")
                self.assertFalse(fonts["fonts"][0]["redistributed"])
                self.assertEqual(links["links"][0]["sha256"], DiskToken.capture(link).sha256)
            verification = check_pdfx(output, require_bleed=True, use_pdfium=True)
            self.assertTrue(verification["passed"])
            icc = resolve_icc_profile("JapanColor2001Coated.icc")
            self.assertEqual(verification["output_intents"][0]["icc"]["sha256"], DiskToken.capture(icc).sha256)

    def test_queued_cancel_json_input_and_no_retry_for_unknown_host(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            config, _ = self.setup_fixture(root)
            source = root / "rows.json"
            source.write_text('[{"variant_id":"A","dataset_name":"A"}]', encoding="utf-8")
            config["data_path"] = str(source)
            ledger_path = root / "jobs.sqlite3"
            producer = lambda _: self.fail("The cancelled variant unexpectedly ran")
            queued = submit_batch(config, ledger_path, producer, queue_only=True)
            self.assertEqual(queued["state"], "accepted")
            ledger = BatchLedger(ledger_path)
            self.assertEqual(ledger.cancel_batch("batch-test").cancellation, "queued_cancelled")
            run_batch(ledger_path, "batch-test", producer)
            with self.assertRaises(IdempotencyConflictError):
                submit_batch(config | {"proof_pixels": 128}, ledger_path, producer, queue_only=True)

            def disconnected(_):
                raise HostOutcomeUnknown("simulated host pipe disconnected")

            blocked = run_batch(ledger_path, "batch-test", disconnected, resume=True)
            self.assertEqual(blocked["state"], "needs_reconcile")
            self.assertEqual(blocked["batch"]["processed"], 0)
            self.assertEqual(run_batch(ledger_path, "batch-test", producer, resume=True)["state"], "needs_reconcile")
            self.assertEqual(ledger.cancel_batch("batch-test").cancellation, "awaiting_host")

    def test_memory_watermark_stops_at_checkpoint_and_fresh_sample_resumes(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            config, baseline = self.setup_fixture(root)
            config.update(rows=[{"variant_id": name, "dataset_name": name} for name in ["A", "B"]],
                          sample_every=1, memory_limit_mib=1)
            seen = []

            def producer(task):
                seen.append(task.dataset_name)
                shutil.copyfile(task.draft, task.editable)
                shutil.copyfile(baseline, task.native_pdf)
                return {"reopened_ai": True, "illustrator_version": "fixture", "links": [], "fonts": []}

            def rss(n):
                return {"worker_rss_bytes": n, "illustrator_rss_bytes": None, "illustrator_processes": 0}

            ledger = root / "jobs.sqlite3"
            progress = submit_batch(config, ledger, producer, memory_sampler=lambda: rss(2 << 20))
            self.assertEqual(progress["paused"], "memory_high_water")
            self.assertEqual(seen, ["A"])
            resumed = run_batch(ledger, "batch-test", producer, resume=True, memory_sampler=lambda: rss(100))
            self.assertTrue(resumed["passed"])
            self.assertEqual(seen, ["A", "B"])


class Phase23StdioTests(unittest.IsolatedAsyncioTestCase):
    async def test_catalog_and_read_only_pages_through_stdio(self):
        with tempfile.TemporaryDirectory() as temp:
            cwd = Path(temp)
            snapshot = cwd / "scene.json"
            snapshot.write_text(json.dumps(inventory()), encoding="utf-8")
            server = StdioServerParameters(command=sys.executable, args=["-B", str(ROOT / "illustrator_mcp.py")],
                                           cwd=ROOT, env={"ILLUSTRATOR_JOB_LEDGER": str(cwd / "ledger.sqlite3")})
            async with stdio_client(server) as (ingress, egress):
                async with ClientSession(ingress, egress, read_timeout_seconds=20) as session:
                    await session.initialize()
                    tools = {tool.name: tool for tool in (await session.list_tools()).tools}
                    self.assertEqual(len(tools), 31)
                    for name, readonly in {"ai_query_scene": True, "ai_batch_produce": False,
                                           "ai_clean_svg_or_audit_reimport": False, "ai_recolor_from_tokens": False,
                                           "ai_native_bridge_status": True}.items():
                        self.assertEqual(tools[name].annotations.read_only_hint, readonly)
                    selector = {"bbox": [600, 31, 800, 38], "artboard_index": 1}
                    response = await session.call_tool("ai_query_scene", {"snapshot_path": str(snapshot),
                                                                          "limit": 1, "selector": selector})
                    self.assertFalse(response.is_error, response)
                    page = response.structured_content
                    self.assertEqual([r["agent_id"] for r in page["items"]], ["group"])
                    response = await session.call_tool("ai_query_scene", {"revision_etag": page["revision_etag"],
                        "cursor": page["next_cursor"], "selector": selector, "limit": 2})
                    self.assertFalse(response.is_error, response)
                    self.assertEqual([r["agent_id"] for r in response.structured_content["items"]], ["id-0600", "id-0601"])
                    bridge = await session.call_tool("ai_native_bridge_status", {})
                    self.assertFalse(bridge.is_error, bridge)
                    self.assertIn("writes_blocked", bridge.structured_content)
