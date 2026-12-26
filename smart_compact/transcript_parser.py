"""Two-pass deterministic transcript parser, branch state machine, and confined side-file collector."""

from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
import os
from pathlib import Path
import re
import stat
from typing import Any, Optional
from urllib.parse import unquote, urlparse

from .models import (
    ArchivedRecord,
    AttachmentRecord,
    SIDE_FILE_AMBIGUOUS,
    SmartCompactError,
    SourceConcurrentMutationError,
    redact_secrets,
)

_MID_TRUNC_RE = re.compile(r"\n<truncated (\d+) bytes>\n")
_UPSTREAM_TRUNC_RE = re.compile(
    r"(?<!`)<truncated(?:\s+\d+[^>\r\n]*|\s+output|\s+content)>"
)
_FILE_URI_RE = re.compile(r"""file:///[^\s"'<>`)\]]+""")
_CREATED_AT_LINE_RE = re.compile(r"^Created At:\s*(.+)$", re.MULTILINE)
_SCALAR_INT_RE = re.compile(r"-?\d+")
_SCALAR_FLOAT_RE = re.compile(r"-?\d+\.\d+")

_SENSITIVE_FIELD_KEYS = frozenset(
    {
        "capability",
        "authorization",
        "api_key",
        "apikey",
        "access_token",
        "secret",
        "x-codeium-csrf-token",
        "csrf_token",
    }
)

_BINARY_EXTENSIONS = frozenset(
    {
        ".pdf",
        ".png",
        ".jpg",
        ".jpeg",
        ".gif",
        ".webp",
        ".bmp",
        ".ico",
        ".zip",
        ".gz",
        ".tar",
        ".7z",
        ".mp3",
        ".wav",
        ".mp4",
        ".mov",
        ".sqlite",
        ".db",
        ".exe",
        ".dll",
    }
)
_MAX_HASHABLE_EXTERNAL_BYTES = 16_777_216


@dataclass
class _PhysicalLine:
    index: int
    line_no: int
    byte_offset: int
    byte_len: int
    line_sha256: str
    obj: dict[str, Any]


@dataclass
class _MergedCandidate:
    stream_pos: int
    pairing_state: str
    carrier: str
    primary_obj: dict[str, Any]
    compact_line: Optional[_PhysicalLine] = None
    full_line: Optional[_PhysicalLine] = None
    omitted_bytes: dict[str, int] = field(default_factory=dict)
    epoch_id: int = 0
    branch_state: str = "UNDETERMINED"


def _snapshot_jsonl_file(path: Path) -> list[_PhysicalLine]:
    """Read complete LF-terminated UTF-8 JSONL lines while verifying handle identity and prefix SHA-256."""
    try:
        st_pre = os.stat(path)
    except OSError as exc:
        raise FileNotFoundError(f"Transcript file not accessible: {path}") from exc

    pre_dev = st_pre.st_dev
    pre_ino = st_pre.st_ino
    pre_size = st_pre.st_size

    try:
        with open(path, "rb") as fh1:
            fst1 = os.fstat(fh1.fileno())
            if (fst1.st_dev, fst1.st_ino) != (pre_dev, pre_ino):
                raise SourceConcurrentMutationError(
                    f"Source transcript rotated between stat and open: {path}"
                )
            if fst1.st_size < pre_size:
                raise SourceConcurrentMutationError(
                    f"Source transcript shortened before read ({fst1.st_size} < {pre_size}): {path}"
                )
            raw1 = fh1.read(pre_size)
    except SourceConcurrentMutationError:
        raise
    except OSError as exc:
        raise SourceConcurrentMutationError(
            f"Source transcript vanished or became unreadable during read: {path}"
        ) from exc

    if len(raw1) < pre_size:
        raise SourceConcurrentMutationError(
            f"Source transcript shortened during read ({len(raw1)} < {pre_size}): {path}"
        )

    # Strictly consume complete LF-terminated (`\n`) UTF-8 lines per v3.1 contract
    last_nl = raw1.rfind(b"\n")
    consumed_bytes = (last_nl + 1) if last_nl >= 0 else 0
    prefix1 = raw1[:consumed_bytes]
    sha1_hex = hashlib.sha256(prefix1).hexdigest()

    try:
        st_post = os.stat(path)
    except OSError as exc:
        raise SourceConcurrentMutationError(
            f"Source transcript disappeared before post-read verification: {path}"
        ) from exc

    if (st_post.st_dev, st_post.st_ino) != (pre_dev, pre_ino):
        raise SourceConcurrentMutationError(
            f"Source transcript rotated (inode/device changed) during read: {path}"
        )
    if st_post.st_size < pre_size:
        raise SourceConcurrentMutationError(
            f"Source transcript shrunk during read ({st_post.st_size} < {pre_size}): {path}"
        )

    try:
        with open(path, "rb") as fh2:
            fst2 = os.fstat(fh2.fileno())
            if (fst2.st_dev, fst2.st_ino) != (pre_dev, pre_ino):
                raise SourceConcurrentMutationError(
                    f"Verification handle inode/device mismatch (rotated): {path}"
                )
            if fst2.st_size < pre_size:
                raise SourceConcurrentMutationError(
                    f"Verification handle shrunk ({fst2.st_size} < {pre_size}): {path}"
                )
            raw2 = fh2.read(consumed_bytes)
    except SourceConcurrentMutationError:
        raise
    except OSError as exc:
        raise SourceConcurrentMutationError(
            f"Source transcript failed verification re-read: {path}"
        ) from exc

    if len(raw2) != consumed_bytes or hashlib.sha256(raw2).hexdigest() != sha1_hex:
        raise SourceConcurrentMutationError(
            f"Source transcript prefix [0, {consumed_bytes}) mutated during read: {path}"
        )

    lines: list[_PhysicalLine] = []
    if not prefix1:
        return lines

    offset = 0
    line_no = 0
    # Split strictly on LF (`\n`), preserving exact byte offsets
    raw_segments = prefix1.split(b"\n")[:-1]
    for seg in raw_segments:
        chunk = seg + b"\n"
        chunk_len = len(chunk)
        stripped = seg.strip()
        if stripped:
            try:
                text = stripped.decode("utf-8")
                obj = json.loads(text)
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise SmartCompactError(
                    f"Malformed JSONL record in {path} at byte offset {offset}: {exc}"
                ) from exc
            if not isinstance(obj, dict):
                raise SmartCompactError(
                    f"Expected JSON object in {path} at byte offset {offset}"
                )
            lines.append(
                _PhysicalLine(
                    index=len(lines),
                    line_no=line_no + 1,
                    byte_offset=offset,
                    byte_len=chunk_len,
                    line_sha256=hashlib.sha256(chunk).hexdigest(),
                    obj=obj,
                )
            )
            line_no += 1
        offset += chunk_len

    return lines


