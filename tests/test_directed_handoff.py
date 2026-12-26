"""Instrumented desktop/CLI hook shapes, with fake workspaces and transcripts."""
import json
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from smart_compact.auto_hook import (
    _normalize_workspace_key, _resolve_transcript_paths, dispatch_hook_event,
)
from smart_compact.transcript_parser import parse_session_logs
from smart_compact.session_cursor import journal, migrate_full_cursor, scan
from tests import make_test_run_dir


class DirectedHandoff(TestCase):
    def setUp(self):
        self.home = make_test_run_dir("directed") / "user"
        self.project = self.home / "two words 汉字"
        self.project.mkdir(parents=True)
        self.store, self.export = self.home / "store", self.home / "exports"
        patcher = patch.object(Path, "home", return_value=self.home)
        patcher.start()
        self.addCleanup(patcher.stop)

    def send(self, event, cid, text, **opts):
        payload = dict(hookEventName=event, conversationId=cid, rootConversationId=cid,
                       lastUserInput=text, workspacePaths=[self.project.as_uri()])
        payload.update(opts)
        return dispatch_hook_event(payload, store_dir=self.store, export_dir=self.export)

    def stop(self, cid="primary", route="alpha/control", tag="ICE48", **opts):
        logs = self.home/".gemini/antigravity-cli/brain"/cid/".system_generated/logs"
        logs.mkdir(parents=True, exist_ok=True)
        prompt = f"[SC:handoff {route}] 请交接。"
        user = dict(type="USER_INPUT", source="USER_EXPLICIT", step_index=0, status="DONE",
                    content=f"目标：检查 {tag}。")
        reply = dict(type="PLANNER_RESPONSE", source="MODEL", step_index=1, status="DONE",
                     content="Acknowledged", input_tokens=22000)
        full = logs / "transcript_full.jsonl"
        for name in ("transcript.jsonl", "transcript_full.jsonl"):
            row = reply if name == "transcript.jsonl" else dict(reply, response_id="only-in-full")
            (logs/name).write_bytes(b"".join(json.dumps(r).encode() + b"\n" for r in (user,row)))
        result = self.send("Stop", cid, prompt, transcriptPath=full.as_uri(), **opts)
        self.assertEqual(result, {})
        return full

    def receive(self, route="alpha/control", cid="receiver", **opts):
        result = self.send("SessionStart", cid, f"[SC:resume {route}] 继续", **opts)
        if not result:
            return ""
        return result["injectSteps"][0]["systemMessage"]["systemMessage"]

    def test_unrelated_and_child_windows_cannot_intercept_or_consume(self):
        self.stop()
        for prompt in ("", "继续", "请解释 [SC:resume alpha/control]",
                       "[SC:resume alpha/control]trailing", "[SC:resume alpha/control/extra]"):
            self.assertEqual(self.send("SessionStart", "research", prompt), {})
        self.assertFalse(self.receive("alpha/review"))
        self.assertFalse(self.receive("beta/control"))
        self.assertFalse(self.receive(rootConversationId="parent"))
        self.assertFalse(self.receive(workspacePaths=[str(self.home)]))
        self.assertFalse(self.receive(workspacePaths=[]))
        self.assertFalse(self.receive(cid="primary"))
        self.assertFalse(list(self.store.glob("hf_*")))
        doc = self.receive(workspacePaths=[str(self.project)])
        self.assertIn("ICE48", doc)
        self.assertFalse(self.receive(cid="another"))
        self.assertFalse(self.receive("primary", cid="by-id"))
        self.assertEqual(len(list(self.store.glob("hf_*/PUBLISHED.seal"))), 1)

    def test_two_roles_reconnect_independently_even_after_a_later_stop(self):
        self.stop()
        self.stop("worker", "alpha/code", "FIR90")
        control = self.receive()
        self.assertIn("ICE48", control)
        self.assertNotIn("FIR90", control)
        worker = self.receive("alpha/code", "second")
        self.assertIn("FIR90", worker)
        self.assertNotIn("ICE48", worker)

    def test_same_name_collision_needs_source_id(self):
        self.stop()
        self.stop("second", tag="FIR90")
        self.assertFalse(self.receive())
        self.assertIn("ICE48", self.receive("primary"))
        self.assertIn("FIR90", self.receive("second","r2"))

    def test_reject_child_source_expiry_and_non_directed_chats(self):
        self.stop(rootConversationId="different")
        self.assertFalse(self.receive())
        with patch("time.time",return_value=10000):
            self.stop("second")
        for now in (9999,11801):
            with patch("time.time",return_value=now):
                self.assertFalse(self.receive())
        with patch("time.time",return_value=10100):
            self.assertIn("ICE48", self.receive())

    def test_child_checkpoint_recovers_locally_without_exporting_a_route(self):
        full = self.stop("child", rootConversationId="parent")
        for path in (full, full.with_name("transcript.jsonl")):
            with path.open("ab") as stream:
                stream.write(b'{"type":"CHECKPOINT","source":"SYSTEM","step_index":2,"content":"x"}\n')
        recovery = self.send("PreInvocation", "child", "continue",
                             transcriptPath=full.as_uri(), rootConversationId="parent")
        self.assertIn("ICE48", recovery["injectSteps"][0]["systemMessage"]["systemMessage"])
        self.assertFalse(self.receive("child"))
        self.assertFalse(self.receive("alpha/control"))

    def test_unchanged_compact_cannot_authorize_a_changed_full_transcript(self):
        full = self.stop()
        saved = full.read_bytes()
        full.write_bytes(saved.replace(b"ICE48", b"BAD42"))
        self.assertFalse(self.receive())
        self.assertFalse(list(self.store.glob("hf_*")))
        full.write_bytes(saved)
        self.assertIn("ICE48",self.receive())

    def test_full_path_maps_to_distinct_streams_and_local_file_uri(self):
        full = self.stop()
        compact = full.with_name("transcript.jsonl")
        for file in (compact, full):
            self.assertEqual(_resolve_transcript_paths(file.as_uri(), ""), (compact, full))
        self.assertEqual(_normalize_workspace_key([str(self.project)]),
                         _normalize_workspace_key([self.project.as_uri()]))
        self.assertIsNone(_normalize_workspace_key(["file://other-host/share"]))
        compact.rename(compact.with_suffix(".saved"))
        self.assertEqual(_resolve_transcript_paths(full.as_uri(), ""), (full,None))
        self.assertEqual(_resolve_transcript_paths(full.as_uri(), "primary"), (full,None))

    def test_full_response_id_is_optional_only_on_matching_host_rows(self):
        full = self.stop()
        compact = full.with_name("transcript.jsonl")
        def pair(left, right):
            for path, row in ((compact, left),(full, right)):
                path.write_bytes(json.dumps(row).encode() + b"\n")
            return [r for r in parse_session_logs(compact,full) if r.pairing_state=="PAIR_VERIFIED"]
        for kind, source in (("PLANNER_RESPONSE","MODEL"),("CHECKPOINT","SYSTEM")):
            row = dict(type=kind,source=source,step_index=3,status="DONE",content="A\n<truncated 3 bytes>\nB",
                       truncated_fields=["content"])
            expanded = dict(row,content="A汉B",response_id="one")
            expanded.pop("truncated_fields")
            self.assertEqual(pair(row,expanded)[0].content,"A汉B")
            self.assertFalse(pair(dict(row,response_id="two"),expanded))
            self.assertFalse(pair(row,dict(expanded,content="AxxB")))
            self.assertFalse(pair(row,dict(expanded,response_id=42)))
        user = dict(type="USER_INPUT",source="USER_EXPLICIT",step_index=4,status="DONE",content="hello")
        self.assertFalse(pair(user,dict(user,response_id="one")))

    def test_old_full_cursor_moves_once_and_preserves_delivery(self):
        full = self.stop()
        compact = full.with_name("transcript.jsonl")
        for path in (compact, full):
            with path.open("ab") as stream:
                stream.write(b'{"type":"CHECKPOINT","source":"SYSTEM","step_index":2,"content":"x"}\n')
        with journal(self.store, "primary") as (state, save):
            scan(full, state)
            state.update(sent_cycle=state["cycle"], snapshot="old-archive")
            save()
        self.assertEqual(self.send("PreInvocation","primary","continue",transcriptPath=str(full)), {})
        with journal(self.store, "primary") as (state, save):
            self.assertEqual(state["snapshot"], "old-archive")
            self.assertEqual(state["offset"], compact.stat().st_size)
            self.assertEqual(state["file"][1], compact.stat().st_ino)
            self.assertFalse(migrate_full_cursor(compact,full,state))
        new = b'{"type":"USER_INPUT","source":"USER_EXPLICIT","step_index":3,"content":"next"}\n'
        for path in (compact, full):
            with path.open("ab") as stream:
                stream.write(new)
        self.assertEqual(self.send("PreInvocation","primary","next",transcriptPath=str(full)), {})

    def test_old_cursor_not_reused_for_modified_or_unpaired_rows(self):
        full = self.stop()
        compact = full.with_name("transcript.jsonl")
        state = {}
        scan(full, state)
        before = state.copy()
        original = full.read_bytes()
        for path in (compact,full):
            path.write_bytes(path.read_bytes().replace(b"ICE48", b"BAD42"))
        self.assertFalse(migrate_full_cursor(compact,full,state))
        self.assertEqual(before,state)
        full.write_bytes(original)
        self.assertFalse(migrate_full_cursor(compact,full,state))
        self.assertEqual(before,state)
