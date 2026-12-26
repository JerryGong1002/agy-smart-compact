"""4.0 lifecycle hooks for local continuity and capability-bound recall."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import sys
import time
from collections.abc import Sequence

from .paths import DEFAULT_EXPORT_DIR, DEFAULT_STORE_DIR, _is_global_config_path
from . import lifecycle
from .session_cursor import key, log_event, journal

DEFAULT_TTL_SECONDS = 1800  # 30 minutes
_SAFE_TOKEN_RE = re.compile(r"[^A-Za-z0-9._-]+")
_DIRECTIVE = re.compile(
    r"^\s*\[SC:(handoff|resume) ([A-Za-z0-9][A-Za-z0-9_.-]{0,63}"
    r"(?:/[A-Za-z0-9][A-Za-z0-9_.-]{0,63})?)\](?=\s|$)"
)


def _top_level(payload):
    return payload.get("rootConversationId") in (None, "", payload.get("conversationId"))


def _directive(payload, action):
    """A top-level user request must start with a literal handoff directive."""
    if not _top_level(payload):
        return ""
    value = payload.get("lastUserInput")
    match = _DIRECTIVE.match(value) if isinstance(value, str) else None
    return match[2] if match and match[1] == action else ""


def _local_path(item: object) -> Path | None:
    """Decode local file URIs without losing POSIX roots or Windows drives."""
    if not isinstance(item, str) or not item.strip():
        return None
    raw = item.strip()
    if raw.lower().startswith("file://"):
        from urllib.parse import unquote, urlsplit
        parts = urlsplit(raw)
        if parts.netloc.lower() not in ("", "localhost") or parts.query or parts.fragment:
            return None
        raw = unquote(parts.path)
        if os.name == "nt" and re.match(r"^/[a-zA-Z]:/", raw):
            raw = raw[1:]
    if not raw or "\x00" in raw:
        return None
    return Path(raw).expanduser()


def __getattr__(name):
    if name in ("TranscriptScanResult", "scan_transcript_state"):
        from . import snapshot
        return getattr(snapshot, name)
    raise AttributeError(name)


def _sanitize_key(raw: str) -> str:
    cleaned = _SAFE_TOKEN_RE.sub("_", (raw or "").strip())
    return cleaned[:96] or "unknown"


def _normalize_workspace_key(workspace_paths: object) -> str | None:
    """Produce a deterministic hash key for non-empty `workspacePaths`, or None if empty."""
    if not isinstance(workspace_paths, list) or not workspace_paths:
        return None
    normed: list[str] = []
    for item in workspace_paths:
        path = _local_path(item)
        if path is None:
            return None
        try:
            resolved = os.path.normcase(str(path.resolve()))
        except OSError:
            return None
        normed.append(resolved)
    if not normed:
        return None
    unique_sorted = sorted(set(normed))
    joined = "|".join(unique_sorted)
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()[:24]


def _extract_first_workspace_path(workspace_paths: object) -> Path | None:
    if not isinstance(workspace_paths, list) or not workspace_paths:
        return None
    for item in workspace_paths:
        path = _local_path(item)
        if path is not None and path.is_dir():
            return path
    return None


def _resolve_transcript_paths(
    transcript_path_raw: object, conversation_id: object
) -> tuple[Path | None, Path | None]:
    """Locate `transcript.jsonl` and optional sibling `transcript_full.jsonl`."""
    candidates: list[Path] = []
    path = _local_path(transcript_path_raw)
    if path is not None:
        # agy may supply the full transcript to every hook. Scan the small
        # stream and pair the full one only at preparation / archive time.
        if path.name == "transcript_full.jsonl":
            candidates.append(path.with_name("transcript.jsonl"))
        candidates.append(path)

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
                if sibling_full.is_file() and not cand.samefile(sibling_full):
                    return cand, sibling_full
                return cand, None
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


def _append_jsonl_event(log_path: Path, event_obj: dict[str, object]) -> None:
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
    handoff_summary: dict[str, object],
    source_conversation_id: str,
    workspace_key: str | None,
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
    payload: dict[str, object],
    *,
    store_dir: Path,
    export_dir: Path,
) -> dict[str, object]:
    return lifecycle.handle(payload, store_dir, export_dir)


def handle_stop(payload: dict[str, object], *, store_dir: Path, export_dir: Path) -> dict[str, object]:
    return lifecycle.handle(payload, store_dir, export_dir, stop=True)


def handle_session_start(
    payload: dict[str, object],
    *,
    store_dir: Path,
    ttl_seconds: int = DEFAULT_TTL_SECONDS,
    export_dir: Path = DEFAULT_EXPORT_DIR,
    now_ts: float | None = None,
) -> dict[str, object]:
    """Only a directed, top-level request may claim a different conversation."""
    conv_id = str(payload.get("conversationId") or "").strip()
    target = _directive(payload, "resume")
    if not conv_id or not target or target == conv_id:
        return {}
    route = key(target) if "/" in target else None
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
    candidates: dict[str, dict[str, object]] = {}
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
        src = item.get("source_conversation_id")
        if not isinstance(src, str) or not src or src == conv_id:
            continue
        if not route and src != target:
            continue
        if item.get("trigger_reason") not in ("in_session_checkpoint", "stop_deferred"):
            continue
        created_ts = item.get("created_ts")
        if not isinstance(created_ts, (int, float)):
            continue
        if not 0 <= current_time - float(created_ts) <= ttl_seconds:
            continue
        if src not in candidates or candidates[src]["created_ts"] <= created_ts:
            candidates[src] = item

    # Use the newest snapshot only. Older versions of the same conversation
    # must not leak into further parallel windows after the latest was claimed.
    matches = [entry for entry in candidates.values() if not route or entry.get("route") == route]
    # With duplicate task/role names even the newest source may be the wrong
    # window. A caller can resolve a collision with the exact conversation ID.
    if len(matches) != 1:
        return {}
    cand = matches[0]
    src = cand["source_conversation_id"]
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
            meta = mf["source_metadata"]
            origin = meta.get("workspace_root")
            if not origin or _normalize_workspace_key([origin]) not in {
                _normalize_workspace_key([p]) for p in paths
            }:
                return {}
            if Path(meta["compact_path"]).parents[2].name != src:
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
    payload: dict[str, object],
    *,
    event_override: str | None = None,
    store_dir: Path = DEFAULT_STORE_DIR,
    export_dir: Path = DEFAULT_EXPORT_DIR,
    ttl_seconds: int = DEFAULT_TTL_SECONDS,
) -> dict[str, object]:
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


def main(argv: Sequence[str] | None = None) -> int:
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
