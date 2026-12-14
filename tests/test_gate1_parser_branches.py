"""Gate 1: Two-pass pairing, exact truncation byte syntax, crossing window, branch inheritance, and concurrent mutation."""

from __future__ import annotations

import builtins
import json
import os
from pathlib import Path
import re
from unittest import TestCase, mock

from tests.fixtures import paired_logs
from tests import (
    make_test_run_dir,
    sha256_file,
)


def _make_step(
    step_index: int,
    *,
    source: str = "MODEL",
    step_type: str = "PLANNER_RESPONSE",
    created_at: str = "2026-11-18T04:00:00Z",
    content: str = "",
    thinking: str | None = None,
    tool_calls: list[dict] | None = None,
    truncated_fields: list[str] | None = None,
) -> dict:
    obj: dict = {
        "step_index": step_index,
        "source": source,
        "type": step_type,
        "status": "DONE",
        "created_at": created_at,
    }
    if content:
        obj["content"] = content
    if thinking is not None:
        obj["thinking"] = thinking
    if tool_calls is not None:
        obj["tool_calls"] = tool_calls
    if truncated_fields:
        obj["truncated_fields"] = truncated_fields
    return obj


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows)
    path.write_bytes(text.encode("utf-8"))


class TestGate1ParserBranches(TestCase):
    """Release Gate 1: Two-pass transcript pairing and branch state machine verification."""

    def test_models_constants_and_roundtrip(self) -> None:
        from smart_compact.models import (
            ArchivedRecord,
            AttachmentRecord,
            BRANCH_STATES,
            CARRIER_VALUES,
            COMPLETENESS_VALUES,
            PAIRING_STATES,
            REDACTION_VALUES,
        )

        self.assertEqual(
            tuple(CARRIER_VALUES),
            (
                "INLINE_FULL",
                "INLINE_COMPACT",
                "SIDE_FILE_CAPTURED",
                "EXTERNAL_REF_ONLY",
                "MISSING",
            ),
        )
        self.assertEqual(
            tuple(COMPLETENESS_VALUES),
            ("UNTRUNCATED", "UPSTREAM_TRUNCATED", "UNKNOWN"),
        )
        self.assertEqual(tuple(REDACTION_VALUES), ("UNMODIFIED", "REDACTED"))
        self.assertEqual(
            tuple(BRANCH_STATES),
            ("ACTIVE", "INHERITED_PREFIX", "SUPERSEDED", "UNDETERMINED"),
        )
        self.assertEqual(
            tuple(PAIRING_STATES),
            ("PAIR_VERIFIED", "COMPACT_ONLY", "FULL_ONLY", "PAIR_AMBIGUOUS"),
        )

        att = AttachmentRecord(
            kind="step_output",
            uri="file:///tmp/.system_generated/steps/1/output.txt",
            captured_text="captured sample",
            byte_len=15,
            sha256="a" * 64,
            carrier="SIDE_FILE_CAPTURED",
            upstream_completeness="UNTRUNCATED",
            redaction="UNMODIFIED",
            redaction_count=0,
            ambiguity_note=None,
        )
        rec = ArchivedRecord(
            record_id="hf_test:r0000",
            seq_no=0,
            step_index=1,
            epoch_id=0,
            branch_state="ACTIVE",
            pairing_state="PAIR_VERIFIED",
            source="MODEL",
            step_type="PLANNER_RESPONSE",
            created_at="2026-11-18T00:00:00Z",
            content="hello world",
            thinking=None,
            tool_calls=[{"name": "read_file", "args": {"Path": "foo.txt"}}],
            input_tokens=100,
            cache_read_tokens=20,
            output_tokens=15,
            carrier="INLINE_FULL",
            upstream_completeness="UNTRUNCATED",
            redaction="UNMODIFIED",
            redaction_count=0,
            provenance={"compact_line": 1, "full_line": 1},
            attachments=[att],
        )
        restored = ArchivedRecord.from_dict(rec.to_dict())
        self.assertEqual(restored.to_dict(), rec.to_dict())
        self.assertEqual(len(restored.attachments), 1)
        self.assertEqual(restored.attachments[0].carrier, "SIDE_FILE_CAPTURED")

    def test_crossing_and_exact_truncated_bytes(self) -> None:
        from smart_compact.transcript_parser import parse_session_logs

        logs = paired_logs()
        compact_path = logs / "transcript.jsonl"
        full_path = logs / "transcript_full.jsonl"
        self.assertTrue(compact_path.exists(), f"Missing {compact_path}")
        self.assertTrue(full_path.exists(), f"Missing {full_path}")

        pre_c_hash = sha256_file(compact_path)
        pre_f_hash = sha256_file(full_path)

        # Ground-truth check of the 4 exact omitted UTF-8 byte spans on lines 16, 18, 21
        c_lines = compact_path.read_text(encoding="utf-8").splitlines()
        f_lines = full_path.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(c_lines), 21)
        self.assertEqual(len(f_lines), 21)

        delim_re = re.compile(r"\n<truncated (\d+) bytes>\n")
        observed_gaps: list[tuple[int, str, int]] = []
        for line_no in (16, 18, 21):
            c_obj = json.loads(c_lines[line_no - 1])
            f_obj = json.loads(f_lines[line_no - 1])
            for field in c_obj.get("truncated_fields", []):
                m = delim_re.search(c_obj[field])
                self.assertIsNotNone(m, f"Expected delimiter on line {line_no} {field}")
                assert m is not None
                declared = int(m.group(1))
                prefix = c_obj[field][: m.start()]
                suffix = c_obj[field][m.end() :]
                full_val = f_obj[field]
                self.assertTrue(full_val.startswith(prefix))
                self.assertTrue(full_val.endswith(suffix))
                actual = (
                    len(full_val.encode("utf-8"))
                    - len(prefix.encode("utf-8"))
                    - len(suffix.encode("utf-8"))
                )
                self.assertEqual(actual, declared)
                observed_gaps.append((line_no, field, actual))

        self.assertEqual(
            observed_gaps,
            [
                (16, "content", 10043),
                (18, "content", 12274),
                (21, "content", 8186),
                (21, "thinking", 3343),
            ],
        )

        # Parse with include_thinking=True to verify both content and thinking restoration
        records_with_thinking = parse_session_logs(
            compact_path=compact_path,
            full_path=full_path,
            handoff_id="hf_gate1_crossing",
            include_thinking=True,
        )
        # Parse with default include_thinking=False to verify thinking stripping
        records_no_thinking = parse_session_logs(
            compact_path=compact_path,
            full_path=full_path,
            handoff_id="hf_gate1_crossing_nothink",
            include_thinking=False,
        )

        # Verify read-only invariance on synthetic input files
        self.assertEqual(sha256_file(compact_path), pre_c_hash)
        self.assertEqual(sha256_file(full_path), pre_f_hash)

        # All 21 records must pair 1-to-1 (including C12->F13 and C13->F12 crossing!)
        self.assertEqual(len(records_with_thinking), 21)
        for rec in records_with_thinking:
            self.assertEqual(
                rec.pairing_state,
                "PAIR_VERIFIED",
                f"Expected PAIR_VERIFIED on step={rec.step_index}, got {rec.pairing_state}",
            )

        # First 8 records (lines 1..8, step_index 0..7 before reset at line 9) -> SUPERSEDED
        superseded = [r for r in records_with_thinking if r.branch_state == "SUPERSEDED"]
        active = [r for r in records_with_thinking if r.branch_state == "ACTIVE"]
        self.assertEqual(len(superseded), 8)
        self.assertEqual(len(active), 13)
        self.assertEqual([r.step_index for r in active], list(range(13)))

        # All 13 active records must share the exact same epoch_id
        active_epochs = {r.epoch_id for r in active}
        self.assertEqual(len(active_epochs), 1)

        active_by_step = {r.step_index: r for r in active}

        # Verify C12->F13 (step_index=3 PLANNER_RESPONSE) and C13->F12 (step_index=4 LIST_DIRECTORY)
        step3 = active_by_step[3]
        step4 = active_by_step[4]
        self.assertEqual(step3.step_type, "PLANNER_RESPONSE")
        self.assertEqual(step4.step_type, "LIST_DIRECTORY")
        self.assertEqual(step3.pairing_state, "PAIR_VERIFIED")
        self.assertEqual(step4.pairing_state, "PAIR_VERIFIED")
        self.assertEqual(step3.epoch_id, step4.epoch_id)

        # Verify lines 16 (step 7), 18 (step 9), 21 (step 12) have full untruncated content restored
        f16 = json.loads(f_lines[15])
        f18 = json.loads(f_lines[17])
        f21 = json.loads(f_lines[20])

        for step_no, f_obj in ((7, f16), (9, f18), (12, f21)):
            rec = active_by_step[step_no]
            self.assertEqual(rec.carrier, "INLINE_FULL")
            self.assertEqual(rec.upstream_completeness, "UNTRUNCATED")
            self.assertNotIn("<truncated ", rec.content)
            self.assertEqual(rec.content, f_obj["content"])

        self.assertNotIn("<truncated ", active_by_step[12].thinking or "")
        self.assertEqual(active_by_step[12].thinking, f21["thinking"])

        # Default include_thinking=False must omit thinking across all records
        for rec in records_no_thinking:
            self.assertIsNone(rec.thinking)

    def test_branch_reset_and_compact_only_mode(self) -> None:
        from smart_compact.transcript_parser import parse_session_logs

        logs = paired_logs(reset=True)
        compact_path = logs / "transcript.jsonl"
        full_path = logs / "transcript_full.jsonl"
        pre_c_hash = sha256_file(compact_path)
        pre_f_hash = sha256_file(full_path)

        paired_records = parse_session_logs(
            compact_path=compact_path,
            full_path=full_path,
            handoff_id="hf_gate1_reset",
        )
        compact_only_records = parse_session_logs(
            compact_path=compact_path,
            full_path=None,
            handoff_id="hf_gate1_reset_compact",
        )

        self.assertEqual(sha256_file(compact_path), pre_c_hash)
        self.assertEqual(sha256_file(full_path), pre_f_hash)

        # Line 24 resets step_index back to 0, so lines 1..23 (steps 0..22) must be SUPERSEDED
        superseded = [r for r in paired_records if r.branch_state == "SUPERSEDED"]
        active = [r for r in paired_records if r.branch_state == "ACTIVE"]
        self.assertGreaterEqual(len(superseded), 23)
        self.assertGreater(len(active), 10)

        for r in compact_only_records:
            self.assertEqual(r.pairing_state, "COMPACT_ONLY")

    def test_mid_conversation_rewind_preserves_inherited_prefix(self) -> None:
        from smart_compact.transcript_parser import parse_session_logs

        run_dir = make_test_run_dir("gate1_rewind")
        compact_path = run_dir / ".system_generated" / "logs" / "transcript.jsonl"

        # Epoch 0: steps 0..5 -> Rewind at step 3 (Epoch 1: 3..6)
        rows = [
            _make_step(0, source="USER_EXPLICIT", step_type="USER_INPUT", content="req 0"),
            _make_step(1, content="resp 1"),
            _make_step(2, content="resp 2"),
            _make_step(3, content="old resp 3"),
            _make_step(4, content="old resp 4"),
            _make_step(5, content="old resp 5"),
            _make_step(3, content="new resp 3"),
            _make_step(4, content="new resp 4"),
            _make_step(5, content="new resp 5"),
            _make_step(6, content="new resp 6"),
        ]
        _write_jsonl(compact_path, rows)

        records = parse_session_logs(compact_path=compact_path, full_path=None)
        self.assertEqual(len(records), 10)

        inherited = [r for r in records if r.branch_state == "INHERITED_PREFIX"]
        superseded = [r for r in records if r.branch_state == "SUPERSEDED"]
        active = [r for r in records if r.branch_state == "ACTIVE"]

        self.assertEqual([r.step_index for r in inherited], [0, 1, 2])
        self.assertEqual([r.step_index for r in superseded], [3, 4, 5])
        self.assertEqual([r.content for r in superseded], ["old resp 3", "old resp 4", "old resp 5"])
        self.assertEqual([r.step_index for r in active], [3, 4, 5, 6])
        self.assertEqual(
            [r.content for r in active],
            ["new resp 3", "new resp 4", "new resp 5", "new resp 6"],
        )
        self.assertGreater(active[0].epoch_id, inherited[0].epoch_id)

        # Second deeper rewind at step 1: only step 0 stays INHERITED_PREFIX
        run_dir2 = make_test_run_dir("gate1_double_rewind")
        compact_path2 = run_dir2 / ".system_generated" / "logs" / "transcript.jsonl"
        rows2 = rows + [
            _make_step(1, content="third branch 1"),
            _make_step(2, content="third branch 2"),
        ]
        _write_jsonl(compact_path2, rows2)
        records2 = parse_session_logs(compact_path=compact_path2, full_path=None)

        inherited2 = [r for r in records2 if r.branch_state == "INHERITED_PREFIX"]
        superseded2 = [r for r in records2 if r.branch_state == "SUPERSEDED"]
        active2 = [r for r in records2 if r.branch_state == "ACTIVE"]
        self.assertEqual([r.step_index for r in inherited2], [0])
        self.assertEqual(len(superseded2), 9)
        self.assertEqual([r.step_index for r in active2], [1, 2])
        self.assertEqual([r.content for r in active2], ["third branch 1", "third branch 2"])

    def test_out_of_order_unseen_gap_fill_stays_same_branch(self) -> None:
        from smart_compact.transcript_parser import parse_session_logs

        run_dir = make_test_run_dir("gate1_gap_fill")
        compact_path = run_dir / ".system_generated" / "logs" / "transcript.jsonl"

        # Steps flushed out of order as 0, 1, 2, 4, 3, 5 (3 was unseen before 4)
        rows = [
            _make_step(0, source="USER_EXPLICIT", step_type="USER_INPUT", content="u0"),
            _make_step(1, content="s1"),
            _make_step(2, content="s2"),
            _make_step(4, content="s4"),
            _make_step(3, content="s3"),
            _make_step(5, content="s5"),
        ]
        _write_jsonl(compact_path, rows)
        records = parse_session_logs(compact_path=compact_path, full_path=None)

        self.assertEqual(len(records), 6)
        self.assertTrue(all(r.branch_state == "ACTIVE" for r in records))
        self.assertEqual(len({r.epoch_id for r in records}), 1)
        self.assertEqual([r.step_index for r in records], [0, 1, 2, 3, 4, 5])

    def test_ambiguous_and_unanchored_full_only_marked_undetermined_without_superseding_tail(
        self,
    ) -> None:
        from smart_compact.transcript_parser import parse_session_logs

        # Subtest A: PAIR_AMBIGUOUS at step 2 must NOT supersede valid tail steps 3, 4
        run_dir_a = make_test_run_dir("gate1_pair_ambiguous")
        c_path_a = run_dir_a / ".system_generated" / "logs" / "transcript.jsonl"
        f_path_a = run_dir_a / ".system_generated" / "logs" / "transcript_full.jsonl"

        c_trunc = "HEAD\n<truncated 20 bytes>\nTAIL"
        f_cand_1 = "HEAD" + ("A" * 20) + "TAIL"
        f_cand_2 = "HEAD" + ("B" * 20) + "TAIL"

        c_rows_a = [
            _make_step(0, source="USER_EXPLICIT", step_type="USER_INPUT", content="start"),
            _make_step(1, content="step1"),
            _make_step(2, step_type="VIEW_FILE", content=c_trunc, truncated_fields=["content"]),
            _make_step(3, content="valid tail 3"),
            _make_step(4, content="valid tail 4"),
        ]
        f_rows_a = [
            _make_step(0, source="USER_EXPLICIT", step_type="USER_INPUT", content="start"),
            _make_step(1, content="step1"),
            _make_step(2, step_type="VIEW_FILE", content=f_cand_1),
            _make_step(2, step_type="VIEW_FILE", content=f_cand_2),
            _make_step(3, content="valid tail 3"),
            _make_step(4, content="valid tail 4"),
        ]
        _write_jsonl(c_path_a, c_rows_a)
        _write_jsonl(f_path_a, f_rows_a)

        recs_a = parse_session_logs(compact_path=c_path_a, full_path=f_path_a)
        undetermined_a = [r for r in recs_a if r.branch_state == "UNDETERMINED"]
        self.assertGreaterEqual(len(undetermined_a), 1)
        self.assertTrue(
            any(r.pairing_state == "PAIR_AMBIGUOUS" for r in undetermined_a),
            f"Expected PAIR_AMBIGUOUS in {[r.pairing_state for r in recs_a]}",
        )
        # Valid tail steps 3 and 4 MUST remain ACTIVE (never downgraded to SUPERSEDED!)
        active_steps_a = {r.step_index: r for r in recs_a if r.branch_state == "ACTIVE"}
        self.assertIn(0, active_steps_a)
        self.assertIn(1, active_steps_a)
        self.assertIn(3, active_steps_a)
        self.assertIn(4, active_steps_a)
        self.assertEqual(
            [r for r in recs_a if r.branch_state == "SUPERSEDED"],
            [],
            "Ambiguous pair must NEVER trigger phantom retry superseding valid active steps!",
        )

        # Subtest B: Unanchored FULL_ONLY with duplicate step_index=1 must be UNDETERMINED
        run_dir_b = make_test_run_dir("gate1_unanchored_full_only")
        c_path_b = run_dir_b / ".system_generated" / "logs" / "transcript.jsonl"
        f_path_b = run_dir_b / ".system_generated" / "logs" / "transcript_full.jsonl"

        c_rows_b = [
            _make_step(0, source="USER_EXPLICIT", step_type="USER_INPUT", content="u0"),
            _make_step(1, content="paired 1"),
            _make_step(2, content="paired 2"),
            _make_step(3, content="paired 3"),
        ]
        f_rows_b = [
            _make_step(0, source="USER_EXPLICIT", step_type="USER_INPUT", content="u0"),
            _make_step(1, content="paired 1"),
            _make_step(2, content="paired 2"),
            _make_step(1, content="stray full only 1 with different text"),
            _make_step(3, content="paired 3"),
        ]
        _write_jsonl(c_path_b, c_rows_b)
        _write_jsonl(f_path_b, f_rows_b)

        recs_b = parse_session_logs(compact_path=c_path_b, full_path=f_path_b)
        full_only_b = [r for r in recs_b if r.pairing_state == "FULL_ONLY"]
        self.assertEqual(len(full_only_b), 1)
        self.assertEqual(full_only_b[0].branch_state, "UNDETERMINED")
        self.assertEqual(
            [r.step_index for r in recs_b if r.branch_state == "ACTIVE"],
            [0, 1, 2, 3],
        )
        self.assertEqual([r for r in recs_b if r.branch_state == "SUPERSEDED"], [])

        # Subtest C: Exact omitted UTF-8 byte mismatch rejected
        run_dir_c = make_test_run_dir("gate1_byte_len_mismatch")
        c_path_c = run_dir_c / ".system_generated" / "logs" / "transcript.jsonl"
        f_path_c = run_dir_c / ".system_generated" / "logs" / "transcript_full.jsonl"
        _write_jsonl(
            c_path_c,
            [
                _make_step(
                    0,
                    step_type="VIEW_FILE",
                    content="PFX\n<truncated 50 bytes>\nSFX",
                    truncated_fields=["content"],
                )
            ],
        )
        # 51 bytes instead of 50 bytes!
        _write_jsonl(
            f_path_c,
            [_make_step(0, step_type="VIEW_FILE", content="PFX" + ("X" * 51) + "SFX")],
        )
        recs_c = parse_session_logs(compact_path=c_path_c, full_path=f_path_c)
        self.assertTrue(all(r.pairing_state != "PAIR_VERIFIED" for r in recs_c))

    def test_concurrent_mutation_and_rotation_detection(self) -> None:
        from smart_compact.models import SourceConcurrentMutationError
        from smart_compact.transcript_parser import parse_session_logs

        # Subtest A: Same-length byte mutation between initial read and verification
        run_dir = make_test_run_dir("gate1_concurrent_mutation")
        c_path = run_dir / ".system_generated" / "logs" / "transcript.jsonl"
        _write_jsonl(
            c_path,
            [
                _make_step(0, source="USER_EXPLICIT", step_type="USER_INPUT", content="alpha_beta"),
                _make_step(1, content="gamma_delta"),
            ],
        )

        real_open = builtins.open
        target_resolved = c_path.resolve()
        open_count = 0

        class _MutatedSecondReadProxy:
            """Return altered bytes on verification re-read without rewriting any file on disk."""

            def __init__(self, fh):
                self._fh = fh

            def __getattr__(self, name: str):
                return getattr(self._fh, name)

            def read(self, *r_args, **r_kwargs):
                data = self._fh.read(*r_args, **r_kwargs)
                if isinstance(data, (bytes, bytearray)) and b"alpha_beta" in data:
                    return bytes(data).replace(b"alpha_beta", b"Alpha_beta", 1)
                return data

            def __enter__(self):
                self._fh.__enter__()
                return self

            def __exit__(self, exc_type, exc, tb):
                return self._fh.__exit__(exc_type, exc, tb)

        def _hooked_open(file, *args, **kwargs):
            nonlocal open_count
            fh = real_open(file, *args, **kwargs)
            try:
                if Path(file).resolve() == target_resolved:
                    open_count += 1
                    if open_count >= 2:
                        return _MutatedSecondReadProxy(fh)
            except Exception:
                pass
            return fh

        with mock.patch("builtins.open", side_effect=_hooked_open), mock.patch(
            "io.open", side_effect=_hooked_open
        ):
            with self.assertRaises(SourceConcurrentMutationError):
                parse_session_logs(compact_path=c_path, full_path=None)

        # Subtest B: File rotation (changed st_ino) between pre-stat and post-stat
        run_dir_rot = make_test_run_dir("gate1_rotation")
        c_path_rot = run_dir_rot / ".system_generated" / "logs" / "transcript.jsonl"
        _write_jsonl(c_path_rot, [_make_step(0, content="stable content")])
        rot_resolved = c_path_rot.resolve()
        real_os_stat = os.stat
        stat_calls = 0

        def _hooked_stat(path, *args, **kwargs):
            nonlocal stat_calls
            st = real_os_stat(path, *args, **kwargs)
            try:
                if Path(path).resolve() == rot_resolved:
                    stat_calls += 1
                    if stat_calls >= 2:
                        vals = list(st)
                        vals[1] = st.st_ino + 1234567  # simulate rotated inode
                        return os.stat_result(vals)
            except Exception:
                pass
            return st

        with mock.patch("os.stat", side_effect=_hooked_stat):
            with self.assertRaises(SourceConcurrentMutationError):
                parse_session_logs(compact_path=c_path_rot, full_path=None)

    def test_audit_h4_identical_copies_ambiguous_and_bool_int_strictness(self) -> None:
        """Regression for H4 & parser strictness: identical duplicate copies stay UNDETERMINED; bool != int; non-LF tail ignored."""
        from smart_compact.transcript_parser import parse_session_logs

        # 1. H4: Steps 0, 1, 2, 1 with 100% identical step=1 copies in both C and F within window_size
        run_h4 = make_test_run_dir("gate1_audit_h4")
        c_h4 = run_h4 / ".system_generated" / "logs" / "transcript.jsonl"
        f_h4 = run_h4 / ".system_generated" / "logs" / "transcript_full.jsonl"
        dup_step1 = _make_step(1, created_at="2026-11-18T04:00:01Z", content="identical copy")
        stream_rows = [
            _make_step(0, source="USER_EXPLICIT", step_type="USER_INPUT", content="u0"),
            dup_step1,
            _make_step(2, created_at="2026-11-18T04:00:02Z", content="valid step 2 must stay active"),
            dict(dup_step1),
        ]
        _write_jsonl(c_h4, stream_rows)
        _write_jsonl(f_h4, stream_rows)

        recs_h4 = parse_session_logs(compact_path=c_h4, full_path=f_h4)
        step2_recs = [r for r in recs_h4 if r.step_index == 2]
        self.assertEqual(len(step2_recs), 1)
        self.assertEqual(
            step2_recs[0].branch_state,
            "ACTIVE",
            "Ambiguous duplicate step=1 copies MUST NOT supersede valid step=2!",
        )
        step1_recs = [r for r in recs_h4 if r.step_index == 1]
        self.assertTrue(all(r.pairing_state == "PAIR_AMBIGUOUS" for r in step1_recs))
        self.assertTrue(all(r.branch_state == "UNDETERMINED" for r in step1_recs))

        # 2. Strict JSON scalar type equality: bool True must NEVER match int 1
        run_bool = make_test_run_dir("gate1_audit_bool_int")
        c_bool = run_bool / ".system_generated" / "logs" / "transcript.jsonl"
        f_bool = run_bool / ".system_generated" / "logs" / "transcript_full.jsonl"
        _write_jsonl(
            c_bool,
            [_make_step(0, tool_calls=[{"name": "t", "args": {"flag": True}}])],
        )
        _write_jsonl(
            f_bool,
            [_make_step(0, tool_calls=[{"name": "t", "args": {"flag": 1}}])],
        )
        recs_bool = parse_session_logs(compact_path=c_bool, full_path=f_bool)
        self.assertTrue(all(r.pairing_state != "PAIR_VERIFIED" for r in recs_bool))

        # 3. Trailing unterminated line without '\n' must NOT be consumed
        run_nl = make_test_run_dir("gate1_audit_trailing_non_lf")
        c_nl = run_nl / ".system_generated" / "logs" / "transcript.jsonl"
        c_nl.parent.mkdir(parents=True, exist_ok=True)
        complete_line = json.dumps(_make_step(0, content="closed line")) + "\n"
        unclosed_line = json.dumps(_make_step(1, content="unflushed line without newline"))
        c_nl.write_bytes((complete_line + unclosed_line).encode("utf-8"))
        recs_nl = parse_session_logs(compact_path=c_nl, full_path=None)
        self.assertEqual(len(recs_nl), 1)
        self.assertEqual(recs_nl[0].content, "closed line")

        # 4. Truncated tool_calls with distinct call IDs must NEVER pair
        run_tcid = make_test_run_dir("gate1_audit_tc_id")
        c_tcid = run_tcid / ".system_generated" / "logs" / "transcript.jsonl"
        f_tcid = run_tcid / ".system_generated" / "logs" / "transcript_full.jsonl"
        _write_jsonl(
            c_tcid,
            [
                _make_step(
                    0,
                    tool_calls=[
                        {
                            "id": "call_A",
                            "name": "write_file",
                            "args": {"Content": '"PFX\n<truncated 10 bytes>\nSFX"'},
                        }
                    ],
                    truncated_fields=["tool_calls"],
                )
            ],
        )
        _write_jsonl(
            f_tcid,
            [
                _make_step(
                    0,
                    tool_calls=[
                        {
                            "id": "call_B",
                            "name": "write_file",
                            "args": {"Content": "PFX" + ("X" * 10) + "SFX"},
                        }
                    ],
                )
            ],
        )
        recs_tcid = parse_session_logs(compact_path=c_tcid, full_path=f_tcid)
        self.assertTrue(all(r.pairing_state != "PAIR_VERIFIED" for r in recs_tcid))