def _strict_json_equal(a: Any, b: Any) -> bool:
    """Recursive JSON value equality where `bool` never equals `int` (`True != 1`)."""
    if isinstance(a, bool) or isinstance(b, bool):
        return (type(a) is type(b)) and (a == b)
    if type(a) is not type(b):
        return False
    if isinstance(a, dict):
        if a.keys() != b.keys():
            return False
        return all(_strict_json_equal(a[k], b[k]) for k in a)
    if isinstance(a, list):
        if len(a) != len(b):
            return False
        return all(_strict_json_equal(x, y) for x, y in zip(a, b))
    return a == b


def _canonicalize_arg_value(val: Any) -> Any:
    """Canonicalize stringified JSON scalars/containers inside tool_calls[].args."""
    if isinstance(val, str):
        s = val.strip()
        if s and (
            s[0] in ('"', "[", "{")
            or s in ("true", "false", "null")
            or _SCALAR_INT_RE.fullmatch(s) is not None
            or _SCALAR_FLOAT_RE.fullmatch(s) is not None
        ):
            try:
                return json.loads(s)
            except Exception:
                return val
        return val
    if isinstance(val, dict):
        return {k: _canonicalize_arg_value(v) for k, v in val.items()}
    if isinstance(val, list):
        return [_canonicalize_arg_value(x) for x in val]
    return val


def _canonicalize_tool_calls(tool_calls: Any) -> list[dict[str, Any]]:
    if not isinstance(tool_calls, list):
        return []
    result: list[dict[str, Any]] = []
    for item in tool_calls:
        if not isinstance(item, dict):
            continue
        cloned = dict(item)
        raw_args = cloned.get("args")
        if isinstance(raw_args, dict):
            cloned["args"] = {k: _canonicalize_arg_value(v) for k, v in raw_args.items()}
        result.append(cloned)
    return result


def _match_truncated_string(c_val: Any, f_val: Any) -> tuple[bool, Optional[int]]:
    """Verify exact `\\n<truncated N bytes>\\n` delimiter, prefix, suffix, and omitted UTF-8 byte count."""
    if not isinstance(c_val, str) or not isinstance(f_val, str):
        return (False, None)

    mid_matches = list(_MID_TRUNC_RE.finditer(c_val))
    if len(mid_matches) == 1:
        m = mid_matches[0]
        declared_n = int(m.group(1))
        prefix = c_val[: m.start()]
        suffix = c_val[m.end() :]
        if len(prefix) + len(suffix) > len(f_val):
            return (False, None)
        if not (f_val.startswith(prefix) and f_val.endswith(suffix)):
            return (False, None)
        omitted = (
            len(f_val.encode("utf-8"))
            - len(prefix.encode("utf-8"))
            - len(suffix.encode("utf-8"))
        )
        if omitted == declared_n:
            return (True, omitted)
        return (False, None)

    if len(mid_matches) > 1:
        return (False, None)

    if "<truncated " in c_val and c_val != f_val:
        return (False, None)

    return (c_val == f_val, 0 if c_val == f_val else None)


def _match_truncated_tool_calls(c_tcs: Any, f_tcs: Any) -> tuple[bool, Optional[int]]:
    if not isinstance(c_tcs, list) or not isinstance(f_tcs, list) or len(c_tcs) != len(f_tcs):
        return (False, None)
    total_omitted = 0
    for c_tc, f_tc in zip(c_tcs, f_tcs):
        if not isinstance(c_tc, dict) or not isinstance(f_tc, dict):
            return (False, None)
        if set(c_tc.keys()) != set(f_tc.keys()):
            return (False, None)
        for extra_k in c_tc.keys():
            if extra_k != "args" and not _strict_json_equal(c_tc[extra_k], f_tc[extra_k]):
                return (False, None)
        if "args" not in c_tc:
            continue
        c_args = c_tc.get("args")
        f_args = f_tc.get("args")
        if c_args is None and f_args is None:
            continue
        if not isinstance(c_args, dict) or not isinstance(f_args, dict):
            return (False, None)
        if set(c_args.keys()) != set(f_args.keys()):
            return (False, None)
        for key, cv in c_args.items():
            fv = f_args[key]
            if isinstance(cv, str) and "\n<truncated " in cv:
                fv_json = (
                    json.dumps(fv, ensure_ascii=False, separators=(",", ":"))
                    if not isinstance(fv, str)
                    else json.dumps(fv, ensure_ascii=False)
                )
                ok, om = _match_truncated_string(cv, fv_json)
                if ok and om is not None:
                    total_omitted += om
                    continue
                fv_go = (
                    fv_json.replace("&", "\\u0026")
                    .replace("<", "\\u003c")
                    .replace(">", "\\u003e")
                )
                ok, om = _match_truncated_string(cv, fv_go)
                if ok and om is not None:
                    total_omitted += om
                    continue
                if isinstance(fv, str):
                    ok, om = _match_truncated_string(cv, fv)
                    if ok and om is not None:
                        total_omitted += om
                        continue
                return (False, None)
            else:
                if not _strict_json_equal(
                    _canonicalize_arg_value(cv), _canonicalize_arg_value(fv)
                ):
                    return (False, None)
    return (True, total_omitted)


