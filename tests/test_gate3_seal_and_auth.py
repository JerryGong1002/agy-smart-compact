"""Gate 3: Atomic PUBLISHED.seal verification, cross-package capability isolation (cold & cached), record_count integrity, and single-writer immutability."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import sys
import threading
from unittest import TestCase

from tests import McpStdioClient, make_test_run_dir, sha256_file, snapshot_tree


def _sample_record(handoff_id: str, seq_no: int, text: str):
    from smart_compact.models import ArchivedRecord

    return ArchivedRecord(
        record_id=f"{handoff_id}:r{seq_no:04d}",
        seq_no=seq_no,
        step_index=seq_no,
        epoch_id=0,
        branch_state="ACTIVE",
        pairing_state="PAIR_VERIFIED",
        source="USER_EXPLICIT" if seq_no == 0 else "MODEL",
        step_type="USER_INPUT" if seq_no == 0 else "PLANNER_RESPONSE",
        created_at="2026-11-18T04:10:00Z",
        content=text,
        thinking=None,
        tool_calls=[],
        input_tokens=50,
        cache_read_tokens=0,
        output_tokens=25,
        carrier="INLINE_FULL",
        upstream_completeness="UNTRUNCATED",
        redaction="UNMODIFIED",
        redaction_count=0,
        provenance={"compact_line": seq_no + 1},
        attachments=[],
    )


def _ledger_template(handoff_id: str, placeholder: str, label: str) -> str:
    return (
        f"# STATE LEDGER ({handoff_id})\n\n"
        f"- Capability URI: `agy-handoff://{handoff_id}#{placeholder}`\n"
        f"- Summary: {label}\n"
    )


class TestGate3SealAndAuth(TestCase):
    """Release Gate 3: Capability isolation, seal completeness, tampering rejection, and single-writer race safety."""

    def test_credentials_placeholder_and_canonical_manifest_hash(self) -> None:
        from smart_compact.package_seal import (
            CAPABILITY_PLACEHOLDER,
            compute_manifest_sha256,
            generate_handoff_credentials,
        )

        self.assertEqual(len(CAPABILITY_PLACEHOLDER), 43)
        handoff_id, capability, cap_sha256 = generate_handoff_credentials()
        self.assertTrue(handoff_id.startswith("hf_"))
        self.assertEqual(len(capability), 43)
        self.assertEqual(
            hashlib.sha256(capability.encode("utf-8")).hexdigest(),
            cap_sha256,
        )

        sample_manifest = {
            "handoff_id": handoff_id,
            "record_count": 2,
            "note": "中文规范化哈希测试",
            "manifest_sha256": "ignored_existing_value",
        }
        expected_canonical = json.dumps(
            {k: v for k, v in sample_manifest.items() if k != "manifest_sha256"},
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode("utf-8")
        self.assertEqual(
            compute_manifest_sha256(sample_manifest),
            hashlib.sha256(expected_canonical).hexdigest(),
        )

    def test_cross_package_auth_cold_and_cached_and_plaintext_absence(self) -> None:
        from smart_compact.models import AuthCapabilityMismatchError
        from smart_compact.package_seal import (
            CAPABILITY_PLACEHOLDER,
            export_ledger_with_capability,
            generate_handoff_credentials,
            seal_package,
            verify_and_open_package,
        )

        run_dir = make_test_run_dir("gate3_auth_isolation")
        store_dir = run_dir / "store"
        export_dir = run_dir / "exports"
        temp_dir = run_dir / "private_temp"
        store_dir.mkdir(parents=True, exist_ok=True)
        export_dir.mkdir(parents=True, exist_ok=True)
        temp_dir.mkdir(parents=True, exist_ok=True)

        id_a, cap_a, sha_a = generate_handoff_credentials()
        id_b, cap_b, sha_b = generate_handoff_credentials()

        recs_a = [
            _sample_record(id_a, 0, "User prompt for package Alpha"),
            _sample_record(id_a, 1, "EVIDENCE_ONLY_IN_PKG_ALPHA_7788 secret detail"),
        ]
        recs_b = [
            _sample_record(id_b, 0, "User prompt for package Bravo"),
            _sample_record(id_b, 1, "EVIDENCE_ONLY_IN_PKG_BRAVO_9900 confidential bravo"),
        ]

        seal_package(
            store_dir=store_dir,
            handoff_id=id_a,
            records=recs_a,
            ledger_template_md=_ledger_template(id_a, CAPABILITY_PLACEHOLDER, "Alpha"),
            capability_sha256=sha_a,
            source_metadata={"session": "alpha"},
        )
        seal_package(
            store_dir=store_dir,
            handoff_id=id_b,
            records=recs_b,
            ledger_template_md=_ledger_template(id_b, CAPABILITY_PLACEHOLDER, "Bravo"),
            capability_sha256=sha_b,
            source_metadata={"session": "bravo"},
        )

        exp_a = export_ledger_with_capability(
            store_dir, id_a, cap_a, export_dir / f"STATE_LEDGER_{id_a}.md"
        )
        exp_b = export_ledger_with_capability(
            store_dir, id_b, cap_b, export_dir / f"STATE_LEDGER_{id_b}.md"
        )
        self.assertIn(cap_a, exp_a.read_text(encoding="utf-8"))
        self.assertIn(cap_b, exp_b.read_text(encoding="utf-8"))

        # Assert ZERO plaintext capability tokens anywhere inside store_dir!
        for sub_root, _, files in __import__("os").walk(store_dir):
            for fn in files:
                fp = Path(sub_root) / fn
                raw = fp.read_bytes()
                self.assertNotIn(
                    cap_a.encode("utf-8"),
                    raw,
                    f"Plaintext cap_a leaked into store file {fp}",
                )
                self.assertNotIn(
                    cap_b.encode("utf-8"),
                    raw,
                    f"Plaintext cap_b leaked into store file {fp}",
                )

        self.assertIn(
            CAPABILITY_PLACEHOLDER,
            (store_dir / id_a / "STATE_LEDGER.template.md").read_text(encoding="utf-8"),
        )

        # Direct storage-layer verification
        manifest_a, opened_a = verify_and_open_package(store_dir, id_a, cap_a)
        self.assertEqual(manifest_a["record_count"], 2)
        self.assertEqual(len(opened_a), 2)

        with self.assertRaises(AuthCapabilityMismatchError) as ctx_ab:
            verify_and_open_package(store_dir, id_b, cap_a)
        self.assertEqual(getattr(ctx_ab.exception, "code", "AUTH_CAPABILITY_MISMATCH"), "AUTH_CAPABILITY_MISMATCH")

        # MCP Server Unified Authorization Gate: test BOTH cold and warm-cached states!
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
            init_resp = client.request(
                "initialize",
                {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "gate3-verifier", "version": "1.0"},
                },
            )
            self.assertIn("result", init_resp)
            client.notify("notifications/initialized")

            # 1. Holder of A reads A -> OK
            res_a = client.call_tool(
                "episodic_search",
                {"handoff_id": id_a, "capability": cap_a, "query": "ALPHA_7788"},
            )
            self.assertFalse(res_a.get("isError", False), f"Unexpected error: {res_a}")
            self.assertIn("EVIDENCE_ONLY_IN_PKG_ALPHA_7788", json.dumps(res_a, ensure_ascii=False))

            # 2. Holder of A attempts to read B while B is COLD (not in memory cache) -> AUTH_CAPABILITY_MISMATCH
            cold_search_b = client.call_tool(
                "episodic_search",
                {"handoff_id": id_b, "capability": cap_a, "query": "BRAVO"},
            )
            self.assertTrue(cold_search_b.get("isError", False))
            cold_text_b = json.dumps(cold_search_b, ensure_ascii=False)
            self.assertIn("AUTH_CAPABILITY_MISMATCH", cold_text_b)
            self.assertNotIn("EVIDENCE_ONLY_IN_PKG_BRAVO_9900", cold_text_b)

            cold_step_b = client.call_tool(
                "episodic_get_step",
                {
                    "handoff_id": id_b,
                    "capability": cap_a,
                    "record_id": recs_b[1].record_id,
                },
            )
            self.assertTrue(cold_step_b.get("isError", False))
            self.assertIn("AUTH_CAPABILITY_MISMATCH", json.dumps(cold_step_b, ensure_ascii=False))

            # 3. Legitimate holder of B loads B into MCP server's in-memory SQLite cache!
            warm_load_b = client.call_tool(
                "episodic_search",
                {"handoff_id": id_b, "capability": cap_b, "query": "BRAVO_9900"},
            )
            self.assertFalse(warm_load_b.get("isError", False))
            self.assertIn("EVIDENCE_ONLY_IN_PKG_BRAVO_9900", json.dumps(warm_load_b, ensure_ascii=False))

            # 4. CRITICAL: B is now WARM in memory! Holder of A retries search & paginated get_step on B!
            warm_hijack_search = client.call_tool(
                "episodic_search",
                {"handoff_id": id_b, "capability": cap_a, "query": "BRAVO_9900", "offset": 0},
            )
            self.assertTrue(warm_hijack_search.get("isError", False))
            hijack_s_txt = json.dumps(warm_hijack_search, ensure_ascii=False)
            self.assertIn("AUTH_CAPABILITY_MISMATCH", hijack_s_txt)
            self.assertNotIn("EVIDENCE_ONLY_IN_PKG_BRAVO_9900", hijack_s_txt)

            warm_hijack_step = client.call_tool(
                "episodic_get_step",
                {
                    "handoff_id": id_b,
                    "capability": cap_a,
                    "record_id": recs_b[1].record_id,
                    "offset": 4,
                    "max_chars": 20,
                },
            )
            self.assertTrue(warm_hijack_step.get("isError", False))
            hijack_g_txt = json.dumps(warm_hijack_step, ensure_ascii=False)
            self.assertIn("AUTH_CAPABILITY_MISMATCH", hijack_g_txt)
            self.assertNotIn("BRAVO_9900", hijack_g_txt)

    def test_unsealed_tampered_record_count_and_corrupt_manifest_packages(self) -> None:
        from smart_compact.models import PackageUnsealedError
        from smart_compact.package_seal import (
            CAPABILITY_PLACEHOLDER,
            compute_manifest_sha256,
            generate_handoff_credentials,
            seal_package,
            verify_and_open_package,
        )

        run_dir = make_test_run_dir("gate3_corrupt_c")
        store_dir = run_dir / "store"
        temp_dir = run_dir / "private_temp"
        store_dir.mkdir(parents=True, exist_ok=True)
        temp_dir.mkdir(parents=True, exist_ok=True)

        # Reference valid package template so we mirror exact manifest schema keys
        ref_id, ref_cap, ref_sha = generate_handoff_credentials()
        ref_recs = [_sample_record(ref_id, 0, "ref0"), _sample_record(ref_id, 1, "ref1")]
        seal_package(
            store_dir=store_dir,
            handoff_id=ref_id,
            records=ref_recs,
            ledger_template_md=_ledger_template(ref_id, CAPABILITY_PLACEHOLDER, "Ref"),
            capability_sha256=ref_sha,
            source_metadata={},
        )
        ref_manifest = json.loads(
            (store_dir / ref_id / "manifest.sealed.json").read_text(encoding="utf-8")
        )

        def _build_custom_pkg(
            new_id: str,
            new_sha: str,
            *,
            seal: bool,
            manifest_overrides: dict | None = None,
            recompute_manifest_hash: bool = True,
            extra_record_line: bool = False,
        ) -> Path:
            pkg_dir = store_dir / new_id
            pkg_dir.mkdir(parents=True, exist_ok=False)
            (pkg_dir / ".build.lock").mkdir()
            recs = [_sample_record(new_id, 0, "c0"), _sample_record(new_id, 1, "c1")]
            valid_rec_bytes = "".join(
                json.dumps(r.to_dict(), ensure_ascii=False) + "\n" for r in recs
            ).encode("utf-8")
            disk_rec_bytes = valid_rec_bytes + (
                (json.dumps(_sample_record(new_id, 2, "injected").to_dict()) + "\n").encode("utf-8")
                if extra_record_line
                else b""
            )
            tpl_bytes = _ledger_template(new_id, CAPABILITY_PLACEHOLDER, "C").encode("utf-8")
            (pkg_dir / "records.jsonl").write_bytes(disk_rec_bytes)
            (pkg_dir / "STATE_LEDGER.template.md").write_bytes(tpl_bytes)

            m = dict(ref_manifest)
            m["handoff_id"] = new_id
            m["capability_sha256"] = new_sha
            m["record_count"] = 2
            m["records_byte_len"] = len(valid_rec_bytes)
            m["records_sha256"] = hashlib.sha256(valid_rec_bytes).hexdigest()
            m["ledger_template_byte_len"] = len(tpl_bytes)
            m["ledger_template_sha256"] = hashlib.sha256(tpl_bytes).hexdigest()
            if manifest_overrides:
                m.update(manifest_overrides)
            if recompute_manifest_hash:
                m["manifest_sha256"] = compute_manifest_sha256(m)
            (pkg_dir / "manifest.sealed.json").write_bytes(
                json.dumps(m, indent=2, ensure_ascii=False).encode("utf-8")
            )
            if seal:
                (pkg_dir / "PUBLISHED.seal").mkdir()
            return pkg_dir

        # C1: Interrupted writer BEFORE PUBLISHED.seal directory creation
        id_c1, cap_c1, sha_c1 = generate_handoff_credentials()
        _build_custom_pkg(id_c1, sha_c1, seal=False)

        # C2: PUBLISHED.seal exists + manifest self-hash valid, BUT record_count tampered (3 != 2)!
        id_c2, cap_c2, sha_c2 = generate_handoff_credentials()
        _build_custom_pkg(id_c2, sha_c2, seal=True, manifest_overrides={"record_count": 3})

        # C3: Corrupt manifest self-hash
        id_c3, cap_c3, sha_c3 = generate_handoff_credentials()
        _build_custom_pkg(
            id_c3,
            sha_c3,
            seal=True,
            manifest_overrides={"manifest_sha256": "0" * 64},
            recompute_manifest_hash=False,
        )

        # C4: records.jsonl contains an extra record beyond manifest's records_sha256/records_byte_len
        id_c4, cap_c4, sha_c4 = generate_handoff_credentials()
        _build_custom_pkg(id_c4, sha_c4, seal=True, extra_record_line=True)

        # C5: Directory handoff_id mismatch against manifest["handoff_id"]
        id_c5, cap_c5, sha_c5 = generate_handoff_credentials()
        _build_custom_pkg(
            id_c5,
            sha_c5,
            seal=True,
            manifest_overrides={"handoff_id": "hf_different_internal_id"},
        )

        defective_cases = [
            ("C1_missing_seal", id_c1, cap_c1),
            ("C2_tampered_record_count", id_c2, cap_c2),
            ("C3_bad_manifest_hash", id_c3, cap_c3),
            ("C4_tampered_records_jsonl", id_c4, cap_c4),
            ("C5_mismatched_handoff_id", id_c5, cap_c5),
        ]

        for label, cid, ccap in defective_cases:
            with self.subTest(case=label):
                with self.assertRaises(PackageUnsealedError) as ctx:
                    verify_and_open_package(store_dir, cid, ccap)
                self.assertEqual(
                    getattr(ctx.exception, "code", "PACKAGE_UNSEALED"),
                    "PACKAGE_UNSEALED",
                )
                # Even with a WRONG capability token, seal failure MUST take precedence!
                with self.assertRaises(PackageUnsealedError):
                    verify_and_open_package(store_dir, cid, ref_cap)

        # Verify via live MCP server subprocess as well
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
                    "clientInfo": {"name": "gate3-c-verifier", "version": "1.0"},
                },
            )
            client.notify("notifications/initialized")
            for label, cid, ccap in defective_cases:
                with self.subTest(mcp_case=label):
                    res = client.call_tool(
                        "episodic_search",
                        {"handoff_id": cid, "capability": ccap, "query": "c0"},
                    )
                    self.assertTrue(res.get("isError", False), f"{label} should error: {res}")
                    self.assertIn("PACKAGE_UNSEALED", json.dumps(res, ensure_ascii=False))

    def test_repeat_and_concurrent_seal_immutability(self) -> None:
        from smart_compact.models import PackageAlreadySealedError, SmartCompactError
        from smart_compact.package_seal import (
            CAPABILITY_PLACEHOLDER,
            generate_handoff_credentials,
            seal_package,
            verify_and_open_package,
        )

        run_dir = make_test_run_dir("gate3_concurrency")
        store_dir = run_dir / "store"
        store_dir.mkdir(parents=True, exist_ok=True)

        # 1. Repeat seal_package must refuse overwrite and leave bytes untouched
        hid, cap, sha = generate_handoff_credentials()
        seal_package(
            store_dir=store_dir,
            handoff_id=hid,
            records=[_sample_record(hid, 0, "immutable original")],
            ledger_template_md=_ledger_template(hid, CAPABILITY_PLACEHOLDER, "Immutable"),
            capability_sha256=sha,
            source_metadata={"attempt": 1},
        )
        snap_before = snapshot_tree(store_dir / hid)

        _, _, other_sha = generate_handoff_credentials()
        with self.assertRaises((PackageAlreadySealedError, SmartCompactError)):
            seal_package(
                store_dir=store_dir,
                handoff_id=hid,
                records=[_sample_record(hid, 0, "OVERWRITE ATTEMPT")],
                ledger_template_md=_ledger_template(hid, CAPABILITY_PLACEHOLDER, "Overwrite"),
                capability_sha256=other_sha,
                source_metadata={"attempt": 2},
            )

        snap_after = snapshot_tree(store_dir / hid)
        self.assertEqual(snap_after, snap_before)

        # 2. 8-way concurrent seal_package race on the same handoff_id
        race_id, _, _ = generate_handoff_credentials()
        barrier = threading.Barrier(8)
        winners: list[tuple[int, str]] = []
        errors: list[BaseException] = []
        lock = threading.Lock()

        def _contender(worker_idx: int) -> None:
            _, w_cap, w_sha = generate_handoff_credentials()
            recs = [_sample_record(race_id, 0, f"winner={worker_idx}")]
            tpl = _ledger_template(race_id, CAPABILITY_PLACEHOLDER, f"Worker {worker_idx}")
            barrier.wait(timeout=5.0)
            try:
                seal_package(
                    store_dir=store_dir,
                    handoff_id=race_id,
                    records=recs,
                    ledger_template_md=tpl,
                    capability_sha256=w_sha,
                    source_metadata={"worker": worker_idx},
                )
                with lock:
                    winners.append((worker_idx, w_cap))
            except BaseException as exc:
                with lock:
                    errors.append(exc)

        threads = [threading.Thread(target=_contender, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10.0)

        self.assertEqual(len(winners), 1, f"Expected exactly 1 winner, got {winners}; errors={errors}")
        self.assertEqual(len(errors), 7)

        win_idx, win_cap = winners[0]
        manifest, opened = verify_and_open_package(store_dir, race_id, win_cap)
        self.assertEqual(manifest["record_count"], 1)
        self.assertEqual(opened[0].content, f"winner={win_idx}")

    def test_audit_h1_h7_warm_cache_payload_tamper_and_export_confinement(self) -> None:
        """Regression for H1 & H7: warm-cached payload tamper detected, file PUBLISHED.seal rejected, and store_dir/existing export blocked."""
        from smart_compact.models import PackageUnsealedError, SmartCompactError
        from smart_compact.package_seal import (
            CAPABILITY_PLACEHOLDER,
            export_ledger_with_capability,
            generate_handoff_credentials,
            seal_package,
            verify_and_open_package,
        )

        run_dir = make_test_run_dir("gate3_audit_h1_h7")
        store_dir = run_dir / "store"
        export_dir = run_dir / "exports"
        temp_dir = run_dir / "private_temp"
        for d in (store_dir, export_dir, temp_dir):
            d.mkdir(parents=True, exist_ok=True)

        id_w, cap_w, sha_w = generate_handoff_credentials()
        recs_w = [_sample_record(id_w, 0, "warm cache integrity payload")]
        seal_package(
            store_dir=store_dir,
            handoff_id=id_w,
            records=recs_w,
            ledger_template_md=_ledger_template(id_w, CAPABILITY_PLACEHOLDER, "Warm"),
            capability_sha256=sha_w,
            source_metadata={},
        )

        # H7a: Exporting inside store_dir MUST be rejected!
        with self.assertRaises((SmartCompactError, ValueError, OSError)):
            export_ledger_with_capability(
                store_dir, id_w, cap_w, store_dir / f"STATE_LEDGER_{id_w}.md"
            )
        with self.assertRaises((SmartCompactError, ValueError, OSError)):
            export_ledger_with_capability(
                store_dir, id_w, cap_w, store_dir / id_w / "STATE_LEDGER.md"
            )

        # H7b: Exporting twice to the same existing file MUST NOT truncate/overwrite!
        valid_exp = export_dir / f"STATE_LEDGER_{id_w}.md"
        export_ledger_with_capability(store_dir, id_w, cap_w, valid_exp)
        with self.assertRaises((FileExistsError, SmartCompactError, OSError)):
            export_ledger_with_capability(store_dir, id_w, cap_w, valid_exp)

        # C6: Regular file named PUBLISHED.seal (instead of directory) MUST be rejected!
        id_fseal, cap_fseal, sha_fseal = generate_handoff_credentials()
        pkg_fseal = store_dir / id_fseal
        pkg_fseal.mkdir(parents=True, exist_ok=False)
        (pkg_fseal / "records.jsonl").write_bytes(
            (store_dir / id_w / "records.jsonl").read_bytes()
        )
        (pkg_fseal / "STATE_LEDGER.template.md").write_bytes(
            (store_dir / id_w / "STATE_LEDGER.template.md").read_bytes()
        )
        (pkg_fseal / "manifest.sealed.json").write_bytes(
            (store_dir / id_w / "manifest.sealed.json").read_bytes()
        )
        (pkg_fseal / "PUBLISHED.seal").write_bytes(b"not a directory")
        with self.assertRaises(PackageUnsealedError):
            verify_and_open_package(store_dir, id_fseal, cap_fseal)

        # H1: Load package W into warm MCP memory cache, THEN tamper records.jsonl on disk (leaving manifest untouched)!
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
                    "clientInfo": {"name": "gate3-h1", "version": "1.0"},
                },
            )
            client.notify("notifications/initialized")

            warm_ok = client.call_tool(
                "episodic_search",
                {"handoff_id": id_w, "capability": cap_w, "query": "integrity"},
            )
            self.assertFalse(warm_ok.get("isError", False))

            # Tamper records.jsonl on disk AFTER W is cached in memory (without changing manifest.sealed.json)!
            with (store_dir / id_w / "records.jsonl").open("ab") as fh:
                fh.write(b"\n")

            after_tamper_search = client.call_tool(
                "episodic_search",
                {"handoff_id": id_w, "capability": cap_w, "query": "integrity"},
            )
            self.assertTrue(
                after_tamper_search.get("isError", False),
                f"Warm cache hit failed to detect records.jsonl tamper: {after_tamper_search}",
            )
            self.assertIn(
                "PACKAGE_UNSEALED", json.dumps(after_tamper_search, ensure_ascii=False)
            )

            after_tamper_step = client.call_tool(
                "episodic_get_step",
                {
                    "handoff_id": id_w,
                    "capability": cap_w,
                    "record_id": recs_w[0].record_id,
                },
            )
            self.assertTrue(after_tamper_step.get("isError", False))
            self.assertIn(
                "PACKAGE_UNSEALED", json.dumps(after_tamper_step, ensure_ascii=False)
            )
