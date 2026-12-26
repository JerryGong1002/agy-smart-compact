"""Gate 5: Workspace plugin root manifests, non-plugin CWD execution with spaces & Chinese paths, full MCP JSON-RPC stdio handshake."""

from __future__ import annotations

import json
from pathlib import Path
import re
import subprocess
import sys
from typing import Any
from unittest import TestCase

import os
from tests.fixtures import paired_logs
from tests import (
    McpStdioClient,
    PLUGIN_ROOT,
    REPO_ROOT,
    make_test_run_dir,
    sha256_file,
)


def _extract_mcp_json(tool_result: dict[str, Any]) -> dict[str, Any]:
    if "structuredContent" in tool_result and isinstance(tool_result["structuredContent"], dict):
        return tool_result["structuredContent"]
    for block in tool_result.get("content", []):
        if isinstance(block, dict) and block.get("type") == "text":
            txt = block.get("text", "").strip()
            if txt.startswith("{"):
                return json.loads(txt)
    raise AssertionError(f"Expected JSON object in MCP tool result: {tool_result}")


class TestGate5McpE2EAndBenchmark(TestCase):
    """Release Gate 5: End-to-end plugin config, Skill CLI -> Sealed Ledger -> MCP Recall lifecycle."""

    def setUp(self):
        home = make_test_run_dir("mock_home")
        self.config = home / ".gemini" / "config"
        self.env = dict(os.environ, HOME=str(home), USERPROFILE=str(home))

    def test_plugin_manifests_and_global_config_isolation(self) -> None:
        plugin_json_path = PLUGIN_ROOT / "plugin.json"
        mcp_config_path = PLUGIN_ROOT / "mcp_config.json"
        skill_md_path = PLUGIN_ROOT / "skills" / "smart-compact" / "SKILL.md"
        skill_cli_path = (
            PLUGIN_ROOT / "skills" / "smart-compact" / "scripts" / "compact_cli.py"
        )
        mcp_entry_path = PLUGIN_ROOT / "mcp" / "recall_mcp_server.py"
        stage_script_path = REPO_ROOT / "scripts" / "stage_plugin.py"

        for required in (
            plugin_json_path,
            mcp_config_path,
            skill_md_path,
            skill_cli_path,
            mcp_entry_path,
            stage_script_path,
        ):
            self.assertTrue(required.exists(), f"Missing required artifact: {required}")

        # 1. Verify plugin.json contract
        plugin_meta = json.loads(plugin_json_path.read_text(encoding="utf-8"))
        self.assertEqual(plugin_meta.get("name"), "agy-smart-compact")
        self.assertTrue(plugin_meta.get("displayName"))
        self.assertTrue(plugin_meta.get("description"))
        prompts = plugin_meta.get("suggestedPrompts", [])
        self.assertIsInstance(prompts, list)
        self.assertGreaterEqual(len(prompts), 3)

        # 2. Verify root hooks.json contract (and absence of nested hooks/hooks.json)
        self.assertTrue((PLUGIN_ROOT / "hooks.json").is_file())
        self.assertTrue((PLUGIN_ROOT / "hooks" / "auto_compact_hook.py").is_file())
        self.assertFalse((PLUGIN_ROOT / "hooks" / "hooks.json").exists())
        hooks_cfg = json.loads((PLUGIN_ROOT / "hooks.json").read_text(encoding="utf-8"))
        self.assertIn("agy-smart-compact-auto", hooks_cfg)
        hook_grp = hooks_cfg["agy-smart-compact-auto"]
        self.assertTrue(hook_grp.get("enabled", True))
        self.assertIn("PreInvocation", hook_grp)
        self.assertIn("SessionStart", hook_grp)
        self.assertIn("Stop", hook_grp)

        # 3. Verify mcp_config.json direct args array (no cmd.exe /c quoting hazard!)
        mcp_cfg = json.loads(mcp_config_path.read_text(encoding="utf-8"))
        servers = mcp_cfg.get("mcpServers", {})
        self.assertIn("agy-smart-compact-recall", servers)
        srv = servers["agy-smart-compact-recall"]
        self.assertEqual(srv.get("command"), "python")
        args = srv.get("args", [])
        self.assertIsInstance(args, list)
        self.assertGreaterEqual(len(args), 5)
        self.assertEqual(args[0], "-X")
        self.assertEqual(args[1], "utf8")
        self.assertEqual(args[2], "${PLUGIN_ROOT}/mcp/recall_mcp_server.py")
        self.assertIn("--store-dir", args)
        for arg in args:
            self.assertNotIn("cmd.exe", arg.lower())

        env = srv.get("env", {})
        self.assertEqual(env.get("PYTHONUTF8"), "1")
        self.assertEqual(env.get("PYTHONIOENCODING"), "utf-8")

        # 4. Verify SKILL.md references ./scripts/compact_cli.py within skill boundary
        skill_md = skill_md_path.read_text(encoding="utf-8")
        self.assertIn("compact_cli.py", skill_md)

        # 5. Verify stage_plugin.py default workspace run does not touch global ~/.gemini/config
        global_plugin_path = self.config / "plugins" / "agy-smart-compact"
        pre_global_exists = global_plugin_path.exists()
        stage_ws = subprocess.run(
            ["python", "-X", "utf8", str(stage_script_path)],
            cwd=str(REPO_ROOT),
            env=self.env,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertEqual(stage_ws.returncode, 0, stage_ws.stderr)
        self.assertEqual(
            global_plugin_path.exists(),
            pre_global_exists,
            "Workspace stage_plugin MUST NOT mutate ~/.gemini/config!",
        )

    def test_e2e_non_plugin_cwd_with_spaces_and_chinese_paths(self) -> None:
        run_dir = make_test_run_dir("gate5_e2e_unicode_paths")
        non_plugin_cwd = run_dir / "非插件 工作目录 External CWD"
        store_dir = run_dir / "测试 封存库 Store Dir"
        export_dir = run_dir / "导出 交接账本 Export Dir"
        temp_dir = run_dir / "私有 临时目录 Private Temp"
        for d in (non_plugin_cwd, store_dir, export_dir, temp_dir):
            d.mkdir(parents=True, exist_ok=True)

        skill_cli = PLUGIN_ROOT / "skills" / "smart-compact" / "scripts" / "compact_cli.py"
        logs = paired_logs()
        compact_log = logs / "transcript.jsonl"
        full_log = logs / "transcript_full.jsonl"
        pre_c = sha256_file(compact_log)
        pre_f = sha256_file(full_log)

        # Clean env WITHOUT PYTHONPATH to prove Skill script & MCP wrapper self-locate REPO_ROOT!
        clean_host_env = {
            k: v for k, v in self.env.items() if k.upper() != "PYTHONPATH"
        }
        clean_host_env["PYTHONUTF8"] = "1"
        clean_host_env["PYTHONIOENCODING"] = "utf-8"

        # Step 1: Run Skill CLI from non-plugin CWD with spaces & Chinese chars in store/export paths
        cli_proc = subprocess.run(
            [
                sys.executable,
                "-X",
                "utf8",
                str(skill_cli),
                "package",
                "--compact-path",
                str(compact_log),
                "--full-path",
                str(full_log),
                "--store-dir",
                str(store_dir),
                "--export-dir",
                str(export_dir),
                "--summary-text",
                "模拟站点 跨会话接力端到端验证",
            ],
            cwd=str(non_plugin_cwd),
            env=clean_host_env,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertEqual(
            cli_proc.returncode,
            0,
            f"Skill compact_cli.py failed from external CWD:\nstdout={cli_proc.stdout}\nstderr={cli_proc.stderr}",
        )
        self.assertEqual(sha256_file(compact_log), pre_c)
        self.assertEqual(sha256_file(full_log), pre_f)

        cli_summary = json.loads(cli_proc.stdout.strip().splitlines()[-1])
        handoff_id = cli_summary["handoff_id"]
        export_path = Path(cli_summary["export_path"])
        self.assertTrue(export_path.exists())
        self.assertEqual(export_path.parent.resolve(), export_dir.resolve())
        self.assertLessEqual(cli_summary["estimated_tokens"], 3500)
        self.assertEqual(cli_summary["record_count"], 21)

        # Extract agy-handoff://<handoff_id>#<capability> from exported STATE_LEDGER
        ledger_md = export_path.read_text(encoding="utf-8")
        m_uri = re.search(r"agy-handoff://([^#\s`\"')>]+)#([^\s`\"')>]+)", ledger_md)
        self.assertIsNotNone(m_uri, f"Missing agy-handoff URI in exported ledger:\n{ledger_md[:600]}")
        assert m_uri is not None
        parsed_id, capability = m_uri.group(1), m_uri.group(2)
        self.assertEqual(parsed_id, handoff_id)
        self.assertEqual(len(capability), 43)

        # Step 2: Parse mcp_config.json, resolve ${PLUGIN_ROOT}, point --store-dir to unicode/spaced store_dir, spawn from non-plugin CWD!
        mcp_cfg = json.loads((PLUGIN_ROOT / "mcp_config.json").read_text(encoding="utf-8"))
        srv = mcp_cfg["mcpServers"]["agy-smart-compact-recall"]
        resolved_args: list[str] = []
        idx = 0
        raw_args = list(srv["args"])
        while idx < len(raw_args):
            arg = raw_args[idx].replace("${PLUGIN_ROOT}", str(PLUGIN_ROOT))
            if arg == "--store-dir" and idx + 1 < len(raw_args):
                resolved_args.extend(["--store-dir", str(store_dir)])
                idx += 2
                continue
            resolved_args.append(arg)
            idx += 1

        spawn_cmd = [srv["command"], *resolved_args]
        spawn_env = dict(srv.get("env", {}))
        spawn_env.update(
            {
                "TEMP": str(temp_dir),
                "TMP": str(temp_dir),
                "TMPDIR": str(temp_dir),
                "SQLITE_TMPDIR": str(temp_dir),
            }
        )

        with McpStdioClient(
            spawn_cmd,
            cwd=non_plugin_cwd,
            env=spawn_env,
            include_repo_pythonpath=False,
        ) as client:
            # 1) initialize
            init_resp = client.request(
                "initialize",
                {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "antigravity-host-e2e", "version": "2.0"},
                },
            )
            self.assertIn("result", init_resp)
            init_res = init_resp["result"]
            self.assertEqual(init_res.get("protocolVersion"), "2024-11-05")
            self.assertIn("tools", init_res.get("capabilities", {}))
            self.assertIn("serverInfo", init_res)

            # 2) notifications/initialized
            client.notify("notifications/initialized")

            # 3) ping
            ping_resp = client.request("ping")
            self.assertIn("result", ping_resp)

            # 4) tools/list -> strictly ONLY episodic_search and episodic_get_step
            list_resp = client.request("tools/list")
            tools = list_resp["result"]["tools"]
            tool_names = {t["name"] for t in tools}
            self.assertEqual(
                tool_names,
                {"episodic_search", "episodic_get_step"},
                f"Must expose ONLY 2 capability-bound tools, got: {tool_names}",
            )

            # 5) tools/call episodic_search for content that was OMITTED in transcript.jsonl's 10,043-byte gap!
            search_res = client.call_tool(
                "episodic_search",
                {
                    "handoff_id": handoff_id,
                    "capability": capability,
                    "query": "校验编号",
                    "limit": 5,
                },
            )
            self.assertFalse(search_res.get("isError", False), f"E2E search failed: {search_res}")
            s_payload = _extract_mcp_json(search_res)
            hits = (
                s_payload.get("matches")
                or s_payload.get("results")
                or s_payload.get("items")
                or []
            )
            self.assertGreaterEqual(len(hits), 1)
            hit_rec_id = hits[0]["record_id"]

            # 6) tools/call episodic_get_step to recover the full untruncated evidence from step 7
            step_res = client.call_tool(
                "episodic_get_step",
                {
                    "handoff_id": handoff_id,
                    "capability": capability,
                    "record_id": hit_rec_id,
                    "offset": 0,
                    "max_chars": 15000,
                },
            )
            self.assertFalse(step_res.get("isError", False))
            step_json_str = json.dumps(step_res, ensure_ascii=False)
            self.assertIn("模拟站点匹配成功", step_json_str)
            self.assertIn("IRIS-420", step_json_str)

        rc = client.close()
        self.assertEqual(rc, 0)

        # Step 3: Stage standalone plugin into test dir, verify global-config refusal, and verify
        # Skill compact_cli.py WITHOUT --store-dir resolves the EXACT SAME store as mcp_config.json!
        stage_script = REPO_ROOT / "scripts" / "stage_plugin.py"
        global_plugin_path = self.config / "plugins" / "agy-smart-compact"
        pre_blocked_exists = global_plugin_path.exists()
        blocked_proc = subprocess.run(
            [
                sys.executable,
                "-X",
                "utf8",
                str(stage_script),
                "--target-plugin-dir",
                str(global_plugin_path),
            ],
            cwd=str(non_plugin_cwd),
            env=clean_host_env,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertNotEqual(blocked_proc.returncode, 0)
        self.assertEqual(global_plugin_path.exists(), pre_blocked_exists)

        staged_plugin_dir = run_dir / "独立部署插件 Staged Plugin"
        shared_auto_store = run_dir / "自动解析存储 Auto Store"
        auto_export_dir = run_dir / "自动导出目录 Auto Export"
        auto_export_dir.mkdir(parents=True, exist_ok=True)

        stage_ok = subprocess.run(
            [
                sys.executable,
                "-X",
                "utf8",
                str(stage_script),
                "--target-plugin-dir",
                str(staged_plugin_dir),
                "--store-dir",
                str(shared_auto_store),
            ],
            cwd=str(non_plugin_cwd),
            env=clean_host_env,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertEqual(stage_ok.returncode, 0, f"stage_plugin failed: {stage_ok.stderr}")

        # Run staged Skill compact_cli.py WITHOUT --store-dir from external CWD!
        staged_skill_cli = (
            staged_plugin_dir / "skills" / "smart-compact" / "scripts" / "compact_cli.py"
        )
        auto_cli_proc = subprocess.run(
            [
                sys.executable,
                "-X",
                "utf8",
                str(staged_skill_cli),
                "package",
                "--compact-path",
                str(compact_log),
                "--full-path",
                str(full_log),
                "--export-dir",
                str(auto_export_dir),
            ],
            cwd=str(non_plugin_cwd),
            env=clean_host_env,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertEqual(
            auto_cli_proc.returncode,
            0,
            f"Staged compact_cli without --store-dir failed: {auto_cli_proc.stderr}",
        )
        auto_info = json.loads(auto_cli_proc.stdout.strip().splitlines()[-1])
        self.assertEqual(Path(auto_info["store_dir"]).resolve(), shared_auto_store.resolve())
        auto_ledger = Path(auto_info["export_path"]).read_text(encoding="utf-8")
        m_auto = re.search(r"agy-handoff://([^#\s`\"')>]+)#([^\s`\"')>]+)", auto_ledger)
        assert m_auto is not None

        # Spawn staged MCP server using exact unmodified args from staged mcp_config.json!
        staged_mcp_cfg = json.loads(
            (staged_plugin_dir / "mcp_config.json").read_text(encoding="utf-8")
        )
        staged_srv = staged_mcp_cfg["mcpServers"]["agy-smart-compact-recall"]
        exact_args = [
            a.replace("${PLUGIN_ROOT}", str(staged_plugin_dir)) for a in staged_srv["args"]
        ]
        staged_cmd = [staged_srv["command"], *exact_args]
        with McpStdioClient(
            staged_cmd,
            cwd=non_plugin_cwd,
            env=spawn_env,
            include_repo_pythonpath=False,
        ) as staged_client:
            staged_init = staged_client.request(
                "initialize",
                {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {},
                    "clientInfo": {"name": "staged-host", "version": "1.0"},
                },
            )
            self.assertEqual(staged_init["result"].get("protocolVersion"), "2025-03-26")
            staged_client.notify("notifications/initialized")
            auto_recall = staged_client.call_tool(
                "episodic_search",
                {
                    "handoff_id": m_auto.group(1),
                    "capability": m_auto.group(2),
                    "query": "风速表",
                },
            )
            self.assertFalse(auto_recall.get("isError", False), f"Auto-store recall failed: {auto_recall}")
            self.assertIn("风速表", json.dumps(auto_recall, ensure_ascii=False))

        # Step 4 (H6): Verify CLI & stage_plugin also reject --store-dir / --export-dir under self.config!
        for bad_flag in ("--store-dir", "--export-dir"):
            bad_cli = subprocess.run(
                [
                    "python",
                    "-X",
                    "utf8",
                    str(skill_cli),
                    "package",
                    "--compact-path",
                    str(compact_log),
                    bad_flag,
                    str(self.config / "forbidden_subpath"),
                ],
                cwd=str(non_plugin_cwd),
                env=clean_host_env,
                capture_output=True,
                text=True,
                encoding="utf-8",
            )
            self.assertNotEqual(bad_cli.returncode, 0, f"CLI must block {bad_flag} inside ~/.gemini/config!")
            self.assertFalse((self.config / "forbidden_subpath").exists())

    def test_automatic_hooks_in_session_checkpoint_threshold_and_session_start(self) -> None:
        """Verify automatic PreInvocation CHECKPOINT in-session injection, quiet sub-256k operation, and SessionStart handoff."""
        run_dir = make_test_run_dir("gate5_auto_hooks")
        store_dir = run_dir / "store"
        export_dir = run_dir / "exports"
        ws_dir = run_dir / "workspace_project"
        for d in (store_dir, export_dir, ws_dir):
            d.mkdir(parents=True, exist_ok=True)

        hook_script = PLUGIN_ROOT / "hooks" / "auto_compact_hook.py"

        def _invoke_hook(event: str, payload: dict[str, Any]) -> dict[str, Any]:
            proc = subprocess.run(
                [
                    "python",
                    "-X",
                    "utf8",
                    str(hook_script),
                    "--event",
                    event,
                    "--store-dir",
                    str(store_dir),
                    "--export-dir",
                    str(export_dir),
                ],
                cwd=str(PLUGIN_ROOT),
                env=self.env,
                input=json.dumps(payload, ensure_ascii=False),
                capture_output=True,
                text=True,
                encoding="utf-8",
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            return json.loads(proc.stdout.strip())

        # 1. Same-Conversation In-Place CHECKPOINT Upgrade (synthetic transcript with CHECKPOINT at L14)
        logs = paired_logs()
        compact_log = logs / "transcript.jsonl"
        source_id = logs.parents[1].name
        request = f"[SC:resume {source_id}] continue"
        payload_ckpt = {
            "conversationId": source_id,
            "workspacePaths": [str(ws_dir)],
            "transcriptPath": str(compact_log),
            "hookEventName": "PreInvocation",
        }
        res_ckpt_1 = _invoke_hook("PreInvocation", payload_ckpt)
        self.assertIn("injectSteps", res_ckpt_1)
        steps_1 = res_ckpt_1["injectSteps"]
        self.assertEqual(len(steps_1), 1)
        sys_obj_1 = steps_1[0]["systemMessage"]
        self.assertIn("[AGY_SMART_COMPACT_IN_SESSION_RECOVERY]", sys_obj_1["systemMessage"])
        self.assertIn("agy-handoff://", sys_obj_1["systemMessage"])
        self.assertEqual(set(sys_obj_1), {"systemMessage"})

        # Second turn on the same CHECKPOINT must return {} (idempotent, 100% KV cache preserved)
        res_ckpt_2 = _invoke_hook("PreInvocation", payload_ckpt)
        self.assertEqual(res_ckpt_2, {})

        # 2. Explicit handoff. Neither a blank workspace nor a bystander
        # window in the right workspace can claim it.
        res_empty_ws = _invoke_hook(
            "SessionStart",
            {
                "conversationId": "conv-new-unscoped",
                "lastUserInput": request,
                "workspacePaths": [],
                "hookEventName": "SessionStart",
            },
        )
        self.assertEqual(res_empty_ws, {})
        self.assertEqual(_invoke_hook("SessionStart", {
            "conversationId": "conv-bystander", "workspacePaths": [str(ws_dir)],
            "lastUserInput": "Start a separate review",
        }), {})

        # Matching workspace claims the handoff once
        res_start_1 = _invoke_hook(
            "SessionStart",
            {
                "conversationId": "conv-new-target-1",
                "lastUserInput": request,
                "workspacePaths": [str(ws_dir)],
                "hookEventName": "SessionStart",
            },
        )
        self.assertIn("injectSteps", res_start_1)
        start_sys = res_start_1["injectSteps"][0]["systemMessage"]
        self.assertIn("[AGY_SMART_COMPACT_SESSION_HANDOFF]", start_sys["systemMessage"])
        self.assertIn("agy-handoff://", start_sys["systemMessage"])
        self.assertEqual(set(start_sys), {"systemMessage"})

        # Competing second new window in same workspace gets {} (already claimed by target-1)
        res_start_2 = _invoke_hook(
            "SessionStart",
            {
                "conversationId": "conv-new-target-2",
                "lastUserInput": request,
                "workspacePaths": [str(ws_dir)],
                "hookEventName": "SessionStart",
            },
        )
        self.assertEqual(res_start_2, {})

        # v4: a steady sub-256K trajectory does not issue a banner or an archive.
        sample = run_dir / "short.jsonl"
        sample.write_text(json.dumps(dict(type="PLANNER_RESPONSE",step_index=1,input_tokens=176000)) + "\n",encoding="utf-8")
        payload_tier = dict(payload_ckpt, conversationId="low",transcriptPath=str(sample))
        self.assertEqual(_invoke_hook("PreInvocation", payload_tier), {})
        self.assertEqual(_invoke_hook("PreInvocation", payload_tier), {})
        self.assertEqual(len(list(store_dir.glob("hf_*"))), 1)