def _records_compatible(
    c_obj: dict[str, Any], f_obj: dict[str, Any]
) -> tuple[bool, dict[str, int]]:
    """Epoch-free compatibility check between a compact record and a full record."""
    for fast_key in ("step_index", "source", "type", "created_at", "status"):
        if not _strict_json_equal(c_obj.get(fast_key), f_obj.get(fast_key)):
            return (False, {})

    trunc_fields_raw = c_obj.get("truncated_fields") or []
    trunc_set = set(trunc_fields_raw) if isinstance(trunc_fields_raw, list) else set()
    omitted_map: dict[str, int] = {}

    all_keys = (set(c_obj.keys()) | set(f_obj.keys())) - {"truncated_fields"}
    # Current agy adds this identifier only to the full copy of some model
    # responses and checkpoints. Two present IDs must still agree. The graph
    # below rejects non-unique matches even if the payloads are identical.
    if ("response_id" not in c_obj and "response_id" not in trunc_set
            and isinstance(f_obj.get("response_id"), str) and f_obj["response_id"]
            and (c_obj.get("type"), c_obj.get("source")) in (
                ("PLANNER_RESPONSE", "MODEL"), ("CHECKPOINT", "SYSTEM"))):
        all_keys.discard("response_id")
    for key in all_keys:
        cv = c_obj.get(key)
        fv = f_obj.get(key)
        if key in trunc_set:
            if key == "tool_calls":
                ok, om = _match_truncated_tool_calls(cv, fv)
            else:
                ok, om = _match_truncated_string(cv, fv)
            if not ok:
                return (False, {})
            if om is not None:
                omitted_map[key] = om
        else:
            if key == "tool_calls":
                if not _strict_json_equal(
                    _canonicalize_tool_calls(cv), _canonicalize_tool_calls(fv)
                ):
                    return (False, {})
            else:
                if not _strict_json_equal(cv, fv):
                    return (False, {})

    return (True, omitted_map)


def _pass1_pair_physical_streams(
    c_lines: list[_PhysicalLine],
    f_lines: Optional[list[_PhysicalLine]],
    window_size: int,
) -> list[_MergedCandidate]:
    """Pass 1: Bounded-neighborhood cross-file pairing without any epoch assumption."""
    if f_lines is None:
        return [
            _MergedCandidate(
                stream_pos=idx,
                pairing_state="COMPACT_ONLY",
                carrier="INLINE_COMPACT",
                primary_obj=cl.obj,
                compact_line=cl,
            )
            for idx, cl in enumerate(c_lines)
        ]

    n_c = len(c_lines)
    n_f = len(f_lines)
    adj_c: list[list[int]] = [[] for _ in range(n_c)]
    adj_f: list[list[int]] = [[] for _ in range(n_f)]
    edge_omitted: dict[tuple[int, int], dict[str, int]] = {}

    for i, cl in enumerate(c_lines):
        j_lo = max(0, i - window_size)
        j_hi = min(n_f, i + window_size + 1)
        for j in range(j_lo, j_hi):
            ok, om = _records_compatible(cl.obj, f_lines[j].obj)
            if ok:
                adj_c[i].append(j)
                adj_f[j].append(i)
                edge_omitted[(i, j)] = om

    c_state: list[str] = [""] * n_c
    f_state: list[str] = [""] * n_f
    paired_c_to_f: dict[int, int] = {}
    paired_f_to_c: dict[int, int] = {}

    visited_c = [False] * n_c
    visited_f = [False] * n_f

    for start_i in range(n_c):
        if visited_c[start_i]:
            continue
        if not adj_c[start_i]:
            visited_c[start_i] = True
            c_state[start_i] = "COMPACT_ONLY"
            continue

        comp_c: list[int] = []
        comp_f: list[int] = []
        queue: list[tuple[str, int]] = [("C", start_i)]
        visited_c[start_i] = True
        q_idx = 0
        while q_idx < len(queue):
            side, u = queue[q_idx]
            q_idx += 1
            if side == "C":
                comp_c.append(u)
                for v in adj_c[u]:
                    if not visited_f[v]:
                        visited_f[v] = True
                        queue.append(("F", v))
            else:
                comp_f.append(u)
                for v in adj_f[u]:
                    if not visited_c[v]:
                        visited_c[v] = True
                        queue.append(("C", v))

        comp_c.sort()
        comp_f.sort()
        if len(comp_c) == 1 and len(comp_f) == 1:
            ci, fj = comp_c[0], comp_f[0]
            c_state[ci] = "PAIR_VERIFIED"
            f_state[fj] = "PAIR_VERIFIED"
            paired_c_to_f[ci] = fj
            paired_f_to_c[fj] = ci
        else:
            # Multi-candidate contention or indistinguishable duplicates -> PAIR_AMBIGUOUS
            for ci in comp_c:
                c_state[ci] = "PAIR_AMBIGUOUS"
            for fj in comp_f:
                f_state[fj] = "PAIR_AMBIGUOUS"

    for j in range(n_f):
        if not visited_f[j]:
            visited_f[j] = True
            f_state[j] = "FULL_ONLY"

    # Interleave unpaired F records at their physical full-stream anchor positions
    f_unpaired_after_c: dict[int, list[int]] = {}
    last_paired_c = -1
    for j in range(n_f):
        if j in paired_f_to_c:
            last_paired_c = max(last_paired_c, paired_f_to_c[j])
        else:
            f_unpaired_after_c.setdefault(last_paired_c, []).append(j)

    merged: list[_MergedCandidate] = []

    def _emit_unpaired_f(anchor_c: int) -> None:
        for fj in f_unpaired_after_c.get(anchor_c, ()):
            merged.append(
                _MergedCandidate(
                    stream_pos=len(merged),
                    pairing_state=f_state[fj],
                    carrier="INLINE_FULL",
                    primary_obj=f_lines[fj].obj,
                    compact_line=None,
                    full_line=f_lines[fj],
                )
            )

    _emit_unpaired_f(-1)
    for i, cl in enumerate(c_lines):
        st = c_state[i]
        if st == "PAIR_VERIFIED":
            fj = paired_c_to_f[i]
            fl = f_lines[fj]
            merged.append(
                _MergedCandidate(
                    stream_pos=len(merged),
                    pairing_state="PAIR_VERIFIED",
                    carrier="INLINE_FULL",
                    primary_obj=fl.obj,
                    compact_line=cl,
                    full_line=fl,
                    omitted_bytes=dict(edge_omitted.get((i, fj), {})),
                )
            )
        else:
            merged.append(
                _MergedCandidate(
                    stream_pos=len(merged),
                    pairing_state=st,
                    carrier="INLINE_COMPACT",
                    primary_obj=cl.obj,
                    compact_line=cl,
                    full_line=None,
                )
            )
        _emit_unpaired_f(i)

    return merged


