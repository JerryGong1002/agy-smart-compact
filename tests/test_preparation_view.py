"""The pre-checkpoint fast path must match the archival parser's output."""
import json
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from smart_compact.continuity import prepared_state
from smart_compact.lifecycle import _prepare
from smart_compact.transcript_parser import parse_session_logs
from smart_compact.trajectory_compressor import estimate_tokens_v1
from tests import make_test_run_dir
from tests.fixtures import paired_logs


class PreparationViewTest(TestCase):
    def check_same(self, compact, full=None):
        all_rows = parse_session_logs(compact, full, capture_attachments=False)
        preview = parse_session_logs(compact, full, capture_attachments=False, preparation_only=True)
        for budget in (110, 371, 400, 1600):
            self.assertEqual(prepared_state(all_rows, budget), prepared_state(preview, budget))
        by_seq = {r.seq_no: r for r in all_rows}
        for row in preview:
            self.assertEqual(row, by_seq[row.seq_no])
        return all_rows, preview

    def test_paired_and_rewound_logs(self):
        for reset in (False, True):
            parent = paired_logs(reset=reset)
            self.check_same(parent / "transcript.jsonl", parent / "transcript_full.jsonl")

    def test_bulk_output_skipped_after_branching_and_tool_pairing(self):
        root = make_test_run_dir("preview")
        path = root / "transcript.jsonl"
        rows = []
        def add(kind, text="", source="MODEL", **extra):
            rows.append(dict(type=kind,source=source,step_index=len(rows),status="DONE",content=text,**extra))
        add("USER_INPUT", "目标：检查 release.py。", "USER_EXPLICIT")
        add("GENERIC", "inert data " * 30000)
        add("PLANNER_RESPONSE", tool_calls=[
            {"id":"one", "name":"run_command", "args":{"CommandLine":"pytest release.py"}},
            {"id":"two", "name":"write_file", "args":{"Path":"release.py"}},
        ])
        add("SYSTEM_MESSAGE", "Synthetic " * 1000, "SYSTEM_SDK")
        add("GENERIC", "written", tool_call_id="two")
        add("GENERIC", "Command exited with code 1.\n1 failed", tool_call_id="one")
        add("GENERIC", "Command exited with code 0. OK")
        add("PLANNER_RESPONSE", tool_calls=[
            {"name":"run_command", "args":{"CommandLine":"pytest other.py"}}])
        add("CHECKPOINT", "summary", "SYSTEM")
        add("GENERIC", "Command exited with code 0. OK")
        add("USER_INPUT", "必须保留 TABLE88。", "USER_EXPLICIT")
        path.write_bytes(b"".join(json.dumps(r).encode()+b"\n" for r in rows))
        normal, preview = self.check_same(path)
        self.assertLess(len(preview), len(normal))
        self.assertEqual([r.seq_no for r in preview], [0,2,4,5,7,8,10])
        text = prepared_state(preview)
        self.assertIn("失败", text)
        self.assertIn("TABLE88", text)
        self.assertNotIn("验证通过", text)
        state = {"cycle":"test", "snapshot":"prior"}
        with patch("smart_compact.lifecycle.verified_export",side_effect=AssertionError("unexpected archive access")):
            body, _, _ = _prepare(path,None,root,root,state,"sample",False)
        self.assertIn("TABLE88",body)
        self.assertLessEqual(estimate_tokens_v1(body),400)

    def test_preview_never_reads_attachments_or_archival_cache(self):
        path = Path("unused.jsonl")
        for extra in ({}, {"capture_attachments":False, "include_thinking": True},
                      {"capture_attachments": False, "verified_prefix": []}):
            with self.assertRaises(ValueError):
                parse_session_logs(path, preparation_only=True, **extra)

    def test_large_delta_does_not_split_an_instruction(self):
        root = make_test_run_dir("late_delta")
        path = root / "transcript.jsonl"
        def add(step, text):
            row = dict(type="USER_INPUT", source="USER_EXPLICIT", step_index=step, content=text)
            with path.open("ab") as f:
                f.write(json.dumps(row).encode()+b"\n")
        add(0, "目标：核对最终参数。")
        state = {"cycle":"test"}
        _, _, state["prepared"] = _prepare(path,None,root,root,state,"sample",False)
        for i in range(1, 28):
            add(i, f"新增约束：必须保留每条源记录的 FLAG{i:02d} 编码标记。")
        body, _, _ = _prepare(path,None,root,root,state,"sample",True)
        self.assertIn("FLAG",body)
        self.assertLessEqual(estimate_tokens_v1(body),300)
        for line in body.splitlines()[3:]:
            self.assertTrue(line.endswith(("。","…")), line)
