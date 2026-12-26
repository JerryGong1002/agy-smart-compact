"""Append-only per-conversation cursor. No message bodies, export secrets or prompts."""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import time

_SYSTEM_SOURCES = ("SYSTEM", "SYSTEM_SDK")
# The desktop app wraps injected text in a host envelope. Match only the first
# line of the payload, never a marker quoted inside another message or tool.
_MARK = re.compile(
    r"\s*(?:(?:The following is a <SYSTEM_MESSAGE>[^\r\n]*\s*)?"
    r"<SYSTEM_MESSAGE>\s*The following system message was injected by a "
    r"(?:PreInvocation|SessionStart) hook:\s*)?"
    r"\[AGY_SMART_COMPACT_V4:([0-9a-f]{20})\](?=\s|$)"
)
_PLUGIN = re.compile(r"(?<![a-z0-9-])(?:agy-smart-compact(?:-auto)?|sc4-lab|smart-compact-lab)(?![a-z0-9-])", re.I)
_RECALL = re.compile(
    r"(?:mcp[_.:-]+)?(?:(?:agy[-_]smart[-_]compact|sc4[-_]lab|smart[-_]compact[-_]lab)[_.:-]+)?"
    r"(?:recall[_.:-]+)?episodic_(?:search|get_step)"
)


def _scalar(value):
    if isinstance(value, str) and value.startswith('"'):
        try:
            return json.loads(value)
        except (ValueError, RecursionError):
            return None
    return value


def _addressed(row, hid):
    """Count only a model-originated call naming this exact archive."""
    calls = row.get("tool_calls")
    if row.get("source") != "MODEL" or not isinstance(calls, list):
        return False
    for call in calls:
        if not isinstance(call, dict):
            continue
        name, args = call.get("name"), call.get("args")
        if name == "call_mcp_tool" and isinstance(args, dict):
            # App uses a generic dispatcher. Only recognize the plugin's server.
            if _scalar(args.get("ServerName")) not in (
                "agy-smart-compact_recall", "agy-smart-compact-lab_recall",
                "sc4-lab_recall", "recall", "agy-smart-compact-recall",
            ):
                continue
            name, args = _scalar(args.get("ToolName")), args.get("Arguments")
        if not isinstance(name, str) or not _RECALL.fullmatch(name):
            continue
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except (ValueError, RecursionError):
                continue
        # SDK argument maps sometimes store each scalar as serialized JSON.
        if isinstance(args, dict) and args.get("handoff_id") in (hid, json.dumps(hid)):
            return True
    return False


def _plugin_error(row):
    for value in (row.get("error"), row.get("content")):
        if isinstance(value, dict):
            value = value.get("message")
        if isinstance(value, str) and _PLUGIN.search(value):
            return True
    return False

def key(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:20]


def _tail(f):
    f.seek(0, os.SEEK_END)
    end = f.tell()
    f.seek(max(0, end - 65536))
    b = f.read()
    for line in reversed(b.split(b"\n")[:-1]):
        try:
            obj = json.loads(line)
            if isinstance(obj, dict) and obj.get("version") == 4:
                return obj
        except (ValueError, UnicodeError):
            continue
    return {}


@contextmanager
def journal(store, conversation):
    """Try once. Process death releases the lock, so failures can be retried."""
    d = store.resolve() / "_v4"
    d.mkdir(parents=True, exist_ok=True)
    if d.resolve().parent != store.resolve():
        raise ValueError("Invalid journal path")
    target = d / (key(conversation) + ".jsonl")
    if target.resolve().parent != d.resolve() or target.is_symlink():
        raise ValueError("Invalid journal file")
    with open(target, "a+b") as f:
        f.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield None, None
            return
        state = _tail(f)
        def persist():
            state["version"] = 4
            data = json.dumps(state, ensure_ascii=True, separators=(",", ":")).encode()
            f.seek(0, os.SEEK_END)
            if f.tell():
                f.seek(-1, os.SEEK_END)
                if f.read(1) != b"\n":
                    f.write(b"\n")
            f.write(data + b"\n")
            f.flush()
        yield state, persist


def _usage(row):
    parts = [row.get(k) for k in ("input_tokens", "cache_read_tokens")]
    values = [v for v in parts if type(v) is int and v >= 0]
    return sum(values) if values else None