def _extract_step_index(obj: dict[str, Any]) -> Optional[int]:
    val = obj.get("step_index")
    if val is None or isinstance(val, bool):
        return None
    try:
        return int(val)
    except (TypeError, ValueError):
        return None


def _pass2_reconstruct_branches(candidates: list[_MergedCandidate]) -> list[_MergedCandidate]:
    """Pass 2: Reconstruct epochs, inherited prefixes, superseded branches, and logical order."""
    epoch_id = 0
    active_path: dict[int, _MergedCandidate] = {}
    epoch_buckets: dict[int, list[_MergedCandidate]] = {0: []}

    for cand in candidates:
        step_idx = _extract_step_index(cand.primary_obj)
        is_determinate = (
            cand.pairing_state in ("PAIR_VERIFIED", "COMPACT_ONLY")
            and step_idx is not None
        )
        if not is_determinate:
            cand.epoch_id = epoch_id
            cand.branch_state = "UNDETERMINED"
            epoch_buckets.setdefault(epoch_id, []).append(cand)
            continue

        assert step_idx is not None
        if step_idx in active_path:
            # Rewind / retry at already-occupied step_index = k
            epoch_id += 1
            for prev_idx, prev_cand in list(active_path.items()):
                if prev_idx < step_idx:
                    prev_cand.branch_state = "INHERITED_PREFIX"
                else:
                    prev_cand.branch_state = "SUPERSEDED"
                    del active_path[prev_idx]

        cand.epoch_id = epoch_id
        cand.branch_state = "ACTIVE"
        active_path[step_idx] = cand
        epoch_buckets.setdefault(epoch_id, []).append(cand)

    ordered: list[_MergedCandidate] = []
    for ep in sorted(epoch_buckets.keys()):
        bucket = epoch_buckets[ep]
        bucket_sorted = sorted(
            bucket,
            key=lambda c: (
                _extract_step_index(c.primary_obj)
                if _extract_step_index(c.primary_obj) is not None
                else 10**9,
                0 if c.branch_state != "UNDETERMINED" else 1,
                c.stream_pos,
            ),
        )
        ordered.extend(bucket_sorted)

    return ordered


def _has_upstream_truncation(text: str) -> bool:
    if not text or "<truncated" not in text:
        return False
    return _UPSTREAM_TRUNC_RE.search(text) is not None


def _redact_structure(val: Any, field_key: Optional[str] = None) -> tuple[Any, int]:
    """Recursively scrub secrets and sensitive dict keys (e.g. `capability`, `api_key`)."""
    if isinstance(val, str):
        if (
            field_key is not None
            and field_key.lower() in _SENSITIVE_FIELD_KEYS
            and val.strip()
            and not val.startswith("[REDACTED")
            and not val.startswith("<SEALED_CAPABILITY")
        ):
            return "[REDACTED_SECRET]", 1
        return redact_secrets(val)
    if isinstance(val, list):
        out_list = []
        cnt = 0
        for item in val:
            r_item, n = _redact_structure(item, field_key=field_key)
            out_list.append(r_item)
            cnt += n
        return out_list, cnt
    if isinstance(val, dict):
        out_dict = {}
        cnt = 0
        for k, v in val.items():
            key_str = str(k) if k is not None else None
            r_v, n = _redact_structure(v, field_key=key_str)
            out_dict[k] = r_v
            cnt += n
        return out_dict, cnt
    return val, 0


def _locate_sys_generated_dir(compact_path: Path) -> Optional[Path]:
    resolved = Path(os.path.realpath(compact_path))
    for parent in resolved.parents:
        if parent.name == ".system_generated":
            return parent
    sibling = resolved.parent / ".system_generated"
    if sibling.is_dir():
        return Path(os.path.realpath(sibling))
    return None


def _is_inside_dir(candidate_real: Path, root_real: Path) -> bool:
    cand_norm = os.path.normcase(str(candidate_real))
    root_norm = os.path.normcase(str(root_real))
    if cand_norm == root_norm:
        return False
    prefix = root_norm if root_norm.endswith(os.sep) else root_norm + os.sep
    return cand_norm.startswith(prefix)


def _is_inside_sys_generated(candidate_path: Path, sys_gen_dir: Path) -> bool:
    try:
        cand_real = Path(os.path.realpath(candidate_path))
        root_real = Path(os.path.realpath(sys_gen_dir))
    except OSError:
        return False
    return _is_inside_dir(cand_real, root_real)


def _is_transcript_logs_file(real_target: Path, sys_gen_real: Path) -> bool:
    logs_dir = sys_gen_real / "logs"
    if _is_inside_dir(real_target, logs_dir):
        if real_target.suffix.lower() == ".jsonl":
            return True
    name_low = real_target.name.lower()
    return name_low.startswith("transcript") and name_low.endswith(".jsonl")


def _file_uri_to_path(uri: str) -> Optional[Path]:
    if not uri.lower().startswith("file://"):
        return None
    try:
        parsed = urlparse(uri)
        if parsed.scheme.lower() != "file":
            return None
        raw_path = unquote(parsed.path or "")
        if parsed.netloc and parsed.netloc.lower() != "localhost":
            raw_path = f"//{parsed.netloc}{raw_path}"
        elif os.name == "nt" and re.match(r"^/[A-Za-z]:", raw_path):
            raw_path = raw_path[1:]
        else:
            from urllib.request import url2pathname
            raw_path = url2pathname(raw_path)
        return Path(raw_path)
    except Exception:
        return None


def _path_to_file_uri(path: Path) -> str:
    posix = Path(os.path.realpath(path)).as_posix()
    if posix.startswith("/"):
        return f"file://{posix}"
    return f"file:///{posix}"


def _extract_file_uris_from_text(text: str) -> list[str]:
    if not text or "file:///" not in text.lower():
        return []
    found: list[str] = []
    for m in _FILE_URI_RE.finditer(text):
        raw_uri = m.group(0).rstrip(".,;:!?")
        if raw_uri:
            found.append(raw_uri)
    return found


