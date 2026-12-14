"""4.0 lifecycle hooks for local continuity and capability-bound recall."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import sys
import time
from typing import Any, Optional, Sequence

from .paths import DEFAULT_EXPORT_DIR, DEFAULT_STORE_DIR, _is_global_config_path
from . import lifecycle
from .session_cursor import key, log_event, journal

DEFAULT_TTL_SECONDS = 1800  # 30 minutes
_SAFE_TOKEN_RE = re.compile(r"[^A-Za-z0-9._-]+")


def __getattr__(name):
    if name in ("TranscriptScanResult", "scan_transcript_state"):
        from . import snapshot
        return getattr(snapshot, name)
    raise AttributeError(name)


def _sanitize_key(raw: str) -> str:
    cleaned = _SAFE_TOKEN_RE.sub("_", (raw or "").strip())
    return cleaned[:96] or "unknown"


def _normalize_workspace_key(workspace_paths: Any) -> Optional[str]:
    """Produce a deterministic hash key for non-empty `workspacePaths`, or None if empty."""
    if not isinstance(workspace_paths, list) or not workspace_paths:
        return None
    normed: list[str] = []
    for item in workspace_paths:
        if not isinstance(item, str) or not item.strip():
            continue
        raw = item.strip()
        if raw.lower().startswith("file:///"):
            raw = raw[8:]
        elif raw.lower().startswith("file://"):
            raw = raw[7:]
        try:
            resolved = os.path.normcase(str(Path(raw).resolve()))
        except OSError:
            resolved = os.path.normcase(raw)
        normed.append(resolved)
    if not normed:
        return None
    unique_sorted = sorted(set(normed))
    joined = "|".join(unique_sorted)
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()[:24]


def _extract_first_workspace_path(workspace_paths: Any) -> Optional[Path]:
    if not isinstance(workspace_paths, list) or not workspace_paths:
        return None
    for item in workspace_paths:
        if isinstance(item, str) and item.strip():
            raw = item.strip()
            if raw.lower().startswith("file:///"):
                raw = raw[8:]
            elif raw.lower().startswith("file://"):
                raw = raw[7:]
            p = Path(raw)
            if p.is_dir():
                return p
    return None


def _resolve_transcript_paths(
    transcript_path_raw: Any, conversation_id: Any
) -> tuple[Optional[Path], Optional[Path]]:
    """Locate `transcript.jsonl` and optional sibling `transcript_full.jsonl`."""
    candidates: list[Path] = []
    if isinstance(transcript_path_raw, str) and transcript_path_raw.strip():
        raw = os.path.expanduser(transcript_path_raw.strip())
        if raw.lower().startswith("file:///"):
            raw = raw[8:]
        elif raw.lower().startswith("file://"):
            raw = raw[7:]
        candidates.append(Path(raw))

    if isinstance(conversation_id, str) and conversation_id.strip():
        cid = _sanitize_key(conversation_id.strip())
        home_gemini = Path.home() / ".gemini"
        for surface in ("antigravity", "antigravity-ide", "antigravity-cli"):
            candidates.append(
                home_gemini
                / surface
                / "brain"
                / cid
                / ".system_generated"
                / "logs"
                / "transcript.jsonl"
            )

    for cand in candidates:
        try:
            if cand.is_file():
                sibling_full = cand.with_name("transcript_full.jsonl")
                return cand, (sibling_full if sibling_full.is_file() else None)
        except OSError:
            continue
    return None, None


def _markers_dir(store_dir: Path) -> Path:
    d = store_dir.resolve() / "_hook_markers"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _events_dir(store_dir: Path) -> Path:
    d = store_dir.resolve() / "_hook_events"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _try_claim_marker(store_dir: Path, marker_name: str) -> bool:
    """Atomically claim a one-time lifecycle event via `os.mkdir` (zero file overwrite/delete)."""
    safe_name = _sanitize_key(marker_name)
    target = _markers_dir(store_dir) / safe_name
    try:
        os.mkdir(target)
        return True
    except FileExistsError:
        return False


def _marker_exists(store_dir: Path, marker_name: str) -> bool:
    safe_name = _sanitize_key(marker_name)
    return (_markers_dir(store_dir) / safe_name).is_dir()


def _append_jsonl_event(log_path: Path, event_obj: dict[str, Any]) -> None:
    """Append a single UTF-8 JSON line to `log_path` using binary append mode (`ab`) + `fsync`."""
    log_path.parent.mkdir(parents=True, exist_ok=True)
    line = (
        json.dumps(event_obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        + "\n"
    ).encode("utf-8")
    with open(log_path, "ab") as fh:
        fh.write(line)
        fh.flush()
        os.fsync(fh.fileno())


def _register_workspace_handoff(
    *,
    store_dir: Path,
    handoff_summary: dict[str, Any],
    source_conversation_id: str,
    workspace_key: Optional[str],
    trigger_reason: str,
) -> None:
    record = {
        "handoff_id": handoff_summary["handoff_id"],
        "export_path": handoff_summary["export_path"],
        "estimated_tokens": handoff_summary["estimated_tokens"],
        "record_count": handoff_summary["record_count"],
        "source_conversation_id": source_conversation_id,
        "workspace_key": workspace_key,
        "trigger_reason": trigger_reason,
        "created_ts": time.time(),
    }
    _append_jsonl_event(_events_dir(store_dir) / "workspace_handoffs.jsonl", record)


def handle_pre_invocation(
    payload: dict[str, Any],
    *,
    store_dir: Path,
    export_dir: Path,
) -> dict[str, Any]:
    return lifecycle.handle(payload, store_dir, export_dir)


def handle_stop(payload: dict[str, Any], *, store_dir: Path, export_dir: Path) -> dict[str, Any]:
    return lifecycle.handle(payload, store_dir, export_dir, stop=True)


def handle_session_start(
    payload: dict[str, Any],
    *,
    store_dir: Path,
    ttl_seconds: int = DEFAULT_TTL_SECONDS,
    export_dir: Path = DEFAULT_EXPORT_DIR,
    now_ts: Optional[float] = None,
) -> dict[str, Any]:
    """Handle `SessionStart`: auto-inject latest unclaimed workspace handoff within TTL."""
    conv_id = str(payload.get("conversationId") or "").strip()
    if not conv_id:
        return {}
    ws_key = _normalize_workspace_key(payload.get("workspacePaths"))
    if ws_key is None:
        # Empty workspacePaths: never auto-inject across unscoped conversations
        return {}

    handoffs_log = _events_dir(store_dir) / "workspace_handoffs.jsonl"
    if not handoffs_log.is_file():
        return {}

    try:
        raw_bytes = handoffs_log.read_bytes()
    except OSError:
        return {}

    last_lf = raw_bytes.rfind(b"\n")
    if last_lf < 0:
        return {}

    current_time = time.time() if now_ts is None else float(now_ts)
    candidates: list[dict[str, Any]] = []
    for raw_line in raw_bytes[: last_lf + 1].split(b"\n")[:-1]:
        stripped = raw_line.strip()
        if not stripped:
            continue
        try:
            item = json.loads(stripped.decode("utf-8"))
        except Exception:
            continue
        if not isinstance(item, dict):
            continue
        if item.get("workspace_key") != ws_key:
            continue
        if item.get("source_conversation_id") == conv_id:
            continue
        created_ts = item.get("created_ts")
        if not isinstance(created_ts, (int, float)):
            continue
        if not 0 <= current_time - float(created_ts) <= ttl_seconds:
            continue
        candidates.append(item)

    # Use the newest snapshot only. Older versions of the same conversation
    # must not leak into further parallel windows after the latest was claimed.
    if not candidates:
        return {}
    cand = max(candidates, key=lambda it: it["created_ts"])
    src = str(cand.get("source_conversation_id") or "")
    paths = payload.get("workspacePaths")
    deferred = cand.get("trigger_reason") == "stop_deferred"
    identity = key(ws_key + "|" + src + "|" + str(cand.get("prefix"))) if deferred else str(cand.get("handoff_id") or "")
    if not identity:
        return {}
    claim = f"handoff_claimed_{identity}.claimed"
    with journal(store_dir, "handoff:" + identity) as (status, save):
        if status is None or _marker_exists(store_dir, claim):
            return {}
        try:
            if deferred:
                cand = lifecycle.materialize(cand, store_dir, export_dir, paths)
            hid = cand["handoff_id"]
            doc, mf, _ = lifecycle.verified_export(store_dir, Path(cand["export_path"]), hid, records=True, handoff=True)
            origin = mf["source_metadata"].get("workspace_root")
            if origin and os.path.normcase(str(Path(origin).resolve())) not in {
                os.path.normcase(str(Path(p).resolve())) for p in paths if isinstance(p,str)
            } and _normalize_workspace_key([origin]) != ws_key:
                return {}
        except Exception as exc:
            log_event(store_dir, conv_id, "handoff_failed",error=type(exc).__name__)
            return {}
        if not _try_claim_marker(store_dir, claim):
            return {}
        marker = key(conv_id + "|" + hid)
        log_event(store_dir, conv_id, "injection_requested", marker=marker, phase="handoff")
        return lifecycle.message(f"[AGY_SMART_COMPACT_V4:{marker}]\n[AGY_SMART_COMPACT_SESSION_HANDOFF]\n"
                                 "Historical workspace context only. Current instructions take priority.\n" + doc)


def dispatch_hook_event(
    payload: dict[str, Any],
    *,
    event_override: Optional[str] = None,
    store_dir: Path = DEFAULT_STORE_DIR,
    export_dir: Path = DEFAULT_EXPORT_DIR,
    ttl_seconds: int = DEFAULT_TTL_SECONDS,
) -> dict[str, Any]:
    """Route a decoded hook JSON payload to the matching lifecycle handler."""
    if _is_global_config_path(Path(store_dir)) or _is_global_config_path(Path(export_dir)):
        raise ValueError("Refusing to store private history under plugin configuration")
    event_name = (event_override or str(payload.get("hookEventName") or "")).strip()
    if event_name == "PreInvocation":
        return handle_pre_invocation(
            payload, store_dir=store_dir, export_dir=export_dir
        )
    if event_name == "SessionStart":
        return handle_session_start(
            payload, store_dir=store_dir, ttl_seconds=ttl_seconds, export_dir=export_dir
        )
    if event_name == "Stop":
        return handle_stop(payload, store_dir=store_dir, export_dir=export_dir)
    return {}


def build_parser():
    import argparse
    parser = argparse.ArgumentParser(
        prog="auto_hook",
        description="Lifecycle hook processor for agy-smart-compact (PreInvocation, SessionStart, Stop).",
    )
    parser.add_argument(
        "--event",
        type=str,
        default=None,
        help="Optional hookEventName override (defaults to stdin payload hookEventName).",
    )
    parser.add_argument(
        "--store-dir",
        type=Path,
        default=DEFAULT_STORE_DIR,
        help="Sealed package store directory.",
    )
    parser.add_argument(
        "--export-dir",
        type=Path,
        default=DEFAULT_EXPORT_DIR,
        help="Exported STATE_LEDGER directory.",
    )
    parser.add_argument(
        "--ttl-seconds",
        type=int,
        default=DEFAULT_TTL_SECONDS,
        help="SessionStart handoff TTL in seconds (default: 1800).",
    )
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        reconf = getattr(stream, "reconfigure", None)
        if callable(reconf):
            try:
                reconf(encoding="utf-8")
            except Exception:
                pass

    try:
        # Normal stdio hooks have only three key/value pairs. Defer CLI help
        # and terminal formatting imports to the manual path on Windows.
        opts = list(argv if argv is not None else sys.argv[1:])
        flags = opts[::2]
        if (len(opts) == 6 and set(flags) == {"--store-dir", "--export-dir", "--event"}
                and all(not v.startswith("--") for v in opts[1::2])):
            pairs = dict(zip(flags, opts[1::2]))
            store = Path(pairs["--store-dir"])
            export = Path(pairs["--export-dir"])
            event, ttl = pairs["--event"], DEFAULT_TTL_SECONDS
        else:
            args = build_parser().parse_args(opts)
            event, ttl = args.event, args.ttl_seconds
            store, export = args.store_dir, args.export_dir
        raw_stdin = sys.stdin.read().lstrip("\ufeff")
        payload = json.loads(raw_stdin) if raw_stdin.strip() else {}
        if not isinstance(payload, dict):
            payload = {}
        result = dispatch_hook_event(
            payload, event_override=event, store_dir=store, export_dir=export, ttl_seconds=ttl
        )
        sys.stdout.write(json.dumps(result, ensure_ascii=False) + "\n")
        sys.stdout.flush()
    except Exception as exc:
        # Fail-open safety guarantee: never block or break the user's conversation turn
        sys.stderr.write(f"[agy-smart-compact hook warning] {type(exc).__name__}\n")
        sys.stderr.flush()
        sys.stdout.write("{}\n")
        sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
