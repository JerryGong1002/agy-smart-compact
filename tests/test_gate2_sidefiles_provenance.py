"""Gate 2: Dual-channel side-file discovery, 3-way orthogonal provenance, confinement, and secret/handoff redaction."""

from __future__ import annotations

import json
from pathlib import Path
from unittest import TestCase

from tests import (
    make_test_run_dir,
    sha256_file,
)


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows)
    path.write_bytes(payload.encode("utf-8"))


class TestGate2SidefilesProvenance(TestCase):
    """Release Gate 2: Step 41 dual side-file attribution, orthogonal truncation/carrier/redaction, and secret scrubbing."""

    def test_dual_sidefile_tracking_with_distinct_size_limits(self) -> None:
        from smart_compact.transcript_parser import parse_session_logs

        base = make_test_run_dir("gate2_limits") / ".system_generated"
        output = base / "steps" / "41" / "output.txt"
        task = base / "tasks" / "task-37.log"
        output.parent.mkdir(parents=True)
        task.parent.mkdir(parents=True)
        task.write_bytes(b"batch start\n" * 51270)
        body = (f"Batch\nStart\nTask: iso/task-37\nStatus: DONE\nLog: {task.as_uri()}\n"
                "Log output:\n<truncated 6065 lines>\n")
        output.write_bytes(body.encode().ljust(1328, b"x"))
        compact = base / "logs" / "transcript.jsonl"
        full = base / "logs" / "transcript_full.jsonl"
        for log in (compact, full):
            _write_jsonl(log, [dict(step_index=41, type="GENERIC", status="DONE",
                                    source="MODEL", content="steps/41/output.txt\n" + body, created_at="2026-01-01T00:00:00Z")])

        self.assertTrue(output.exists())
        self.assertTrue(task.exists())

        pre_s41_hash = sha256_file(output)
        pre_t37_hash = sha256_file(task)

        s41_bytes = output.read_bytes()
        t37_bytes = task.read_bytes()
        self.assertEqual(len(s41_bytes), 1328)
        self.assertEqual(len(t37_bytes), 615240)

        s41_lines = s41_bytes.decode("utf-8", errors="replace").splitlines()
        self.assertGreaterEqual(len(s41_lines), 7)
        self.assertEqual(s41_lines[6], "<truncated 6065 lines>")

        records_default = parse_session_logs(
            compact_path=compact, full_path=full, handoff_id="hf_gate2_default",
            side_file_max_bytes=262144,
        )
        records_large_cap = parse_session_logs(
            compact_path=compact, full_path=full, handoff_id="hf_gate2_large",
            side_file_max_bytes=1048576,
        )
        self.assertEqual(sha256_file(output), pre_s41_hash)
        self.assertEqual(sha256_file(task), pre_t37_hash)

        self.assertIsNotNone(records_default)
        self.assertIsNotNone(records_large_cap)
        assert records_default is not None and records_large_cap is not None

        step41_recs = [
            r for r in records_default if r.step_index == 41 and r.branch_state in ("ACTIVE", "INHERITED_PREFIX")
        ]
        self.assertEqual(len(step41_recs), 1)
        s41_rec = step41_recs[0]

        # Must discover BOTH steps/41/output.txt (1,328 B) AND tasks/task-37.log (615,240 B)
        att_by_name = {Path(a.uri.replace("file:///", "")).name: a for a in s41_rec.attachments}
        self.assertIn("output.txt", att_by_name)
        self.assertIn("task-37.log", att_by_name)

        out_att = att_by_name["output.txt"]
        self.assertEqual(out_att.byte_len, 1328)
        self.assertEqual(out_att.carrier, "SIDE_FILE_CAPTURED")
        self.assertEqual(out_att.upstream_completeness, "UPSTREAM_TRUNCATED")
        self.assertIsNotNone(out_att.captured_text)

        t37_att_default = att_by_name["task-37.log"]
        self.assertEqual(t37_att_default.byte_len, 615240)
        # Under default 256 KiB cap, 615,240 B > 262,144 B -> EXTERNAL_REF_ONLY
        self.assertEqual(t37_att_default.carrier, "EXTERNAL_REF_ONLY")

        # Under 1 MiB cap, tasks/task-37.log is ALSO captured independently
        step41_large = [
            r for r in records_large_cap if r.step_index == 41 and r.branch_state in ("ACTIVE", "INHERITED_PREFIX")
        ][0]
        att_large_by_name = {
            Path(a.uri.replace("file:///", "")).name: a for a in step41_large.attachments
        }
        t37_att_large = att_large_by_name["task-37.log"]
        self.assertEqual(t37_att_large.byte_len, 615240)
        self.assertEqual(t37_att_large.carrier, "SIDE_FILE_CAPTURED")
        self.assertIsNotNone(t37_att_large.captured_text)

    def test_step41_isomorphic_fixture_three_way_orthogonality(self) -> None:
        """Prove (carrier, upstream_completeness, redaction) are tracked independently per attachment."""
        from smart_compact.transcript_parser import parse_session_logs

        run_dir = make_test_run_dir("gate2_step41_ortho")
        sys_gen = run_dir / ".system_generated"
        logs_dir = sys_gen / "logs"
        step41_file = sys_gen / "steps" / "41" / "output.txt"
        task37_file = sys_gen / "tasks" / "task-37.log"

        step41_file.parent.mkdir(parents=True, exist_ok=True)
        task37_file.parent.mkdir(parents=True, exist_ok=True)

        task37_uri = "file:///" + task37_file.resolve().as_posix()

        # Attachment 1: convention steps/41/output.txt -> truncated upstream, no secrets
        s41_body = (
            "Created At: 2026-11-18T11:25:45+08:00\n"
            "Completed At: 2026-11-18T11:25:46+08:00\n"
            "Task: iso/task-37\n"
            "Status: DONE\n"
            f"Log: {task37_uri}\n"
            "Log output:\n"
            "<truncated 6065 lines>\n"
            '  "tool_mode": "code_mode_only"\n'
            "Last progress: 57s ago\n"
        )
        step41_file.write_bytes(s41_body.encode("utf-8"))

        # Attachment 2: explicit URI tasks/task-37.log -> UNTRUNCATED upstream, WITH secret token!
        t37_body = (
            "Full task-37 complete untruncated execution output.\n"
            "Auth header observed: Authorization: Bearer " + "q" * 36 + "\n"
            "Final status: completed cleanly.\n"
        )
        task37_file.write_bytes(t37_body.encode("utf-8"))

        inline_content = (
            "Created At: 2026-11-18T11:25:45+08:00\n"
            "Completed At: 2026-11-18T11:25:46+08:00\n"
            + s41_body
        )
        _write_jsonl(
            logs_dir / "transcript.jsonl",
            [
                {
                    "step_index": 41,
                    "source": "MODEL",
                    "type": "GENERIC",
                    "status": "DONE",
                    "created_at": "2026-11-18T03:25:45Z",
                    "content": inline_content,
                }
            ],
        )

        records = parse_session_logs(compact_path=logs_dir / "transcript.jsonl", full_path=None)
        self.assertEqual(len(records), 1)
        rec = records[0]
        self.assertGreaterEqual(len(rec.attachments), 2)

        by_name = {Path(a.uri.replace("file:///", "")).name: a for a in rec.attachments}
        a_out = by_name["output.txt"]
        a_log = by_name["task-37.log"]

        # output.txt: SIDE_FILE_CAPTURED + UPSTREAM_TRUNCATED + UNMODIFIED
        self.assertEqual(a_out.carrier, "SIDE_FILE_CAPTURED")
        self.assertEqual(a_out.upstream_completeness, "UPSTREAM_TRUNCATED")
        self.assertEqual(a_out.redaction, "UNMODIFIED")
        self.assertEqual(a_out.redaction_count, 0)

        # task-37.log: SIDE_FILE_CAPTURED + UNTRUNCATED + REDACTED
        self.assertEqual(a_log.carrier, "SIDE_FILE_CAPTURED")
        self.assertEqual(a_log.upstream_completeness, "UNTRUNCATED")
        self.assertEqual(a_log.redaction, "REDACTED")
        self.assertGreaterEqual(a_log.redaction_count, 1)
        self.assertNotIn("q" * 36, a_log.captured_text or "")

    def test_side_file_confinement_blocks_outside_uris_and_traversal(self) -> None:
        from smart_compact.transcript_parser import parse_session_logs

        run_dir = make_test_run_dir("gate2_confinement")
        outside_file = run_dir / "outside_private_secret.txt"
        outside_file.write_text("TOP_SECRET_OUTSIDE_CONTENT_DO_NOT_CAPTURE", encoding="utf-8")

        session_dir = run_dir / "session"
        logs_dir = session_dir / ".system_generated" / "logs"
        direct_uri = "file:///" + outside_file.resolve().as_posix()
        traversal_uri = (
            "file:///"
            + (session_dir / ".system_generated" / ".." / ".." / "outside_private_secret.txt")
            .as_posix()
        )

        _write_jsonl(
            logs_dir / "transcript.jsonl",
            [
                {
                    "step_index": 0,
                    "source": "MODEL",
                    "type": "GENERIC",
                    "status": "DONE",
                    "created_at": "2026-11-18T04:00:00Z",
                    "content": f"Check {direct_uri} and {traversal_uri}",
                    "media": [{"mime_type": "text/plain", "uri": direct_uri}],
                }
            ],
        )

        records = parse_session_logs(compact_path=logs_dir / "transcript.jsonl", full_path=None)
        self.assertEqual(len(records), 1)
        for att in records[0].attachments:
            self.assertNotEqual(att.carrier, "SIDE_FILE_CAPTURED")
            self.assertIsNone(att.captured_text)
            self.assertNotIn(
                "TOP_SECRET_OUTSIDE_CONTENT_DO_NOT_CAPTURE",
                json.dumps(att.to_dict(), ensure_ascii=False),
            )

    def test_convention_side_file_epoch_disambiguation_and_ambiguity(self) -> None:
        from smart_compact.transcript_parser import parse_session_logs

        # Subtest A: Content matches ONLY active epoch's step 2
        run_a = make_test_run_dir("gate2_epoch_disambig")
        sys_a = run_a / ".system_generated"
        side_a = sys_a / "steps" / "2" / "output.txt"
        side_a.parent.mkdir(parents=True, exist_ok=True)
        side_a.write_text("Result from active second epoch step 2\n", encoding="utf-8")

        _write_jsonl(
            sys_a / "logs" / "transcript.jsonl",
            [
                {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE", "created_at": "2026-11-18T01:00:00Z", "content": "q"},
                {"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-11-18T01:00:01Z", "content": "p1"},
                {"step_index": 2, "source": "MODEL", "type": "GENERIC", "status": "DONE", "created_at": "2026-11-18T01:00:02Z", "content": "Completely different superseded output\n"},
                # Rewind at step 1
                {"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-11-18T01:05:01Z", "content": "p1 retry"},
                {"step_index": 2, "source": "MODEL", "type": "GENERIC", "status": "DONE", "created_at": "2026-11-18T01:05:02Z", "content": "Created At: 2026-11-18T09:05:02+08:00\nResult from active second epoch step 2\n"},
            ],
        )
        recs_a = parse_session_logs(compact_path=sys_a / "logs" / "transcript.jsonl")
        sup_step2 = [r for r in recs_a if r.step_index == 2 and r.branch_state == "SUPERSEDED"][0]
        act_step2 = [r for r in recs_a if r.step_index == 2 and r.branch_state == "ACTIVE"][0]
        self.assertTrue(
            any(a.carrier == "SIDE_FILE_CAPTURED" for a in act_step2.attachments),
            f"Expected active step 2 to capture side-file, got {act_step2.attachments}",
        )
        self.assertFalse(
            any(a.carrier == "SIDE_FILE_CAPTURED" and not a.ambiguity_note for a in sup_step2.attachments)
        )

        # Subtest B: Identical step 2 content across two epochs -> SIDE_FILE_AMBIGUOUS
        run_b = make_test_run_dir("gate2_epoch_ambiguous")
        sys_b = run_b / ".system_generated"
        side_b = sys_b / "steps" / "2" / "output.txt"
        side_b.parent.mkdir(parents=True, exist_ok=True)
        shared_out = "Identical ambiguous tool output across both epochs\n"
        side_b.write_text(shared_out, encoding="utf-8")

        _write_jsonl(
            sys_b / "logs" / "transcript.jsonl",
            [
                {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE", "created_at": "2026-11-18T01:00:00Z", "content": "q"},
                {"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-11-18T01:00:01Z", "content": "p1"},
                {"step_index": 2, "source": "MODEL", "type": "GENERIC", "status": "DONE", "created_at": "2026-11-18T01:00:02Z", "content": shared_out},
                {"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-11-18T01:05:01Z", "content": "p1 retry"},
                {"step_index": 2, "source": "MODEL", "type": "GENERIC", "status": "DONE", "created_at": "2026-11-18T01:05:02Z", "content": shared_out},
            ],
        )
        recs_b = parse_session_logs(compact_path=sys_b / "logs" / "transcript.jsonl")
        step2_serialized = json.dumps(
            [r.to_dict() for r in recs_b if r.step_index == 2], ensure_ascii=False
        )
        self.assertIn("SIDE_FILE_AMBIGUOUS", step2_serialized)

    def test_secret_and_agy_handoff_redaction(self) -> None:
        from smart_compact.models import redact_secrets
        from smart_compact.transcript_parser import parse_session_logs

        clean_txt, clean_cnt = redact_secrets("Normal benign technical discussion with sk_short.")
        self.assertEqual(clean_cnt, 0)
        self.assertEqual(clean_txt, "Normal benign technical discussion with sk_short.")

        # Deliberately synthetic strings exercise each supported redaction rule.
        raw_secrets = [
            "Bearer " + "a" * 40,
            "sk-proj-" + "b" * 42,
            "AIza" + "c" * 35,
            "x-codeium-csrf-token: " + "0" * 32,
            "agy-handoff://hf_example#" + "d" * 43,
        ]
        combined = (
            f"Auth: {raw_secrets[0]}\n"
            f"OpenAI: {raw_secrets[1]}\n"
            f"Google: {raw_secrets[2]}\n"
            f"Header {raw_secrets[3]}\n"
            f"Prior ledger [link]({raw_secrets[4]}) and \"{raw_secrets[4]}\"\n"
        )
        scrubbed, count = redact_secrets(combined)
        self.assertGreaterEqual(count, 6)
        for value in ("a" * 40, "b" * 42, "c" * 35, "0" * 32, "d" * 43):
            self.assertNotIn(value, scrubbed)

        # End-to-end check through parse_session_logs (both content and thinking)
        run_dir = make_test_run_dir("gate2_redaction_e2e")
        c_path = run_dir / ".system_generated" / "logs" / "transcript.jsonl"
        _write_jsonl(
            c_path,
            [
                {
                    "step_index": 0,
                    "source": "USER_EXPLICIT",
                    "type": "USER_INPUT",
                    "status": "DONE",
                    "created_at": "2026-11-18T02:00:00Z",
                    "content": f"Attached @STATE_LEDGER with {raw_secrets[4]} and key {raw_secrets[1]}",
                    "thinking": f"Internal reasoning saw {raw_secrets[2]}",
                }
            ],
        )
        recs = parse_session_logs(compact_path=c_path, include_thinking=True)
        self.assertEqual(len(recs), 1)
        self.assertEqual(recs[0].redaction, "REDACTED")
        self.assertGreaterEqual(recs[0].redaction_count, 2)
        self.assertNotIn("d" * 43, recs[0].content)
        self.assertNotIn("b" * 42, recs[0].content)
        self.assertNotIn("c" * 35, recs[0].thinking or "")

    def test_audit_h3_bare_capability_repackaging_and_logs_uri_thinking_isolation(self) -> None:
        """Regression for H3 & explicit logs/ URI: scrub bare capability args/JSON and never capture raw transcript_full.jsonl."""
        from smart_compact.transcript_parser import parse_session_logs

        run_dir = make_test_run_dir("gate2_audit_h3")
        logs_dir = run_dir / ".system_generated" / "logs"
        c_path = logs_dir / "transcript.jsonl"
        f_path = logs_dir / "transcript_full.jsonl"

        bare_tok_1, bare_tok_2, bare_tok_3, bare_tok_4 = (c * 43 for c in "abcd")
        f_uri = "file:///" + f_path.resolve().as_posix()

        rows = [
            {
                "step_index": 0,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "created_at": "2026-11-18T05:00:00Z",
                "content": (
                    f'Calling recall with {{"capability": "{bare_tok_2}"}}, '
                    f'compact-escaped {{"capability":"\\"{bare_tok_4}\\""}}, '
                    f"and capability={bare_tok_3} on {f_uri}"
                ),
                "thinking": "TOP_SECRET_INTERNAL_CHAIN_OF_THOUGHT_8899",
                "tool_calls": [
                    {
                        "name": "episodic_search",
                        "args": {
                            "handoff_id": "hf_prior_pkg",
                            "capability": bare_tok_1,
                            "query": "test",
                        },
                    }
                ],
            }
        ]
        _write_jsonl(c_path, rows)
        _write_jsonl(f_path, rows)

        recs = parse_session_logs(compact_path=c_path, full_path=f_path, include_thinking=False)
        self.assertEqual(len(recs), 1)
        serialized = json.dumps(recs[0].to_dict(), ensure_ascii=False)

        self.assertNotIn(bare_tok_1, serialized)
        self.assertNotIn(bare_tok_2, serialized)
        self.assertNotIn(bare_tok_3, serialized)
        self.assertNotIn(bare_tok_4, serialized)
        self.assertNotIn("TOP_SECRET_INTERNAL_CHAIN_OF_THOUGHT_8899", serialized)