def _stream_hash_and_tail_remaining(
    fh: Any, initial_buf: bytes, max_hash_bytes: int, tail_keep: int = 8192
) -> tuple[int, Optional[str], bytes]:
    total = len(initial_buf)
    hasher: Optional[Any] = hashlib.sha256() if total <= max_hash_bytes else None
    if hasher is not None and initial_buf:
        hasher.update(initial_buf)
    tail_buf = initial_buf[-tail_keep:] if tail_keep > 0 else b""
    while True:
        chunk = fh.read(65536)
        if not chunk:
            break
        total += len(chunk)
        if tail_keep > 0:
            if len(chunk) >= tail_keep:
                tail_buf = chunk[-tail_keep:]
            else:
                tail_buf = (tail_buf + chunk)[-tail_keep:]
        if hasher is not None:
            if total <= max_hash_bytes:
                hasher.update(chunk)
            else:
                hasher = None
    return total, (hasher.hexdigest() if hasher is not None else None), tail_buf


def _stream_hash_remaining(
    fh: Any, initial_buf: bytes, max_hash_bytes: int
) -> tuple[int, Optional[str]]:
    total, digest, _ = _stream_hash_and_tail_remaining(fh, initial_buf, max_hash_bytes, tail_keep=0)
    return total, digest


def _build_side_file_attachment(
    *,
    kind: str,
    uri: str,
    target_path: Path,
    sys_gen_dir: Optional[Path],
    side_file_max_bytes: int,
    mime_type: Optional[str] = None,
    ambiguity_note: Optional[str] = None,
) -> Optional[AttachmentRecord]:
    scrubbed_uri, uri_red_cnt = redact_secrets(uri)

    if sys_gen_dir is None or not _is_inside_sys_generated(target_path, sys_gen_dir):
        if kind == "media_uri":
            return AttachmentRecord(
                kind=kind,
                uri=scrubbed_uri,
                captured_text=None,
                byte_len=None,
                sha256=None,
                carrier="EXTERNAL_REF_ONLY",
                upstream_completeness="UNKNOWN",
                redaction="REDACTED" if uri_red_cnt > 0 else "UNMODIFIED",
                redaction_count=uri_red_cnt,
                ambiguity_note=ambiguity_note,
            )
        return None

    sys_gen_real = Path(os.path.realpath(sys_gen_dir))
    try:
        fh = open(target_path, "rb")
    except OSError:
        return AttachmentRecord(
            kind=kind,
            uri=scrubbed_uri,
            captured_text=None,
            byte_len=None,
            sha256=None,
            carrier="MISSING",
            upstream_completeness="UNKNOWN",
            redaction="REDACTED" if uri_red_cnt > 0 else "UNMODIFIED",
            redaction_count=uri_red_cnt,
            ambiguity_note=ambiguity_note,
        )

    with fh:
        try:
            fst = os.fstat(fh.fileno())
            real_after = Path(os.path.realpath(target_path))
            st_real = os.stat(real_after)
        except OSError:
            return AttachmentRecord(
                kind=kind,
                uri=scrubbed_uri,
                captured_text=None,
                byte_len=None,
                sha256=None,
                carrier="MISSING",
                upstream_completeness="UNKNOWN",
                redaction="REDACTED" if uri_red_cnt > 0 else "UNMODIFIED",
                redaction_count=uri_red_cnt,
                ambiguity_note=ambiguity_note,
            )

        # Bind opened descriptor inode/device to confined realpath and require regular file
        if (
            not stat.S_ISREG(fst.st_mode)
            or (fst.st_dev, fst.st_ino) != (st_real.st_dev, st_real.st_ino)
            or not _is_inside_dir(real_after, sys_gen_real)
        ):
            if kind == "media_uri":
                return AttachmentRecord(
                    kind=kind,
                    uri=scrubbed_uri,
                    captured_text=None,
                    byte_len=None,
                    sha256=None,
                    carrier="EXTERNAL_REF_ONLY",
                    upstream_completeness="UNKNOWN",
                    redaction="REDACTED" if uri_red_cnt > 0 else "UNMODIFIED",
                    redaction_count=uri_red_cnt,
                    ambiguity_note=ambiguity_note,
                )
            return None

        ext = real_after.suffix.lower()
        is_binary_hint = ext in _BINARY_EXTENSIONS or (
            mime_type is not None
            and not mime_type.startswith("text/")
            and "json" not in mime_type
            and "xml" not in mime_type
        )
        # Never inline raw `.system_generated/logs/*.jsonl` transcripts (prevents leaking unstripped `thinking`)
        is_transcript_log = _is_transcript_logs_file(real_after, sys_gen_real)

        if is_binary_hint or is_transcript_log or side_file_max_bytes <= 0:
            total_size, ext_sha = _stream_hash_remaining(
                fh, b"", _MAX_HASHABLE_EXTERNAL_BYTES
            )
            return AttachmentRecord(
                kind=kind,
                uri=scrubbed_uri,
                captured_text=None,
                byte_len=total_size,
                sha256=ext_sha,
                carrier="EXTERNAL_REF_ONLY",
                upstream_completeness="UNKNOWN",
                redaction="REDACTED" if uri_red_cnt > 0 else "UNMODIFIED",
                redaction_count=uri_red_cnt,
                ambiguity_note=ambiguity_note,
            )

        # Single bounded read (`side_file_max_bytes + 1`) from the verified descriptor
        bounded_buf = fh.read(side_file_max_bytes + 1)
        if len(bounded_buf) > side_file_max_bytes:
            total_size, ext_sha = _stream_hash_remaining(
                fh, bounded_buf, _MAX_HASHABLE_EXTERNAL_BYTES
            )
            return AttachmentRecord(
                kind=kind,
                uri=scrubbed_uri,
                captured_text=None,
                byte_len=total_size,
                sha256=ext_sha,
                carrier="EXTERNAL_REF_ONLY",
                upstream_completeness="UNKNOWN",
                redaction="REDACTED" if uri_red_cnt > 0 else "UNMODIFIED",
                redaction_count=uri_red_cnt,
                ambiguity_note=ambiguity_note,
            )

        raw_bytes = bounded_buf

    if b"\x00" in raw_bytes[:4096]:
        return AttachmentRecord(
            kind=kind,
            uri=scrubbed_uri,
            captured_text=None,
            byte_len=len(raw_bytes),
            sha256=hashlib.sha256(raw_bytes).hexdigest(),
            carrier="EXTERNAL_REF_ONLY",
            upstream_completeness="UNKNOWN",
            redaction="REDACTED" if uri_red_cnt > 0 else "UNMODIFIED",
            redaction_count=uri_red_cnt,
            ambiguity_note=ambiguity_note,
        )

    decoded = raw_bytes.decode("utf-8", errors="replace")
    completeness = "UPSTREAM_TRUNCATED" if _has_upstream_truncation(decoded) else "UNTRUNCATED"
    scrubbed_text, body_red_cnt = redact_secrets(decoded)
    total_red = uri_red_cnt + body_red_cnt
    digest = hashlib.sha256(scrubbed_text.encode("utf-8")).hexdigest()

    return AttachmentRecord(
        kind=kind,
        uri=scrubbed_uri,
        captured_text=scrubbed_text,
        byte_len=len(raw_bytes),
        sha256=digest,
        carrier="SIDE_FILE_CAPTURED",
        upstream_completeness=completeness,
        redaction="REDACTED" if total_red > 0 else "UNMODIFIED",
        redaction_count=total_red,
        ambiguity_note=ambiguity_note,
    )


