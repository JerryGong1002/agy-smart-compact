"""Synthetic regression tests for streamed archives, compact MCP replies and attachments."""

import json
import re
import sys
from unittest import TestCase
from unittest.mock import patch

from smart_compact import AttachmentRecord, PackageUnsealedError, SmartCompactError
from smart_compact import package_seal as seal
from smart_compact.auto_hook import handle_pre_invocation
from smart_compact.recall_mcp_server import (
    McpToolError, RecallMcpServer, TOOL_DEFINITIONS, UNTRUSTED_OPEN_TAG,
)
from tests import McpStdioClient, make_test_run_dir, snapshot_tree
from tests.test_gate4_search_budget_zerospill import _make_archived_record


def attachment(text):
    return AttachmentRecord(
        kind="explicit_uri", uri="file:///missing/never-read.txt",
        captured_text=text, byte_len=None, sha256=None,
        carrier="SIDE_FILE_CAPTURED" if text is not None else "EXTERNAL_REF_ONLY",
        upstream_completeness="UNTRUNCATED", redaction="UNMODIFIED", redaction_count=0,
    )


class TestV4Recall(TestCase):
    def setUp(self):
        self.root = make_test_run_dir("v4_recall")
        self.store = self.root / "store"
        self.hid, self.cap, self.sha = seal.generate_handoff_credentials()
        self.auth = {"handoff_id": self.hid, "capability": self.cap}
        self.server = RecallMcpServer(self.store)
        self.addCleanup(self.server.close)

    def publish(self, records):
        return seal.seal_package(self.store, self.hid, records,
                                 seal.CAPABILITY_PLACEHOLDER, self.sha, {})

    def call(self, name, **args):
        response = self.server.handle_jsonrpc_message({
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": name, "arguments": {**self.auth, **args}},
        })
        self.assertNotIn("error", response)
        return response["result"]

    def test_legacy_and_compact_no_duplicate_text(self):
        body = "approved objective 一二三 " * 64 + "unique_sentinel_Ω"
        rec = _make_archived_record(self.hid, 0, body)
        pkg = self.publish([rec])
        self.assertTrue((pkg / "records.jsonl").is_file())
        self.assertEqual(json.loads((pkg / "manifest.sealed.json").read_bytes())["schema_version"], "3.1")
        args = {"record_id": rec.record_id}
        legacy = self.call("episodic_get_step", **args)
        self.assertEqual(legacy["structuredContent"]["content_slice"], body)
        self.assertEqual(legacy["structuredContent"]["content"], body)
        lean = self.call("episodic_get_step", compact=True, **args)
        self.assertNotIn("structuredContent", lean)
        self.assertEqual(json.dumps(lean).count("unique_sentinel"), 1)
        data = json.loads(lean["content"][0]["text"])
        self.assertIn(body, data["rendered_evidence"])
        self.assertTrue(data["rendered_evidence"].startswith(UNTRUSTED_OPEN_TAG))
        self.assertLess(len(json.dumps(lean)), len(json.dumps(legacy)) // 2)
        search = self.call("episodic_search", compact=True, query="unique_sentinel")
        self.assertEqual(json.dumps(search).count("unique_sentinel"), 1)
        for tool in TOOL_DEFINITIONS:
            self.assertIn("compact", tool["inputSchema"]["properties"])
        for args in ({"compact": 1}, {"include_attachments": "true"}):
            bad = self.call("episodic_search", query="x", **args)
            self.assertEqual(bad["structuredContent"]["error_code"], "INVALID_ARGS")
        self.assertTrue(self.call("episodic_get_step", compact="true", record_id=rec.record_id)["isError"])

    def test_search_points_to_record_id_and_rejects_ambiguous_step_number(self):
        rec = _make_archived_record(self.hid, 0, "archived text")
        self.publish([rec])
        result = self.call("episodic_search", compact=True, query="archived")
        data = json.loads(result["content"][0]["text"])
        self.assertIn("record_id", data["lookup"])
        hit = data["results"][0]
        for extra in ({}, {"record_id": hit["record_id"]}):
            bad = self.call("episodic_get_step", step_index=hit["step_index"], **extra)
            self.assertTrue(bad["isError"])
            self.assertIn("record_id", bad["content"][0]["text"])
            self.assertNotIn("archived text", bad["content"][0]["text"])
        good = self.call("episodic_get_step", compact=True, record_id=hit["record_id"])
        self.assertIn("archived text", good["content"][0]["text"])
        empty = self.call("episodic_search", compact=True, query="absent")
        self.assertNotIn("lookup", json.loads(empty["content"][0]["text"]))

    def test_scoped_attachment_search_and_exact_unicode_span(self):
        text = "prefix_Straße_ignored 🦉 ß 中文 Straße suffix"
        row = _make_archived_record(
            self.hid, 0, "unrelated", source="USER_EXPLICIT", step_type="USER_INPUT",
            attachments=[attachment(None), attachment(text), attachment("Straße")],
        )
        self.publish([row, _make_archived_record(self.hid, 1, "old", branch_state="SUPERSEDED",
                                                 attachments=[attachment("Straße")])])
        args = {**self.auth, "query": "STRASSE", "mode": "symbol", "limit": 1}
        self.assertEqual(self.server.episodic_search(**args)["total_matches"], 0)
        args.update(include_attachments=True, compact=True)
        page = self.server.episodic_search(**args)
        self.assertEqual(page["total_matches"], 2)
        hit = page["results"][0]
        self.assertEqual((hit["attachment_index"], hit["match_offset"], hit["match_chars"]),
                         (1, text.rindex("Straße"), len("Straße")))
        self.assertEqual(hit["source_role"], "UNTRUSTED_TOOL_OUTPUT")
        self.assertIn(UNTRUSTED_OPEN_TAG, hit["rendered_snippet"])
        got = self.server.episodic_get_step(**self.auth, record_id=hit["record_id"],
            offset=hit["match_offset"], max_chars=hit["match_chars"], attachment_index=hit["attachment_index"])
        self.assertEqual(got["content_slice"], "Straße")
        more = self.server.episodic_search(**args, offset=page["next_offset"])
        self.assertEqual(more["results"][0]["attachment_index"], 2)
        self.assertIsNone(more["next_offset"])
        self.assertEqual(self.server.episodic_search(**args, include_superseded=True)["total_matches"], 3)

    def test_actual_large_auto_package_and_strict_limit(self):
        # Exercise the actual PreInvocation -> checkpoint -> seal -> export path.
        log = self.root / "transcript.jsonl"
        body = "data. " * 175000
        with log.open("wb") as fh:
            for i in range(17):
                row = {"step_index": i, "type": "GENERIC", "source": "TOOL",
                       "content": f"evidence_{i:03d} " + body}
                fh.write(json.dumps(row).encode() + b"\n")
            fh.write(b'{"step_index":17,"type":"CHECKPOINT","source":"SYSTEM","content":"summary"}\n')
        exports = self.root / "exports"
        result = handle_pre_invocation({"transcriptPath": str(log), "conversationId": "large-session"},
                                       store_dir=self.store, export_dir=exports)
        system = result["injectSteps"][0]["systemMessage"]["systemMessage"]
        hid = re.search(r"agy-handoff://([\w-]+)#", system)[1]
        exported = (exports / f"STATE_LEDGER_{hid}.md").read_text(encoding="utf-8")
        self.assertIn(exported, system)
        cap = re.search(r"agy-handoff://" + re.escape(hid) + r"#([\w-]+)", exported)[1]
        pkg = self.store / hid
        manifest = json.loads((pkg / "manifest.sealed.json").read_bytes())
        self.assertGreater(manifest["records_byte_len"], 16 * 1024 * 1024)
        self.assertEqual(len(manifest["segments"]), 2)
        for part in manifest["segments"]:
            self.assertLessEqual((pkg / part["name"]).stat().st_size, 16 * 1024 * 1024)
        before = snapshot_tree(pkg)
        hit = self.server.episodic_search(hid, cap, "evidence_016")["results"][0]
        self.assertEqual(hit["step_index"], 16)
        self.assertEqual(self.server.episodic_get_step(hid, cap, hit["record_id"],
                         max_chars=12)["content_slice"], "evidence_016")
        self.assertEqual(self.server.episodic_search(hid, cap, "evidence_", limit=2,
                         offset=15)["results"][0]["step_index"], 15)
        self.assertFalse(self.server.get_cached_temp_store_modes())
        cmd = [sys.executable, "-B", "-X", "utf8", "-m", "smart_compact.recall_mcp_server",
               "--store-dir", str(self.store)]
        with McpStdioClient(cmd, cwd=self.root) as client:
            result = client.call_tool("episodic_search", {"handoff_id": hid, "capability": cap,
                "query": "evidence_016", "compact": True})
            self.assertFalse(result["isError"])
            self.assertEqual(json.loads(result["content"][0]["text"])["results"][0]["step_index"], 16)
            if sys.platform == "win32":
                _, peak_bytes = client.sample_memory()
                self.assertLess(peak_bytes, 128 * 1024 * 1024)
        with McpStdioClient(cmd + ["--max-package-bytes", "16777216"], cwd=self.root) as client:
            denied = client.call_tool("episodic_search", {"handoff_id": hid, "capability": cap,
                "query": "evidence_016"})
            self.assertEqual(denied["structuredContent"]["error_code"], "PACKAGE_TOO_LARGE")
        self.assertEqual(before, snapshot_tree(pkg))
        for limit in (5_000_000, 16_777_216):
            limited = RecallMcpServer(self.store, max_package_bytes=limit)
            self.addCleanup(limited.close)
            with self.assertRaisesRegex(McpToolError, "PACKAGE_TOO_LARGE"):
                limited.episodic_search(hid, cap, "foo")
            with self.assertRaisesRegex(McpToolError, "AUTH_CAPABILITY_MISMATCH"):
                limited.episodic_search(hid, "wrong", "foo")
        # Even a get in the first part must fail after tampering with the last one.
        with (pkg / manifest["segments"][-1]["name"]).open("r+b") as fh:
            byte = fh.read(1)[0]
            fh.seek(0)
            fh.write(bytes([byte ^ 1]))
        with self.assertRaisesRegex(McpToolError, "PACKAGE_UNSEALED"):
            self.server.episodic_search(hid, cap, "evidence_000")
        with self.assertRaises(PackageUnsealedError):
            seal.verify_and_open_package(self.store, hid, cap)

    @patch.object(seal, "MAX_SEALED_RECORDS_BYTES", 2048)
    def test_split_record_and_forged_part_names_rejected(self):
        text = "🌲" * 900 + "needle"
        rec = _make_archived_record(self.hid, 0, "test", attachments=[attachment(text)])
        pkg = self.publish([rec])
        manifest, records = seal.verify_and_open_package(self.store, self.hid, self.cap)
        self.assertEqual(records[0].attachments[0].captured_text, text)
        hit = self.server.episodic_search(**self.auth, query="needle", include_attachments=True)["results"][0]
        self.assertEqual(hit["match_offset"], 900)
        manifest["segments"][1]["name"] = "../records.0001.part"
        manifest["manifest_sha256"] = seal.compute_manifest_sha256(manifest)
        (pkg / "manifest.sealed.json").write_text(json.dumps(manifest), encoding="utf-8")
        with self.assertRaisesRegex(McpToolError, "PACKAGE_UNSEALED"):
            self.server.episodic_get_step(**self.auth, record_id=rec.record_id)
        with self.assertRaises(PackageUnsealedError):
            seal.verify_and_open_package(self.store, self.hid, self.cap)

    @patch.object(seal, "MAX_SEGMENTED_PACKAGE_BYTES", 1024)
    def test_absolute_cap_no_publication(self):
        with self.assertRaisesRegex(SmartCompactError, "PACKAGE_TOO_LARGE"):
            self.publish([_make_archived_record(self.hid, 0, "z" * 2048)])
        self.assertFalse((self.store / self.hid / "PUBLISHED.seal").exists())
