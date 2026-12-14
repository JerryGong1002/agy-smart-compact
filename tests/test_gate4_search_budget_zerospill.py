"""Gate 4: Unicode dual-route search, pagination, 3,500-token deterministic budget & P2 evidence folding, PRAGMA temp_store=2, Peak RSS, zero temp-file spills, and static zero-delete AST scan."""

from __future__ import annotations

import ast
import inspect
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
from typing import Any
from unittest import TestCase, skipUnless

from tests import (
    DirectoryChangeMonitor,
    McpStdioClient,
    REPO_ROOT,
    make_test_run_dir,
    snapshot_tree,
)


def _make_archived_record(
    handoff_id: str,
    seq_no: int,
    content: str,
    *,
    step_index: int | None = None,
    branch_state: str = "ACTIVE",
    source: str = "MODEL",
    step_type: str = "PLANNER_RESPONSE",
    tool_calls: list[dict] | None = None,
    upstream_completeness: str = "UNTRUNCATED",
    attachments: list | None = None,
):
    from smart_compact.models import ArchivedRecord

    return ArchivedRecord(
        record_id=f"{handoff_id}:r{seq_no:04d}",
        seq_no=seq_no,
        step_index=seq_no if step_index is None else step_index,
        epoch_id=0,
        branch_state=branch_state,
        pairing_state="PAIR_VERIFIED",
        source=source,
        step_type=step_type,
        created_at="2026-11-18T04:20:00Z",
        content=content,
        thinking=None,
        tool_calls=tool_calls or [],
        input_tokens=100,
        cache_read_tokens=0,
        output_tokens=50,
        carrier="INLINE_FULL",
        upstream_completeness=upstream_completeness,
        redaction="UNMODIFIED",
        redaction_count=0,
        provenance={"compact_line": seq_no + 1},
        attachments=attachments or [],
    )


def _extract_mcp_json(tool_result: dict[str, Any]) -> dict[str, Any]:
    if "structuredContent" in tool_result and isinstance(tool_result["structuredContent"], dict):
        return tool_result["structuredContent"]
    content_blocks = tool_result.get("content", [])
    for block in content_blocks:
        if isinstance(block, dict) and block.get("type") == "text":
            txt = block.get("text", "").strip()
            if txt.startswith("{"):
                return json.loads(txt)
    raise AssertionError(f"Expected JSON payload in MCP tool result, got: {tool_result}")


def _extract_hits(payload: dict[str, Any]) -> list[dict[str, Any]]:
    for key in ("matches", "results", "items", "hits"):
        if key in payload and isinstance(payload[key], list):
            return payload[key]
    raise AssertionError(f"Could not find matches list in search payload: {payload}")