def migrate_full_cursor(compact: Path, full: Path, state: dict) -> bool:
    """Preserve delivery state when switching an existing full-file cursor.

    Reuse the old checkpoint and pending marker only for a byte-verified
    prefix with a one-to-one matching compact row at every position. Any
    rotation, lag, reordering or ambiguity falls back to the normal rescan.
    """
    if not state.get("file") or not state.get("lines"):
        return False
    try:
        with full.open("rb") as original, compact.open("rb") as target:
            st = os.fstat(original.fileno())
            if state["file"] != [st.st_dev, st.st_ino, key(str(full.resolve()))]:
                return False
            from .transcript_parser import _records_compatible
            old, new = hashlib.sha256(), hashlib.sha256()
            for _ in range(state["lines"]):
                left, right = target.readline(), original.readline()
                if not left.endswith(b"\n") or not right.endswith(b"\n"):
                    return False
                a, b = json.loads(left), json.loads(right)
                if not isinstance(a, dict) or not isinstance(b, dict) or not _records_compatible(a, b)[0]:
                    return False
                old.update(right)
                new.update(left)
            if original.tell() != state.get("offset") or old.hexdigest() != state.get("prefix"):
                return False
            st = os.fstat(target.fileno())
            identity = [st.st_dev, st.st_ino, key(str(compact.resolve()))]
            state.update(file=identity, prefix=new.hexdigest(), offset=target.tell())
            return True
    except (OSError, ValueError, TypeError, RecursionError):
        return False


def scan(path: Path, state: dict):
    """Verify the prior prefix before decoding only complete appended lines."""
    with path.open("rb") as src:
        st = os.fstat(src.fileno())
        identity = [st.st_dev, st.st_ino, key(str(path.resolve()))]
        cursor = state.get("offset", 0)
        h = hashlib.sha256()
        valid = (state.get("file") == identity and 0 <= cursor <= st.st_size)
        if valid:
            remaining = cursor
            while remaining:
                part = src.read(min(remaining, 1024 * 1024))
                if not part:
                    raise OSError("transcript shortened")
                h.update(part)
                remaining -= len(part)
            valid = h.hexdigest() == state.get("prefix")
        if not valid:
            src.seek(0)
            cursor, h = 0, hashlib.sha256()
            state.clear()
            state.update(file=identity, lines=0, cycle="initial", epoch=0)
        delta = src.read(st.st_size - cursor)
        if len(delta) != st.st_size - cursor:
            raise OSError("transcript shortened")
    delta = delta[:delta.rfind(b"\n") + 1]
    h.update(delta)
    state.update(prefix=h.hexdigest(), offset=cursor+len(delta))
    receipts = set()
    for raw in delta.split(b"\n")[:-1]:
        state["lines"] += 1
        try:
            row = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(row, dict):
            continue
        kind = row.get("type")
        step = row.get("step_index")
        if type(step) is int:
            if step <= state.get("last_step", -1):
                # The slow parser will reconstruct inherited and superseded rows.
                state["epoch"] += 1
                for k in ("snapshot","prepared","prepared_lines","prepared_through","updated","checked","stop","usage","jump","pending"):
                    state.pop(k, None)
                if step <= state.get("checkpoint_step", -1):
                    state.pop("checkpoint", None)
                    state.pop("checkpoint_step", None)
                    state["cycle"] = "rewind_" + str(state["lines"])
            state["last_step"] = step
        if kind == "CHECKPOINT":
            for k in ("usage", "jump", "prepared", "prepared_lines", "prepared_through", "updated", "checked", "pending", "stop"):
                state.pop(k, None)
            state["cycle"] = key(str(state["lines"]) + "|" + hashlib.sha256(raw).hexdigest())
            state["checkpoint"] = state["lines"]
            state["checkpoint_step"] = step if type(step) is int else -1
            state["after"] = 0
            state.pop("recall_seen",None)
            state.pop("retry",None)
        elif kind == "PLANNER_RESPONSE":
            state["after"] = state.get("after", 0) + 1
            hid = state.get("snapshot")
            if hid and state.get("archived_cycle") == state["cycle"] and _addressed(row, hid):
                receipts.add("model:" + hid)
            usage = _usage(row)
            if usage is not None:
                prev = state.get("usage", usage)
                state["jump"] = max(0, usage - prev)
                state["usage"] = usage
        elif row.get("source") in _SYSTEM_SOURCES:
            if kind == "SYSTEM_MESSAGE" and row.get("status", "DONE") == "DONE":
                body = row.get("content")
                if isinstance(body, str) and (match := _MARK.match(body)):
                    receipts.add(match[1])
            elif kind == "ERROR_MESSAGE" and _plugin_error(row):
                receipts.add("hook_error")
        if (kind == "USER_INPUT" or (kind == "PLANNER_RESPONSE" and row.get("content"))
            or (kind == "GENERIC" and row.get("status") in ("ERROR", "FAILED"))):
            state["revision"] = state["lines"]
    return receipts


def log_event(store, conversation, stage, **fields):
    d = store.resolve() / "_v4"
    d.mkdir(parents=True, exist_ok=True)
    item = dict(ts=time.time(), session=key(conversation), stage=stage, **fields)
    path = d / "events.jsonl"
    if path.resolve().parent != d.resolve() or path.is_symlink() or d.resolve().parent != store.resolve():
        raise ValueError("Invalid events file")
    with open(path, "ab") as f:
        f.write(json.dumps(item, separators=(",", ":")).encode() + b"\n")