def _content_matches_convention_output(
    raw_content: str, step_idx: int, side_head: str, side_tail: str
) -> bool:
    if not raw_content:
        return False
    norm_content = raw_content.replace("\r\n", "\n")
    if f"steps/{step_idx}/output.txt" in norm_content.replace("\\", "/"):
        return True

    norm_head = side_head.replace("\r\n", "\n").strip()
    norm_tail = side_tail.replace("\r\n", "\n").strip()
    if not norm_head and not norm_tail:
        return False

    if norm_tail and norm_content.strip().endswith(norm_tail):
        return True
    if norm_head and norm_head in norm_content:
        return True

    tail_lines = [ln.strip() for ln in norm_tail.splitlines() if ln.strip()]
    if tail_lines and len(tail_lines[-1]) >= 16 and tail_lines[-1] in norm_content:
        return True

    m_c = _CREATED_AT_LINE_RE.search(norm_content)
    m_s = _CREATED_AT_LINE_RE.search(side_head.replace("\r\n", "\n"))
    if m_c and m_s and m_c.group(1).strip() == m_s.group(1).strip():
        return True

    return False


def _open_convention_side_file_once(
    path: Path, sys_gen_real: Path, side_file_max_bytes: int, max_slice: int = 8192
) -> Optional[tuple[str, str, AttachmentRecord, str]]:
    """Open `steps/<k>/output.txt` once, returning `(head_txt, tail_txt, base_attachment, norm_path)`."""
    try:
        fh = open(path, "rb")
    except OSError:
        return None

    with fh:
        try:
            fst = os.fstat(fh.fileno())
            real_after = Path(os.path.realpath(path))
            st_real = os.stat(real_after)
        except OSError:
            return None

        if (
            not stat.S_ISREG(fst.st_mode)
            or (fst.st_dev, fst.st_ino) != (st_real.st_dev, st_real.st_ino)
            or not _is_inside_dir(real_after, sys_gen_real)
            or _is_transcript_logs_file(real_after, sys_gen_real)
        ):
            return None

        uri = _path_to_file_uri(real_after)
        scrubbed_uri, uri_red_cnt = redact_secrets(uri)
        norm_p = os.path.normcase(str(real_after))
        ext = real_after.suffix.lower()

        if ext in _BINARY_EXTENSIONS:
            return None

        read_limit = max(side_file_max_bytes, 0) + 1
        first_chunk = fh.read(max(read_limit, max_slice))
        if side_file_max_bytes <= 0 or len(first_chunk) > side_file_max_bytes:
            head_txt = first_chunk[:max_slice].decode("utf-8", errors="replace")
            total_size, ext_sha, tail_bytes = _stream_hash_and_tail_remaining(
                fh, first_chunk, _MAX_HASHABLE_EXTERNAL_BYTES, tail_keep=max_slice
            )
            tail_txt = tail_bytes.decode("utf-8", errors="replace")
            base_att = AttachmentRecord(
                kind="step_output_convention",
                uri=scrubbed_uri,
                captured_text=None,
                byte_len=total_size,
                sha256=ext_sha,
                carrier="EXTERNAL_REF_ONLY",
                upstream_completeness="UNKNOWN",
                redaction="REDACTED" if uri_red_cnt > 0 else "UNMODIFIED",
                redaction_count=uri_red_cnt,
            )
            return head_txt, tail_txt, base_att, norm_p

        raw_bytes = first_chunk

    if b"\x00" in raw_bytes[:4096]:
        return None

    decoded = raw_bytes.decode("utf-8", errors="replace")
    head_txt = decoded[:max_slice]
    tail_txt = decoded[-max_slice:] if len(decoded) > max_slice else decoded
    completeness = "UPSTREAM_TRUNCATED" if _has_upstream_truncation(decoded) else "UNTRUNCATED"
    scrubbed_text, body_red_cnt = redact_secrets(decoded)
    total_red = uri_red_cnt + body_red_cnt
    digest = hashlib.sha256(scrubbed_text.encode("utf-8")).hexdigest()
    base_att = AttachmentRecord(
        kind="step_output_convention",
        uri=scrubbed_uri,
        captured_text=scrubbed_text,
        byte_len=len(raw_bytes),
        sha256=digest,
        carrier="SIDE_FILE_CAPTURED",
        upstream_completeness=completeness,
        redaction="REDACTED" if total_red > 0 else "UNMODIFIED",
        redaction_count=total_red,
    )
    return head_txt, tail_txt, base_att, norm_p


def _preparation_rows(ordered: list[_MergedCandidate]):
    """Only materialize the evidence that prepared_state can consume.

    Pairing and branch reconstruction run first, on *all* original rows.
    Retain checkpoint boundaries and the same observation pool as the
    planner-call matcher, with original seq_no and step references intact.
    """
    remaining = 0
    for seq, cand in enumerate(ordered):
        if cand.branch_state not in ("ACTIVE", "INHERITED_PREFIX"):
            continue
        obj = cand.primary_obj
        kind = obj.get("type")
        calls = obj.get("tool_calls")
        boundary = obj.get("source") == "USER_EXPLICIT" or kind in (
            "USER_INPUT", "PLANNER_RESPONSE", "CHECKPOINT"
        )
        if boundary:
            remaining = 0
        observation = not boundary and kind not in (
            "CONVERSATION_HISTORY", "KNOWLEDGE_ARTIFACTS", "SYSTEM_MESSAGE"
        )
        if observation and remaining:
            remaining -= 1
        elif not boundary and not calls:
            continue
        if isinstance(calls, list):
            remaining = max(remaining, len(calls))
        yield seq, cand