class TestGate4SearchBudgetZeroSpill(TestCase):
    """Release Gate 4: Unicode search consistency, pagination, token budget waterfall, and zero-spill/zero-delete verification."""

    def test_unicode_casefold_short_long_symbol_and_fts_injection(self) -> None:
        from smart_compact.models import AttachmentRecord
        from smart_compact.package_seal import (
            CAPABILITY_PLACEHOLDER,
            generate_handoff_credentials,
            seal_package,
        )

        run_dir = make_test_run_dir("gate4_unicode_search")
        store_dir = run_dir / "store"
        temp_dir = run_dir / "private_temp"
        store_dir.mkdir(parents=True, exist_ok=True)
        temp_dir.mkdir(parents=True, exist_ok=True)

        hid, cap, sha = generate_handoff_credentials()
        side_att = AttachmentRecord(
            kind="step_output",
            uri="file:///session/.system_generated/steps/6/output.txt",
            captured_text="Side-file payload line 1\nSide-file payload line 2 with 回收站 detail.",
            byte_len=74,
            sha256="b" * 64,
            carrier="SIDE_FILE_CAPTURED",
            upstream_completeness="UNTRUNCATED",
            redaction="UNMODIFIED",
            redaction_count=0,
        )
        records = [
            _make_archived_record(
                hid,
                0,
                "Die Straße nach Berlin ist offen.",
                source="USER_EXPLICIT",
                step_type="USER_INPUT",
            ),
            _make_archived_record(hid, 1, "Lowercase strasse ascii entry."),
            _make_archived_record(hid, 2, "Worker state is IDLE right now."),
            _make_archived_record(hid, 3, "Variables id_value and idle_timeout and KIDDING."),
            _make_archived_record(hid, 4, "Standalone identifier id equals 42."),
            _make_archived_record(hid, 5, "我们需要测试上下文压缩与按需召回能力。"),
            _make_archived_record(
                hid,
                6,
                "所有清理必须走系统回收站而非直接删除。",
                attachments=[side_att],
            ),
            _make_archived_record(
                hid,
                7,
                'Literal FTS syntax test: "foo" OR NEAR(a b) AND bar* ^baz -qux',
            ),
            _make_archived_record(
                hid,
                8,
                "SUPERSEDED_GHOST_TOKEN_9999 should stay hidden by default.",
                branch_state="SUPERSEDED",
            ),
        ]

        tpl = f"# STATE LEDGER ({hid})\n`agy-handoff://{hid}#{CAPABILITY_PLACEHOLDER}`\n"
        seal_package(store_dir, hid, records, tpl, sha, {"gate": 4})

        cmd = [
            sys.executable,
            "-X",
            "utf8",
            "-m",
            "smart_compact.recall_mcp_server",
            "--store-dir",
            str(store_dir),
        ]
        env = {"TEMP": str(temp_dir), "TMP": str(temp_dir), "TMPDIR": str(temp_dir)}
        with McpStdioClient(cmd, cwd=run_dir, env=env) as client:
            client.request(
                "initialize",
                {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "gate4-search", "version": "1.0"},
                },
            )
            client.notify("notifications/initialized")

            def _search_ids(query: str, **kwargs: Any) -> list[str]:
                args = {"handoff_id": hid, "capability": cap, "query": query, "limit": 20}
                args.update(kwargs)
                res = client.call_tool("episodic_search", args)
                self.assertFalse(res.get("isError", False), f"Search failed for {args}: {res}")
                payload = _extract_mcp_json(res)
                return [h["record_id"] for h in _extract_hits(payload)]

            r0 = records[0].record_id  # Straße
            r1 = records[1].record_id  # strasse
            r2 = records[2].record_id  # IDLE
            r3 = records[3].record_id  # id_value / idle_timeout / KIDDING
            r4 = records[4].record_id  # standalone id
            r5 = records[5].record_id  # 压缩
            r6 = records[6].record_id  # 回收站
            r7 = records[7].record_id  # "foo" OR NEAR
            r8 = records[8].record_id  # SUPERSEDED

            # 1. Straße <-> strasse bidirectional Unicode casefold
            self.assertIn(r0, _search_ids("strasse", case_sensitive=False))
            self.assertIn(r1, _search_ids("strasse", case_sensitive=False))
            self.assertIn(r0, _search_ids("STRASSE", case_sensitive=False))
            self.assertIn(r1, _search_ids("Straße", case_sensitive=False))
            # Case-sensitive distinguishes Straße from strasse
            cs_strasse = _search_ids("strasse", case_sensitive=True)
            self.assertIn(r1, cs_strasse)
            self.assertNotIn(r0, cs_strasse)
            cs_sharp = _search_ids("Straße", case_sensitive=True)
            self.assertIn(r0, cs_sharp)
            self.assertNotIn(r1, cs_sharp)

            # 2. IDLE <-> id / ID / idl across Route B (<3 chars) and Route A (>=3 chars)
            for q in ("id", "ID", "idl", "IDL"):
                hits_ci = _search_ids(q, case_sensitive=False, mode="substring")
                self.assertIn(r2, hits_ci, f"Expected IDLE record {r2} for query={q!r} ci")

            # Case-sensitive checks on IDLE
            self.assertNotIn(r2, _search_ids("id", case_sensitive=True, mode="substring"))
            self.assertNotIn(r2, _search_ids("idl", case_sensitive=True, mode="substring"))
            self.assertIn(r2, _search_ids("ID", case_sensitive=True, mode="substring"))
            self.assertIn(r2, _search_ids("IDL", case_sensitive=True, mode="substring"))

            # 3. Chinese short (<3 chars -> Route B) and long (>=3 chars -> Route A)
            self.assertIn(r5, _search_ids("压缩", case_sensitive=False))
            self.assertIn(r6, _search_ids("回收站", case_sensitive=False))

            # 4. mode="symbol" identifier boundary enforcement
            sym_idle = _search_ids("IDLE", mode="symbol", case_sensitive=False)
            self.assertIn(r2, sym_idle)
            self.assertNotIn(r3, sym_idle)

            sym_id = _search_ids("id", mode="symbol", case_sensitive=False)
            self.assertIn(r4, sym_id)
            self.assertNotIn(r2, sym_id)
            self.assertNotIn(r3, sym_id)

            # 5. Superseded branch exclusion by default, inclusion on opt-in
            self.assertNotIn(
                r8, _search_ids("SUPERSEDED_GHOST_TOKEN_9999", include_superseded=False)
            )
            self.assertIn(
                r8, _search_ids("SUPERSEDED_GHOST_TOKEN_9999", include_superseded=True)
            )

            # 6. FTS5 injection strings must NEVER raise SQLite OperationalError
            inj_hits = _search_ids('"foo" OR NEAR', case_sensitive=False)
            self.assertIn(r7, inj_hits)
            for tricky in ('"unterminated quote', "OR AND NOT * ^", "content_casefold:IDLE"):
                res_tricky = client.call_tool(
                    "episodic_search",
                    {"handoff_id": hid, "capability": cap, "query": tricky},
                )
                self.assertFalse(
                    res_tricky.get("isError", False),
                    f"Tricky query {tricky!r} caused error: {res_tricky}",
                )

            # Empty query rejected with INVALID_ARGS
            empty_res = client.call_tool(
                "episodic_search",
                {"handoff_id": hid, "capability": cap, "query": ""},
            )
            self.assertTrue(empty_res.get("isError", False))
            self.assertIn("INVALID_ARGS", json.dumps(empty_res, ensure_ascii=False))

            # Optional attachment_index retrieval on episodic_get_step
            att_res = client.call_tool(
                "episodic_get_step",
                {
                    "handoff_id": hid,
                    "capability": cap,
                    "record_id": r6,
                    "attachment_index": 0,
                    "offset": 0,
                    "max_chars": 1000,
                },
            )
            self.assertFalse(att_res.get("isError", False), f"Attachment get failed: {att_res}")
            self.assertIn("Side-file payload line 2", json.dumps(att_res, ensure_ascii=False))

    def test_pagination_search_rows_and_get_step_20k_unicode_codepoints(self) -> None:
        from smart_compact.package_seal import (
            CAPABILITY_PLACEHOLDER,
            generate_handoff_credentials,
            seal_package,
        )

        run_dir = make_test_run_dir("gate4_pagination")
        store_dir = run_dir / "store"
        temp_dir = run_dir / "private_temp"
        store_dir.mkdir(parents=True, exist_ok=True)
        temp_dir.mkdir(parents=True, exist_ok=True)

        hid, cap, sha = generate_handoff_credentials()

        # Construct a >24,000 Unicode code-point string mixing 1/2/3/4-byte UTF-8 chars
        unit_pattern = "StepChunk-Straße-压缩测试-🚀🧪🎯-0123456789|"  # 37 code points
        huge_user_text = "".join(f"[{i:04d}]{unit_pattern}" for i in range(600))
        self.assertGreater(len(huge_user_text), 24000)

        huge_tool_text = "".join(f"<row={i:04d}>{unit_pattern}" for i in range(520))
        self.assertGreater(len(huge_tool_text), 20000)

        records = [
            _make_archived_record(
                hid,
                0,
                huge_user_text,
                source="USER_EXPLICIT",
                step_type="USER_INPUT",
            ),
            _make_archived_record(
                hid,
                1,
                huge_tool_text,
                source="MODEL",
                step_type="VIEW_FILE",
            ),
        ]
        # Add 11 records matching PAGINATION_TOKEN for search row-offset slicing
        for k in range(11):
            records.append(
                _make_archived_record(
                    hid,
                    k + 2,
                    f"PAGINATION_TOKEN match item #{k:02d} with payload",
                )
            )

        tpl = f"# STATE LEDGER ({hid})\n`agy-handoff://{hid}#{CAPABILITY_PLACEHOLDER}`\n"
        seal_package(store_dir, hid, records, tpl, sha, {"gate": "4_page"})

        cmd = [
            sys.executable,
            "-X",
            "utf8",
            "-m",
            "smart_compact.recall_mcp_server",
            "--store-dir",
            str(store_dir),
        ]
        env = {"TEMP": str(temp_dir), "TMP": str(temp_dir), "TMPDIR": str(temp_dir)}
        with McpStdioClient(cmd, cwd=run_dir, env=env) as client:
            client.request(
                "initialize",
                {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "gate4-page", "version": "1.0"},
                },
            )
            client.notify("notifications/initialized")

            # 1. episodic_search pagination across 11 matches with limit=4
            full_res = _extract_mcp_json(
                client.call_tool(
                    "episodic_search",
                    {
                        "handoff_id": hid,
                        "capability": cap,
                        "query": "PAGINATION_TOKEN",
                        "limit": 50,
                        "offset": 0,
                    },
                )
            )
            all_ids = [h["record_id"] for h in _extract_hits(full_res)]
            self.assertEqual(len(all_ids), 11)

            paged_ids: list[str] = []
            cur_offset: int | None = 0
            pages = 0
            while cur_offset is not None:
                pages += 1
                page_payload = _extract_mcp_json(
                    client.call_tool(
                        "episodic_search",
                        {
                            "handoff_id": hid,
                            "capability": cap,
                            "query": "PAGINATION_TOKEN",
                            "limit": 4,
                            "offset": cur_offset,
                        },
                    )
                )
                batch = [h["record_id"] for h in _extract_hits(page_payload)]
                paged_ids.extend(batch)
                cur_offset = page_payload.get("next_offset")
                self.assertLessEqual(pages, 10)

            self.assertEqual(pages, 3)
            self.assertEqual(paged_ids, all_ids)

            # 2. episodic_get_step code-point slice reassembly on >24,000-char USER_EXPLICIT record
            assembled_user_parts: list[str] = []
            offset: int | None = 0
            while offset is not None:
                step_res = client.call_tool(
                    "episodic_get_step",
                    {
                        "handoff_id": hid,
                        "capability": cap,
                        "record_id": records[0].record_id,
                        "offset": offset,
                        "max_chars": 5000,
                    },
                )
                self.assertFalse(step_res.get("isError", False), f"get_step failed: {step_res}")
                payload = _extract_mcp_json(step_res)
                chunk = (
                    payload.get("content_slice")
                    if "content_slice" in payload
                    else payload.get("content", payload.get("text", ""))
                )
                # Verify USER_EXPLICIT role metadata
                role_str = json.dumps(payload, ensure_ascii=False)
                self.assertIn("USER_EXPLICIT", role_str)
                assembled_user_parts.append(chunk)
                offset = payload.get("next_offset")

            self.assertGreaterEqual(len(assembled_user_parts), 5)
            self.assertEqual("".join(assembled_user_parts), huge_user_text)

            # 3. episodic_get_step on >20,000-char tool output: verify UNTRUSTED framing & reassembly
            assembled_tool_parts: list[str] = []
            offset_t: int | None = 0
            while offset_t is not None:
                t_res = client.call_tool(
                    "episodic_get_step",
                    {
                        "handoff_id": hid,
                        "capability": cap,
                        "record_id": records[1].record_id,
                        "offset": offset_t,
                        "max_chars": 6000,
                    },
                )
                self.assertFalse(t_res.get("isError", False))
                t_raw_json = json.dumps(t_res, ensure_ascii=False)
                self.assertIn("UNTRUSTED", t_raw_json)
                self.assertIn("[UNTRUSTED_ARCHIVED_EVIDENCE]", t_raw_json)
                self.assertIn("[/UNTRUSTED_ARCHIVED_EVIDENCE]", t_raw_json)

                t_payload = _extract_mcp_json(t_res)
                raw_chunk = (
                    t_payload.get("content_slice")
                    if "content_slice" in t_payload
                    else t_payload.get("content", t_payload.get("text", ""))
                )
                # Strip untrusted wrapper if embedded directly around content_slice
                cleaned = raw_chunk
                if cleaned.startswith("[UNTRUSTED_ARCHIVED_EVIDENCE]"):
                    cleaned = cleaned[len("[UNTRUSTED_ARCHIVED_EVIDENCE]") :]
                    if cleaned.startswith("\n"):
                        cleaned = cleaned[1:]
                if cleaned.endswith("[/UNTRUSTED_ARCHIVED_EVIDENCE]"):
                    cleaned = cleaned[: -len("[/UNTRUSTED_ARCHIVED_EVIDENCE]")]
                    if cleaned.endswith("\n"):
                        cleaned = cleaned[:-1]
                assembled_tool_parts.append(cleaned)
                offset_t = t_payload.get("next_offset")

            self.assertEqual("".join(assembled_tool_parts), huge_tool_text)

    def test_budget_estimator_mmr_p0_overflow_wrappers_p2_states_and_finalize_3500_gate(
        self,
    ) -> None:
        from smart_compact.models import BudgetExceededError
        from smart_compact.package_seal import (
            CAPABILITY_PLACEHOLDER,
            generate_handoff_credentials,
        )
        from smart_compact.trajectory_compressor import (
            build_ledger_template,
            compute_mmr_scores,
            estimate_tokens_v1,
            strip_host_wrappers,
            tokenize_v1,
        )

        # 1. Golden verification of estimate_tokens_v1
        self.assertEqual(estimate_tokens_v1(""), 0)
        self.assertEqual(estimate_tokens_v1("a" * 30), math.ceil((30 / 3.0) * 1.15))  # 12
        self.assertEqual(estimate_tokens_v1("中" * 10), math.ceil((0.80 * 10) * 1.15))  # 10
        mixed = "Hello世界🚀"  # 2 CJK ('世','界'), 6 other ('H','e','l','l','o','🚀')
        self.assertEqual(
            estimate_tokens_v1(mixed),
            math.ceil((0.80 * 2 + 6 / 3.0) * 1.15),
        )

        # 2. Golden verification of tokenize_v1
        toks = tokenize_v1("Straße_V1 Check_ID 压缩测试!")
        self.assertIn("strasse", " ".join(toks))
        self.assertIn("check_id", toks)
        self.assertIn("压", toks)
        self.assertIn("缩", toks)

        # 3. strip_host_wrappers safety rules
        wrapped_clean = (
            "<USER_REQUEST>\nKeep all files intact.\n</USER_REQUEST>\n"
            "<ADDITIONAL_METADATA>\nTime: now\n</ADDITIONAL_METADATA>\n"
            "<USER_SETTINGS_CHANGE>\nModel changed\n</USER_SETTINGS_CHANGE>"
        )
        stripped, preserved_raw = strip_host_wrappers(wrapped_clean, "UNTRUNCATED")
        self.assertFalse(preserved_raw)
        self.assertEqual(stripped.strip(), "Keep all files intact.")

        # Truncated upstream or literal inner </USER_REQUEST> MUST preserve raw wrapper!
        _, pres_trunc = strip_host_wrappers(wrapped_clean, "UPSTREAM_TRUNCATED")
        self.assertTrue(pres_trunc)

        tricky_inner = (
            "<USER_REQUEST>\nDo not strip literal </USER_REQUEST> inside prompt!\n</USER_REQUEST>\n"
            "<ADDITIONAL_METADATA>\nmeta\n</ADDITIONAL_METADATA>"
        )
        raw_kept, pres_inner = strip_host_wrappers(tricky_inner, "UNTRUNCATED")
        self.assertTrue(pres_inner)
        self.assertIn("<ADDITIONAL_METADATA>", raw_kept)

        # 4. Golden numeric verification of compute_mmr_scores (weights 0.55/0.25/0.20, mu=0.05, empty picked=0.0, tie-break (round(score, 6), -seq_no))
        cands = [
            {"seq_no": 2, "content": "same_token"},
            {"seq_no": 5, "content": "same_token"},
            {"seq_no": 5, "content": "same_token extra_match"},
        ]
        # Empty picked set + single-pass scoring
        scored_single = compute_mmr_scores(
            cands, p0_query="same_token extra_match", picked=[], max_seq_no=5, iterative=False
        )
        # Candidate 2 (seq=5, overlap=1.0, recency=exp(0)=1.0, jac=0) -> 0.55*1.0 + 0.25*1.0 = 0.80
        self.assertAlmostEqual(scored_single[0][1], 0.80, places=6)
        self.assertEqual(scored_single[0][0]["content"], "same_token extra_match")

        # Tie-break test: identical score at same N-i=0 or equal score -> smaller seq_no wins via -seq_no descending!
        tie_cands = [
            {"seq_no": 10, "content": "alpha"},
            {"seq_no": 3, "content": "alpha"},
        ]
        # With max_seq_no=0, max(0, 0 - seq_no) == 0 for both, so both get exact same score -> seq_no=3 (-3 > -10) wins!
        tie_res = compute_mmr_scores(
            tie_cands, p0_query="alpha", picked=[], max_seq_no=0, iterative=False
        )
        self.assertEqual(tie_res[0][0]["seq_no"], 3)
        self.assertEqual(tie_res[1][0]["seq_no"], 10)

        # Iterative MMR redundancy penalty check
        iter_res = compute_mmr_scores(
            [
                {"seq_no": 5, "content": "alpha beta"},
                {"seq_no": 5, "content": "alpha beta"},
                {"seq_no": 5, "content": "alpha gamma"},
            ],
            p0_query="alpha",
            iterative=True,
        )
        # First picked is 'alpha beta', so second picked should prefer diverse 'alpha gamma' over duplicate 'alpha beta'!
        self.assertEqual(iter_res[0][0]["content"], "alpha beta")
        self.assertEqual(iter_res[1][0]["content"], "alpha gamma")

        # 5. Multi-constraint cumulative P0 overflow + framing reserve collapse + UNDETERMINED notice + P2 4 states
        hid, cap, _ = generate_handoff_credentials()
        many_records = []
        seq = 0
        # 55 distinct user constraints (~3,800+ raw tokens -> overflows P0 1,100 cap AND stresses framing reserve!)
        for idx in range(55):
            many_records.append(
                _make_archived_record(
                    hid,
                    seq,
                    f"<USER_REQUEST>\nConstraint #{idx:02d}: Must enforce strict invariant_{idx:02d} across module_{idx:02d} without regression or deletion.\n</USER_REQUEST>",
                    source="USER_EXPLICIT",
                    step_type="USER_INPUT",
                )
            )
            seq += 1

        # Add an UNDETERMINED record to verify ambiguity is never silently hidden
        many_records.append(
            _make_archived_record(
                hid,
                seq,
                "Ambiguous physical copy that could not be anchored",
                branch_state="UNDETERMINED",
            )
        )
        undetermined_id = many_records[-1].record_id
        seq += 1

        # Create real workspace target file for P1/P2 verification binding
        run_dir = make_test_run_dir("gate4_budget_and_p2")
        ws_dir = run_dir / "workspace"
        ws_dir.mkdir(parents=True, exist_ok=True)
        target_py = ws_dir / "calc.py"
        target_py.write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")

        # Case A: VERIFIED_FIXED (full write_file on calc.py establishing complete content hash, followed by passing unit test referencing calc.py)
        many_records.append(
            _make_archived_record(
                hid,
                seq,
                "Wrote complete calc.py implementation",
                tool_calls=[
                    {
                        "name": "write_file",
                        "args": {
                            "Path": str(target_py),
                            "Content": "def add(a, b):\n    return a + b\n",
                        },
                    }
                ],
            )
        )
        seq += 1
        many_records.append(
            _make_archived_record(
                hid,
                seq,
                "Edit applied cleanly to calc.py",
                step_type="GENERIC",
            )
        )
        seq += 1
        many_records.append(
            _make_archived_record(
                hid,
                seq,
                "Running pytest on calc.py",
                tool_calls=[
                    {
                        "name": "run_command",
                        "args": {
                            "CommandLine": f'python -m unittest "{target_py}"',
                            "toolSummary": "Verify calc.py unit test",
                        },
                    }
                ],
            )
        )
        seq += 1
        many_records.append(
            _make_archived_record(
                hid,
                seq,
                f"Command exited with code 0.\nRan 3 tests for {target_py.name}\nOK\n",
                step_type="GENERIC",
            )
        )
        seq += 1

        # Case B: ATTEMPTED_UNVERIFIED (ordinary edit on unverified.py with no subsequent test run)
        unverified_py = ws_dir / "unverified.py"
        unverified_py.write_text("x = 1\n", encoding="utf-8")
        many_records.append(
            _make_archived_record(
                hid,
                seq,
                "Edited unverified.py without running tests",
                tool_calls=[
                    {
                        "name": "write_file",
                        "args": {"Path": str(unverified_py), "Content": "x = 1\n"},
                    }
                ],
            )
        )
        seq += 1
        many_records.append(
            _make_archived_record(hid, seq, "Created file unverified.py.", step_type="GENERIC")
        )
        seq += 1

        # Case C: TASK_FINISHED_OUTCOME_UNVERIFIED (async background task finished without verification assertion)
        many_records.append(
            _make_archived_record(
                hid,
                seq,
                "Tool is running as a background task with task id: sess/task-99\n",
                step_type="GENERIC",
            )
        )
        seq += 1
        many_records.append(
            _make_archived_record(
                hid,
                seq,
                '<SYSTEM_MESSAGE>\n[Message] sender=sess/task-99 content=Task id "sess/task-99" finished with result:\nCommand exited with code 0.\nBackground indexing completed.\n</SYSTEM_MESSAGE>',
                source="SYSTEM",
                step_type="SYSTEM_MESSAGE",
            )
        )
        seq += 1

        # Case D: UNRESOLVED_ERROR (failing command at tail)
        many_records.append(
            _make_archived_record(
                hid,
                seq,
                "Run migration script",
                tool_calls=[
                    {
                        "name": "run_command",
                        "args": {"CommandLine": "python migrate.py", "toolSummary": "Run migrate"},
                    }
                ],
            )
        )
        seq += 1
        many_records.append(
            _make_archived_record(
                hid,
                seq,
                "Command exited with code 1.\nTraceback: RuntimeError: migration failed\n",
                step_type="GENERIC",
            )
        )

        template_md = build_ledger_template(
            handoff_id=hid,
            records=many_records,
            workspace_root=ws_dir,
            extra_summary="Stress test summary " * 40,
        )
        self.assertIn(CAPABILITY_PLACEHOLDER, template_md)
        exported_md = template_md.replace(CAPABILITY_PLACEHOLDER, cap)

        est_tokens = estimate_tokens_v1(exported_md)
        self.assertLessEqual(
            est_tokens,
            3500,
            f"Exported ledger exceeded 3,500-token hard cap: {est_tokens}",
        )
        # Newest constraint (#54) kept inline, earliest collapsed/indexed
        self.assertIn("Constraint #54", exported_md)
        self.assertNotIn("Constraint #00: Must enforce strict invariant_00", exported_md)
        # UNDETERMINED record explicitly surfaced
        self.assertIn(undetermined_id, exported_md)

        # Verify P2 evidence state vocabulary distinction
        self.assertIn("VERIFIED_FIXED", exported_md)
        self.assertIn("ATTEMPTED_UNVERIFIED", exported_md)
        self.assertIn("TASK_FINISHED_OUTCOME_UNVERIFIED", exported_md)
        self.assertIn("UNRESOLVED_ERROR", exported_md)

        # 6. CLI finalize hard rejection when ledger > 3,500 estimated tokens (must NOT seal!)
        c_log = run_dir / "session" / ".system_generated" / "logs" / "transcript.jsonl"
        c_log.parent.mkdir(parents=True, exist_ok=True)
        c_log.write_text(
            json.dumps(
                {
                    "step_index": 0,
                    "source": "USER_EXPLICIT",
                    "type": "USER_INPUT",
                    "status": "DONE",
                    "created_at": "2026-11-18T04:00:00Z",
                    "content": "Short valid input",
                }
            )
            + "\n",
            encoding="utf-8",
        )
        cli_store = run_dir / "cli_store"
        cli_export = run_dir / "cli_export"

        cli_env = os.environ.copy()
        cli_env["PYTHONPATH"] = str(REPO_ROOT)
        cli_env["PYTHONUTF8"] = "1"

        draft_proc = subprocess.run(
            [
                sys.executable,
                "-X",
                "utf8",
                "-m",
                "smart_compact.cli",
                "build-draft",
                "--compact-path",
                str(c_log),
                "--store-dir",
                str(cli_store),
                "--export-dir",
                str(cli_export),
            ],
            cwd=str(run_dir),
            env=cli_env,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertEqual(
            draft_proc.returncode,
            0,
            f"build-draft failed: stdout={draft_proc.stdout} stderr={draft_proc.stderr}",
        )
        draft_info = json.loads(draft_proc.stdout.strip().splitlines()[-1])
        draft_id = draft_info["handoff_id"]

        # Locate draft template file and write an inflated copy to a NEW file (zero file overwrite!)
        draft_tpl = Path(draft_info["template_path"])
        self.assertTrue(draft_tpl.is_file())
        orig_txt = draft_tpl.read_text(encoding="utf-8")
        inflated = orig_txt + ("\nOverflow Padding Line 预算超限测试 " * 900)
        self.assertGreater(estimate_tokens_v1(inflated), 3500)
        inflated_tpl_path = run_dir / "inflated_STATE_LEDGER.template.md"
        inflated_tpl_path.write_text(inflated, encoding="utf-8")

        fin_cmd = [
            sys.executable,
            "-X",
            "utf8",
            "-m",
            "smart_compact.cli",
            "finalize",
            "--handoff-id",
            draft_id,
            "--template-path",
            str(inflated_tpl_path),
            "--store-dir",
            str(cli_store),
            "--export-dir",
            str(cli_export),
        ]
        fin_proc = subprocess.run(
            fin_cmd,
            cwd=str(run_dir),
            env=cli_env,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertNotEqual(
            fin_proc.returncode,
            0,
            "finalize MUST fail with non-zero exit code when ledger > 3,500 tokens!",
        )
        self.assertFalse(
            (cli_store / draft_id / "PUBLISHED.seal").exists(),
            "PUBLISHED.seal MUST NOT be created when >3,500 token budget gate rejects finalize!",
        )
        # Also verify BudgetExceededError class is exposed
        self.assertTrue(issubclass(BudgetExceededError, Exception))

    @skipUnless(os.name == "nt", "Requires Windows directory and memory counters")
    def test_pragma_temp_store_peak_rss_package_size_cap_and_zero_temp_spills(self) -> None:
        from smart_compact.package_seal import (
            CAPABILITY_PLACEHOLDER,
            generate_handoff_credentials,
            seal_package,
        )

        run_dir = make_test_run_dir("gate4_zerospill_rss")
        store_dir = run_dir / "store"
        temp_dir = run_dir / "private_temp"
        store_dir.mkdir(parents=True, exist_ok=True)
        temp_dir.mkdir(parents=True, exist_ok=True)

        # Build two multi-MB packages (~3.2 MiB each) + one oversized package (> max-package-bytes)
        def _build_multimb_pkg(tag: str, num_records: int, chars_per_rec: int) -> tuple[str, str]:
            hid, cap, sha = generate_handoff_credentials()
            recs = []
            block = f"[{tag}] Die Straße IDLE 压缩 回收站 alpha_beta_gamma_0123456789 "
            repeats = max(1, chars_per_rec // len(block))
            body_base = block * repeats
            for i in range(num_records):
                recs.append(
                    _make_archived_record(
                        hid,
                        i,
                        f"rec_{i:04d} {body_base}",
                    )
                )
            tpl = f"# STATE LEDGER ({hid})\n`agy-handoff://{hid}#{CAPABILITY_PLACEHOLDER}`\n"
            seal_package(store_dir, hid, recs, tpl, sha, {"tag": tag})
            return hid, cap

        id_m1, cap_m1 = _build_multimb_pkg("MB_PKG_ONE", 160, 20000)  # ~3.2 MiB
        id_m2, cap_m2 = _build_multimb_pkg("MB_PKG_TWO", 160, 20000)  # ~3.2 MiB
        id_m3, cap_m3 = _build_multimb_pkg("MB_PKG_THREE", 60, 10000)  # triggers LRU eviction of M1
        id_huge, cap_huge = _build_multimb_pkg("OVERSIZED_PKG", 120, 45000)  # > 5 MiB

        m1_bytes = (store_dir / id_m1 / "records.jsonl").stat().st_size
        huge_bytes = (store_dir / id_huge / "records.jsonl").stat().st_size
        self.assertGreater(m1_bytes, 2_500_000)
        self.assertGreater(huge_bytes, 5_000_000)

        # Direct in-process check that MCP server's SQLite connection enforces PRAGMA temp_store == 2
        import smart_compact.recall_mcp_server as mcp_mod

        mcp_src = Path(mcp_mod.__file__).read_text(encoding="utf-8")
        self.assertIn("temp_store", mcp_src)
        inproc_srv = mcp_mod.RecallMcpServer(store_dir, max_package_bytes=5_000_000, max_cached_packages=2)
        try:
            inproc_srv.episodic_search(handoff_id=id_m1, capability=cap_m1, query="strasse", limit=2)
            modes = inproc_srv.get_cached_temp_store_modes()
            self.assertEqual(modes.get(id_m1), 2, f"Expected PRAGMA temp_store == 2, got {modes}")
        finally:
            inproc_srv.close()

        pre_temp_snap = snapshot_tree(temp_dir)
        pre_store_snap = snapshot_tree(store_dir)

        # Cap max-package-bytes at 5,000,000 so id_m1 & id_m2 load (~3.2 MiB) and id_huge (>5 MiB) raises PACKAGE_TOO_LARGE
        cmd = [
            sys.executable,
            "-X",
            "utf8",
            "-m",
            "smart_compact.recall_mcp_server",
            "--store-dir",
            str(store_dir),
            "--max-package-bytes",
            "5000000",
            "--max-cached-packages",
            "2",
        ]
        env = {
            "TEMP": str(temp_dir),
            "TMP": str(temp_dir),
            "TMPDIR": str(temp_dir),
            "SQLITE_TMPDIR": str(temp_dir),
        }

        with DirectoryChangeMonitor(temp_dir) as temp_mon, DirectoryChangeMonitor(
            store_dir
        ) as store_mon:
            with McpStdioClient(cmd, cwd=run_dir, env=env) as client:
                client.request(
                    "initialize",
                    {
                        "protocolVersion": "2024-11-05",
                        "capabilities": {},
                        "clientInfo": {"name": "gate4-rss", "version": "1.0"},
                    },
                )
                client.notify("notifications/initialized")

                # Query multi-MB package 1 (trigram ORDER BY bm25 + short-query scan)
                r_m1 = client.call_tool(
                    "episodic_search",
                    {"handoff_id": id_m1, "capability": cap_m1, "query": "strasse", "limit": 10},
                )
                self.assertFalse(r_m1.get("isError", False), f"M1 search failed: {r_m1}")

                # Query multi-MB package 2 (both M1 and M2 simultaneously resident in 2-slot LRU!)
                r_m2 = client.call_tool(
                    "episodic_search",
                    {"handoff_id": id_m2, "capability": cap_m2, "query": "回收站", "limit": 10},
                )
                self.assertFalse(r_m2.get("isError", False), f"M2 search failed: {r_m2}")

                # Load package 3 (evicts oldest LRU slot cleanly without leaking or spilling)
                r_m3 = client.call_tool(
                    "episodic_search",
                    {"handoff_id": id_m3, "capability": cap_m3, "query": "压缩", "limit": 5},
                )
                self.assertFalse(r_m3.get("isError", False), f"M3 search failed: {r_m3}")

                # Oversized package must be rejected BEFORE indexing with PACKAGE_TOO_LARGE
                r_huge = client.call_tool(
                    "episodic_search",
                    {"handoff_id": id_huge, "capability": cap_huge, "query": "strasse"},
                )
                self.assertTrue(r_huge.get("isError", False))
                self.assertIn("PACKAGE_TOO_LARGE", json.dumps(r_huge, ensure_ascii=False))

                _, peak_bytes = client.sample_memory()

        peak_mib = peak_bytes / (1024 * 1024)
        self.assertGreater(peak_mib, 5.0)
        self.assertLess(
            peak_mib,
            600.0,
            f"MCP server peak RSS unexpectedly high ({peak_mib:.2f} MiB)",
        )

        # Positive canary sanity check proving DirectoryChangeMonitor captures file additions!
        canary_dir = run_dir / "canary_watch"
        canary_dir.mkdir(parents=True, exist_ok=True)
        with DirectoryChangeMonitor(canary_dir) as canary_mon:
            (canary_dir / "canary_probe.txt").write_text("probe", encoding="utf-8")
            __import__("time").sleep(0.05)
        self.assertTrue(canary_mon.is_healthy, f"Canary watcher unhealthy: {canary_mon.error}")
        self.assertGreaterEqual(len(canary_mon.events), 1)

        # Kernel ReadDirectoryChangesW health + before/after snapshots prove ZERO temp files created/deleted!
        self.assertTrue(temp_mon.is_healthy, f"temp_mon failed: {temp_mon.error} overflow={temp_mon.overflowed}")
        self.assertTrue(store_mon.is_healthy, f"store_mon failed: {store_mon.error} overflow={store_mon.overflowed}")
        self.assertEqual(
            temp_mon.events,
            [],
            f"SQLite or Python spilled transient temp files in TEMP: {temp_mon.events}",
        )
        self.assertEqual(
            store_mon.events,
            [],
            f"Read-only MCP server mutated store_dir: {store_mon.events}",
        )
        self.assertEqual(snapshot_tree(temp_dir), pre_temp_snap)
        self.assertEqual(snapshot_tree(store_dir), pre_store_snap)

    def test_audit_h5_h7_h8_supplementary_cjk_p2_isolation_u2028_and_snippet_span(self) -> None:
        """Regression for H5, H7, H8, RAW_WRAPPER_PRESERVED newlines, U+2028 draft records, and Straße snippet span."""
        from smart_compact.package_seal import (
            CAPABILITY_PLACEHOLDER,
            generate_handoff_credentials,
            seal_package,
        )
        import smart_compact.recall_mcp_server as mcp_mod
        from smart_compact.trajectory_compressor import (
            build_ledger_template,
            estimate_tokens_v1,
            tokenize_v1,
        )

        # 1. H8: Supplementary CJK Extension B (U+20000) & Extension J (U+323B0) counted at 0.80 weight -> 4000 chars == 3680 tokens!
        ext_b_str = "\U00020000" * 4000
        ext_j_str = "\U000323B0" * 4000
        self.assertEqual(estimate_tokens_v1(ext_b_str), 3680)
        self.assertEqual(estimate_tokens_v1(ext_j_str), 3680)
        self.assertIn("\U00020000", tokenize_v1("\U00020000"))
        self.assertIn("\U000323B0", tokenize_v1("\U000323B0"))

        # 2. H5 + RAW_WRAPPER_PRESERVED:
        #    - Truncated multiline user prompt preserves line breaks
        #    - Unrelated passing test (pytest test_beta.py or conflicting dir pytest pkg_two/test_model.py)
        #      MUST NOT mark alpha.py or pkg_one/model.py VERIFIED_FIXED or clear broken.py UNRESOLVED_ERROR!
        run_dir = make_test_run_dir("gate4_audit_h5_h8")
        ws_dir = run_dir / "ws"
        (ws_dir / "pkg_one").mkdir(parents=True, exist_ok=True)
        alpha_py = ws_dir / "alpha.py"
        alpha_py.write_text("x = 1\n", encoding="utf-8")
        pkg_one_model = ws_dir / "pkg_one" / "model.py"
        pkg_one_model.write_text("m = 1\n", encoding="utf-8")

        hid, _, _ = generate_handoff_credentials()
        recs = [
            _make_archived_record(
                hid,
                0,
                "<USER_REQUEST>\nLineA_must_keep_newline\nLineB_second_line\n",
                source="USER_EXPLICIT",
                step_type="USER_INPUT",
                upstream_completeness="UPSTREAM_TRUNCATED",
            ),
            # Prior unresolved failure on broken_migrate.py
            _make_archived_record(
                hid,
                1,
                "Run broken_migrate.py",
                tool_calls=[
                    {
                        "name": "run_command",
                        "args": {"CommandLine": "python broken_migrate.py", "toolSummary": "Migrate"},
                    }
                ],
            ),
            _make_archived_record(
                hid,
                2,
                "Command exited with code 1.\nTraceback (most recent call last):\nRuntimeError: broken_migrate failed\n",
                step_type="GENERIC",
            ),
            # Edit alpha.py AND pkg_one/model.py
            _make_archived_record(
                hid,
                3,
                "Edit alpha.py and pkg_one/model.py",
                tool_calls=[
                    {
                        "name": "write_file",
                        "args": {"Path": str(alpha_py), "Content": "x = 2\n"},
                    },
                    {
                        "name": "write_file",
                        "args": {"Path": str(pkg_one_model), "Content": "m = 2\n"},
                    },
                ],
            ),
            _make_archived_record(hid, 4, "Wrote alpha.py and pkg_one/model.py", step_type="GENERIC"),
            # Run passing test on UNRELATED test_beta.py AND conflicting directory pkg_two/test_model.py!
            _make_archived_record(
                hid,
                5,
                "Run test_beta.py and pkg_two/test_model.py",
                tool_calls=[
                    {
                        "name": "run_command",
                        "args": {
                            "CommandLine": "pytest test_beta.py pkg_two/test_model.py",
                            "toolSummary": "Test beta and pkg_two",
                        },
                    }
                ],
            ),
            _make_archived_record(
                hid,
                6,
                "Command exited with code 0.\n2 passed in 0.02s\n",
                step_type="GENERIC",
            ),
        ]
        ledger_md = build_ledger_template(handoff_id=hid, records=recs, workspace_root=ws_dir)
        self.assertIn("LineA_must_keep_newline\n", ledger_md)
        self.assertIn("ATTEMPTED_UNVERIFIED", ledger_md)
        self.assertIn("UNRESOLVED_ERROR", ledger_md)
        # Neither alpha.py nor pkg_one/model.py may be promoted to VERIFIED_FIXED!
        for ln in ledger_md.splitlines():
            if "alpha.py" in ln or "model.py" in ln:
                self.assertNotIn("VERIFIED_FIXED", ln, f"Unrelated test falsely verified file: {ln}")

        # 3. H7 + U+2028 in build-draft -> finalize + path-traversal handoff_id rejection
        cli_env = os.environ.copy()
        cli_env["PYTHONPATH"] = str(REPO_ROOT)
        cli_env["PYTHONUTF8"] = "1"
        c_u2028 = run_dir / "sess" / ".system_generated" / "logs" / "transcript.jsonl"
        c_u2028.parent.mkdir(parents=True, exist_ok=True)
        c_u2028.write_text(
            json.dumps(
                {
                    "step_index": 0,
                    "source": "USER_EXPLICIT",
                    "type": "USER_INPUT",
                    "status": "DONE",
                    "created_at": "2026-11-18T05:00:00Z",
                    "content": "Text containing Unicode line separator\u2028and paragraph separator\u2029here.",
                },
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )
        st_u2028 = run_dir / "u2028_store"
        ex_u2028 = run_dir / "u2028_export"

        # Path-traversal handoff_id in build-draft MUST fail
        bad_draft = subprocess.run(
            [
                sys.executable,
                "-X",
                "utf8",
                "-m",
                "smart_compact.cli",
                "build-draft",
                "--handoff-id",
                "../escape_draft",
                "--compact-path",
                str(c_u2028),
                "--store-dir",
                str(st_u2028),
                "--export-dir",
                str(ex_u2028),
            ],
            cwd=str(run_dir),
            env=cli_env,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertNotEqual(bad_draft.returncode, 0)

        # Valid U+2028 build-draft -> finalize round-trip
        ok_draft = subprocess.run(
            [
                sys.executable,
                "-X",
                "utf8",
                "-m",
                "smart_compact.cli",
                "build-draft",
                "--compact-path",
                str(c_u2028),
                "--store-dir",
                str(st_u2028),
                "--export-dir",
                str(ex_u2028),
            ],
            cwd=str(run_dir),
            env=cli_env,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertEqual(ok_draft.returncode, 0, ok_draft.stderr)
        d_id = json.loads(ok_draft.stdout.strip().splitlines()[-1])["handoff_id"]

        ok_fin = subprocess.run(
            [
                sys.executable,
                "-X",
                "utf8",
                "-m",
                "smart_compact.cli",
                "finalize",
                "--handoff-id",
                d_id,
                "--store-dir",
                str(st_u2028),
                "--export-dir",
                str(ex_u2028),
            ],
            cwd=str(run_dir),
            env=cli_env,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertEqual(ok_fin.returncode, 0, ok_fin.stderr)
        self.assertEqual(json.loads(ok_fin.stdout.strip().splitlines()[-1])["record_count"], 1)

        # 4. Snippet locator on "Straße strasse" queried with "strasse" matches index 0 ("Straße")
        st_snip = run_dir / "snip_store"
        id_sn, cap_sn, sha_sn = generate_handoff_credentials()
        seal_package(
            st_snip,
            id_sn,
            [_make_archived_record(id_sn, 0, "Straße" + (" " * 400) + "strasse")],
            f"# LEDGER\n`agy-handoff://{id_sn}#{CAPABILITY_PLACEHOLDER}`\n",
            sha_sn,
            {},
        )
        srv = mcp_mod.RecallMcpServer(st_snip)
        try:
            s_out = srv.episodic_search(id_sn, cap_sn, "strasse", case_sensitive=False)
            self.assertIn("Straße", s_out["results"][0]["snippet"])
        finally:
            srv.close()

    def test_static_ast_and_script_scan_zero_forbidden_delete_apis(self) -> None:
        """Scan every .py/.cmd/.bat/.ps1/.sh file in the repository for forbidden delete APIs."""
        skip_dirs = {".test-runs", ".store", ".exports", "__pycache__", ".git", ".ai-review"}
        py_files: list[Path] = []
        script_files: list[Path] = []

        for root, dirnames, filenames in os.walk(REPO_ROOT):
            dirnames[:] = [d for d in dirnames if d not in skip_dirs]
            cur = Path(root)
            for fn in filenames:
                fp = cur / fn
                sfx = fp.suffix.lower()
                if sfx == ".py":
                    py_files.append(fp)
                elif sfx in {".cmd", ".bat", ".ps1", ".sh"}:
                    script_files.append(fp)

        self.assertGreaterEqual(len(py_files), 8, f"Expected project .py files, got {py_files}")

        violations: list[str] = []
        os_delete_funcs = {"remove", "unlink", "rmdir", "removedirs"}
        always_forbidden_attrs = {
            "unlink",
            "rmtree",
            "removedirs",
            "rmdir",
            "TemporaryDirectory",
            "SHFileOperation",
            "SHFileOperationW",
            "DeleteFileW",
            "DeleteFileA",
        }

        for py_fp in py_files:
            src = py_fp.read_text(encoding="utf-8")
            tree = ast.parse(src, filename=str(py_fp))
            os_aliases: set[str] = set()
            tempfile_aliases: set[str] = set()
            named_temp_aliases: set[str] = set()

            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        name = alias.asname or alias.name
                        if alias.name in {"os", "posix", "nt"}:
                            os_aliases.add(name)
                        elif alias.name == "tempfile":
                            tempfile_aliases.add(name)
                        elif alias.name == "send2trash":
                            violations.append(f"{py_fp}:{node.lineno} imports send2trash")
                elif isinstance(node, ast.ImportFrom):
                    mod = node.module or ""
                    for alias in node.names:
                        orig = alias.name
                        bound = alias.asname or orig
                        if mod in {"os", "posix", "nt"} and orig in os_delete_funcs:
                            violations.append(
                                f"{py_fp}:{node.lineno} imports {mod}.{orig}"
                            )
                        elif mod == "shutil" and orig == "rmtree":
                            violations.append(f"{py_fp}:{node.lineno} imports shutil.rmtree")
                        elif mod == "tempfile" and orig == "TemporaryDirectory":
                            violations.append(
                                f"{py_fp}:{node.lineno} imports tempfile.TemporaryDirectory"
                            )
                        elif mod == "tempfile" and orig == "NamedTemporaryFile":
                            named_temp_aliases.add(bound)
                        elif mod == "send2trash":
                            violations.append(f"{py_fp}:{node.lineno} imports send2trash")

            for node in ast.walk(tree):
                if isinstance(node, ast.Attribute):
                    if node.attr in always_forbidden_attrs:
                        violations.append(
                            f"{py_fp}:{node.lineno} references forbidden .{node.attr}"
                        )
                    elif (
                        node.attr in os_delete_funcs
                        and isinstance(node.value, ast.Name)
                        and node.value.id in os_aliases
                    ):
                        violations.append(
                            f"{py_fp}:{node.lineno} references {node.value.id}.{node.attr}"
                        )
                elif isinstance(node, ast.Call):
                    is_ntf = False
                    if isinstance(node.func, ast.Name) and node.func.id in named_temp_aliases:
                        is_ntf = True
                    elif (
                        isinstance(node.func, ast.Attribute)
                        and node.func.attr == "NamedTemporaryFile"
                        and isinstance(node.func.value, ast.Name)
                        and node.func.value.id in tempfile_aliases
                    ):
                        is_ntf = True
                    if is_ntf:
                        del_kw = [kw for kw in node.keywords if kw.arg == "delete"]
                        if not (
                            del_kw
                            and isinstance(del_kw[0].value, ast.Constant)
                            and del_kw[0].value.value is False
                        ):
                            violations.append(
                                f"{py_fp}:{node.lineno} calls NamedTemporaryFile without delete=False"
                            )

        shell_del_re = re.compile(
            r"(?i)\b(Remove-Item|rm|del|erase|rmdir|rd)\b"
        )
        for sc_fp in script_files:
            for idx, line in enumerate(sc_fp.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
                stripped = line.strip()
                if not stripped or stripped.startswith(("#", "::", "REM ", "rem ")):
                    continue
                if shell_del_re.search(stripped):
                    violations.append(f"{sc_fp}:{idx} contains shell delete command: {stripped}")

        self.assertEqual(
            violations,
            [],
            "Forbidden file deletion APIs detected:\n" + "\n".join(violations),
        )