def parse_session_logs(
    compact_path: Path,
    full_path: Optional[Path] = None,
    handoff_id: str = "hf_draft",
    include_thinking: bool = False,
    window_size: int = 8,
    side_file_max_bytes: int = 262144,
    *,
    verified_prefix: Optional[list[ArchivedRecord]] = None,
    capture_attachments: bool = True,
    preparation_only: bool = False,
) -> list[ArchivedRecord]:
    """Parse both host streams. Preparation subsets are never suitable for sealing."""
    if preparation_only and (capture_attachments or include_thinking or verified_prefix is not None):
        raise ValueError("A preparation must be an inline-only view of the current logs")
    compact_p = Path(compact_path)
    full_p = Path(full_path) if full_path is not None else None

    c_lines = _snapshot_jsonl_file(compact_p)
    f_lines: Optional[list[_PhysicalLine]] = None
    if full_p is not None and full_p.exists():
        f_lines = _snapshot_jsonl_file(full_p)

    merged = _pass1_pair_physical_streams(c_lines, f_lines, window_size=window_size)
    ordered = _pass2_reconstruct_branches(merged)

    sys_gen_dir = _locate_sys_generated_dir(compact_p) if capture_attachments else None

    # Pre-resolve convention `.system_generated/steps/<step_index>/output.txt` attribution via single open
    convention_assignments: dict[int, tuple[AttachmentRecord, str, Optional[str]]] = {}
    if sys_gen_dir is not None:
        sys_gen_real = Path(os.path.realpath(sys_gen_dir))
        steps_root = sys_gen_real / "steps"
        if steps_root.is_dir():
            by_step: dict[int, list[tuple[int, _MergedCandidate]]] = {}
            for seq_idx, cand in enumerate(ordered):
                s_idx = _extract_step_index(cand.primary_obj)
                if s_idx is not None:
                    by_step.setdefault(s_idx, []).append((seq_idx, cand))

            for s_idx, group in by_step.items():
                conv_file = steps_root / str(s_idx) / "output.txt"
                opened_conv = _open_convention_side_file_once(
                    conv_file, sys_gen_real, side_file_max_bytes
                )
                if opened_conv is None:
                    continue
                head_txt, tail_txt, base_att, conv_norm_p = opened_conv
                matched_seqs = [
                    seq_idx
                    for seq_idx, cand in group
                    if _content_matches_convention_output(
                        str(cand.primary_obj.get("content") or ""),
                        s_idx,
                        head_txt,
                        tail_txt,
                    )
                ]
                if len(matched_seqs) == 1:
                    convention_assignments[matched_seqs[0]] = (base_att, conv_norm_p, None)
                elif len(matched_seqs) > 1:
                    for seq_idx in matched_seqs:
                        convention_assignments[seq_idx] = (
                            base_att,
                            conv_norm_p,
                            SIDE_FILE_AMBIGUOUS,
                        )
                else:
                    non_running_tool_cands = [
                        seq_idx
                        for seq_idx, cand in group
                        if cand.primary_obj.get("source") != "USER_EXPLICIT"
                        and cand.primary_obj.get("type") not in ("USER_INPUT", "PLANNER_RESPONSE")
                        and cand.primary_obj.get("status") != "RUNNING"
                    ]
                    if len(non_running_tool_cands) > 1:
                        for seq_idx in non_running_tool_cands:
                            convention_assignments[seq_idx] = (
                                base_att,
                                conv_norm_p,
                                SIDE_FILE_AMBIGUOUS,
                            )

    records: list[ArchivedRecord] = []
    # Reuse only immutable, already scrubbed inline fields from a verified v4
    # archive. Re-pair and reconstruct branches even if a late full line arrives.
    # Side files can change independently and are always recaptured when sealing.
    cached = {(r.provenance.get("compact_sha256"), r.provenance.get("full_sha256"),
               r.pairing_state): r for r in (verified_prefix or ()) if not include_thinking}
    rows = _preparation_rows(ordered) if preparation_only else enumerate(ordered)
    for seq_no, cand in rows:
        obj = cand.primary_obj
        step_idx = _extract_step_index(obj)
        raw_content = str(obj.get("content") or "")
        raw_thinking = obj.get("thinking") if isinstance(obj.get("thinking"), str) else None
        canon_tcs = _canonicalize_tool_calls(obj.get("tool_calls"))

        # Determine inline upstream_completeness BEFORE redaction
        compact_trunc_fields = (
            cand.compact_line.obj.get("truncated_fields")
            if cand.compact_line is not None
            else None
        )
        inline_truncated = _has_upstream_truncation(raw_content)
        if include_thinking and raw_thinking and _has_upstream_truncation(raw_thinking):
            inline_truncated = True
        if cand.pairing_state in ("COMPACT_ONLY", "PAIR_AMBIGUOUS") and cand.carrier == "INLINE_COMPACT":
            if compact_trunc_fields:
                inline_truncated = True

        inline_completeness = "UPSTREAM_TRUNCATED" if inline_truncated else "UNTRUNCATED"

        cache_key = (cand.compact_line.line_sha256 if cand.compact_line else None,
                     cand.full_line.line_sha256 if cand.full_line else None,
                     cand.pairing_state)
        hit = cached.get(cache_key)
        if hit is not None and hit.redaction_count == 0:
            scrubbed_content, scrubbed_thinking = hit.content, None
            scrubbed_tcs, total_inline_red = hit.tool_calls, 0
        else:
            # Redact inline fields
            scrubbed_content, content_red_cnt = redact_secrets(raw_content)
            total_inline_red = content_red_cnt

            scrubbed_thinking: Optional[str] = None
            if include_thinking and raw_thinking is not None:
                scrubbed_thinking, think_red_cnt = redact_secrets(raw_thinking)
                total_inline_red += think_red_cnt

            scrubbed_tcs, tc_red_cnt = _redact_structure(canon_tcs)
            total_inline_red += tc_red_cnt

        # Collect side-file & media attachments (deduplicated per record by resolved path)
        attachments: list[AttachmentRecord] = []
        seen_resolved_paths: set[str] = set()

        if seq_no in convention_assignments:
            base_att, conv_norm_p, amb_note = convention_assignments[seq_no]
            seen_resolved_paths.add(conv_norm_p)
            attachments.append(
                AttachmentRecord(
                    kind=base_att.kind,
                    uri=base_att.uri,
                    captured_text=base_att.captured_text,
                    byte_len=base_att.byte_len,
                    sha256=base_att.sha256,
                    carrier=base_att.carrier,
                    upstream_completeness=base_att.upstream_completeness,
                    redaction=base_att.redaction,
                    redaction_count=base_att.redaction_count,
                    ambiguity_note=amb_note,
                )
            )

        for uri_str in (_extract_file_uris_from_text(raw_content) if capture_attachments else ()):
            resolved_target = _file_uri_to_path(uri_str)
            if resolved_target is None:
                continue
            if sys_gen_dir is None or not _is_inside_sys_generated(resolved_target, sys_gen_dir):
                continue
            norm_p = os.path.normcase(os.path.realpath(resolved_target))
            if norm_p in seen_resolved_paths:
                continue
            seen_resolved_paths.add(norm_p)
            exp_att = _build_side_file_attachment(
                kind="explicit_uri",
                uri=uri_str,
                target_path=resolved_target,
                sys_gen_dir=sys_gen_dir,
                side_file_max_bytes=side_file_max_bytes,
            )
            if exp_att is not None:
                attachments.append(exp_att)

        raw_media = obj.get("media") if capture_attachments else None
        if isinstance(raw_media, list):
            for m_item in raw_media:
                if not isinstance(m_item, dict):
                    continue
                m_uri = m_item.get("uri")
                if not isinstance(m_uri, str) or not m_uri:
                    continue
                m_mime = m_item.get("mime_type") if isinstance(m_item.get("mime_type"), str) else None
                m_path = _file_uri_to_path(m_uri)
                if m_path is not None and sys_gen_dir is not None and _is_inside_sys_generated(m_path, sys_gen_dir):
                    norm_p = os.path.normcase(os.path.realpath(m_path))
                    if norm_p in seen_resolved_paths:
                        continue
                    seen_resolved_paths.add(norm_p)
                    med_att = _build_side_file_attachment(
                        kind="media_uri",
                        uri=m_uri,
                        target_path=m_path,
                        sys_gen_dir=sys_gen_dir,
                        side_file_max_bytes=side_file_max_bytes,
                        mime_type=m_mime,
                    )
                    if med_att is not None:
                        attachments.append(med_att)
                else:
                    scrubbed_m_uri, m_red = redact_secrets(m_uri)
                    attachments.append(
                        AttachmentRecord(
                            kind="media_uri",
                            uri=scrubbed_m_uri,
                            captured_text=None,
                            byte_len=None,
                            sha256=None,
                            carrier="EXTERNAL_REF_ONLY",
                            upstream_completeness="UNKNOWN",
                            redaction="REDACTED" if m_red > 0 else "UNMODIFIED",
                            redaction_count=m_red,
                        )
                    )

        provenance: dict[str, Any] = {
            "status": str(obj.get("status") or ""),
            "compact_line": cand.compact_line.line_no if cand.compact_line is not None else None,
            "compact_index": cand.compact_line.index if cand.compact_line is not None else None,
            "compact_byte_offset": (
                cand.compact_line.byte_offset if cand.compact_line is not None else None
            ),
            "compact_sha256": (
                cand.compact_line.line_sha256 if cand.compact_line is not None else None
            ),
            "full_line": cand.full_line.line_no if cand.full_line is not None else None,
            "full_index": cand.full_line.index if cand.full_line is not None else None,
            "full_byte_offset": (
                cand.full_line.byte_offset if cand.full_line is not None else None
            ),
            "full_sha256": cand.full_line.line_sha256 if cand.full_line is not None else None,
            "truncated_fields": list(compact_trunc_fields) if isinstance(compact_trunc_fields, list) else [],
            "omitted_bytes": dict(cand.omitted_bytes),
        }
        if "error" in obj and obj["error"] is not None:
            err_txt, err_red = redact_secrets(str(obj["error"]))
            provenance["error"] = err_txt
            total_inline_red += err_red
        if "error_code" in obj and obj["error_code"] is not None:
            provenance["error_code"] = obj["error_code"]
        for corr_key in ("tool_call_id", "call_id", "id", "request_id"):
            if corr_key in obj and obj[corr_key] is not None:
                c_txt, c_red = redact_secrets(str(obj[corr_key]))
                provenance[corr_key] = c_txt
                total_inline_red += c_red
        if any(a.ambiguity_note == SIDE_FILE_AMBIGUOUS for a in attachments):
            provenance["side_file_status"] = SIDE_FILE_AMBIGUOUS

        def _tok(key: str) -> Optional[int]:
            v = obj.get(key)
            if v is None or isinstance(v, bool):
                return None
            return int(v)

        rec = ArchivedRecord(
            record_id=f"{handoff_id}_rec_{seq_no:04d}",
            seq_no=seq_no,
            step_index=step_idx,
            epoch_id=cand.epoch_id,
            branch_state=cand.branch_state,
            pairing_state=cand.pairing_state,
            source=str(obj.get("source") or ""),
            step_type=str(obj.get("type") or ""),
            created_at=str(obj.get("created_at") or ""),
            content=scrubbed_content,
            thinking=scrubbed_thinking,
            tool_calls=scrubbed_tcs,
            input_tokens=_tok("input_tokens"),
            cache_read_tokens=_tok("cache_read_tokens"),
            output_tokens=_tok("output_tokens"),
            carrier=cand.carrier,
            upstream_completeness=inline_completeness,
            redaction="REDACTED" if total_inline_red > 0 else "UNMODIFIED",
            redaction_count=total_inline_red,
            provenance=provenance,
            attachments=attachments,
        )
        records.append(rec)

    return records
