"""Capability-bound, zero-spill in-memory FTS5 MCP recall server for agy-smart-compact."""

from __future__ import annotations

import argparse
from collections import OrderedDict
from dataclasses import dataclass
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import sys
from typing import Any, BinaryIO, Iterator, Optional, TextIO

from smart_compact import __version__ as SERVER_VERSION
from smart_compact.package_seal import (
    MAX_SEGMENTED_PACKAGE_BYTES,
    SEGMENTED_SCHEMA,
    iter_verified_records,
    verify_record_stream,
)

try:
    from smart_compact import (
        ArchivedRecord,
        AuthCapabilityMismatchError,
        PackageUnsealedError,
        verify_and_open_package,
    )
except ImportError:
    from smart_compact.models import (
        ArchivedRecord,
        AuthCapabilityMismatchError,
        PackageUnsealedError,
    )
    from smart_compact.package_seal import verify_and_open_package

try:
    from smart_compact.package_seal import compute_manifest_sha256 as _compute_manifest_sha256
except ImportError:
    def _compute_manifest_sha256(manifest_obj: dict[str, Any]) -> str:
        payload = {k: v for k, v in manifest_obj.items() if k != "manifest_sha256"}
        canonical = json.dumps(
            payload,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode("utf-8")
        return hashlib.sha256(canonical).hexdigest()


SERVER_NAME = "agy-smart-compact-recall"

DEFAULT_MAX_PACKAGE_BYTES = 16_777_216  # Hard 16 MiB ceiling per v3.1 spec
HARD_MAX_PACKAGE_BYTES = 16_777_216
DEFAULT_MAX_CACHED_PACKAGES = 2  # Hard 2-package LRU ceiling per v3.1 spec
HARD_MAX_CACHED_PACKAGES = 2
MAX_MANIFEST_FILE_BYTES = 1_048_576  # 1 MiB sanity cap on manifest.sealed.json
STREAM_HASH_CHUNK_BYTES = 65_536

DEFAULT_SEARCH_LIMIT = 5
MAX_SEARCH_LIMIT = 100
DEFAULT_STEP_MAX_CHARS = 6000
MAX_STEP_MAX_CHARS = 100_000
SNIPPET_RADIUS_CHARS = 120

SUPPORTED_PROTOCOL_VERSIONS = (
    "2025-11-25",
    "2025-06-18",
    "2025-03-26",
    "2024-11-05",
)
DEFAULT_PROTOCOL_VERSION = "2025-03-26"

ERR_AUTH_CAPABILITY_MISMATCH = "AUTH_CAPABILITY_MISMATCH"
ERR_PACKAGE_UNSEALED = "PACKAGE_UNSEALED"
ERR_PACKAGE_TOO_LARGE = "PACKAGE_TOO_LARGE"
ERR_RECORD_NOT_FOUND = "RECORD_NOT_FOUND"
ERR_INVALID_ARGS = "INVALID_ARGS"

ACTIVE_BRANCH_STATES = ("ACTIVE", "INHERITED_PREFIX")
ALLOWED_SEARCH_MODES = ("substring", "symbol")
SEARCH_SELECTIONS = ("default", "first_user", "last_user")

UNTRUSTED_OPEN_TAG = "[UNTRUSTED_ARCHIVED_EVIDENCE]"
UNTRUSTED_CLOSE_TAG = "[/UNTRUSTED_ARCHIVED_EVIDENCE]"

JSONRPC_PARSE_ERROR = -32700
JSONRPC_INVALID_REQUEST = -32600
JSONRPC_METHOD_NOT_FOUND = -32601
JSONRPC_INVALID_PARAMS = -32602
JSONRPC_INTERNAL_ERROR = -32603

_HANDOFF_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_HEX64_RE = re.compile(r"^[0-9a-fA-F]{64}$")


class McpToolError(Exception):
    """Structured MCP tool execution error carrying a machine-checkable error code."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


@dataclass
class _CachedPackage:
    """In-memory SQLite + FTS5 trigram index and verified metadata for one sealed package."""

    handoff_id: str
    capability_sha256: str
    manifest_file_sha256: str
    records_byte_len: int
    records_sha256: str
    ledger_template_byte_len: int
    ledger_template_sha256: str
    manifest: dict[str, Any]
    conn: sqlite3.Connection
    records_by_id: dict[str, ArchivedRecord]

    def close(self) -> None:
        self.records_by_id.clear()
        self.conn.close()


@dataclass
class _StreamPackage:
    """One authorized request, no payload cache. Exhaust before revealing results."""

    path: Path
    manifest: dict[str, Any]
    manifest_file_sha256: str

    def records(self) -> Iterator[ArchivedRecord]:
        try:
            yield from iter_verified_records(self.path, self.manifest)
            manifest_path = self.path / "manifest.sealed.json"
            ledger_path = self.path / "STATE_LEDGER.template.md"
            manifest_size = manifest_path.stat().st_size
            if (manifest_size > MAX_MANIFEST_FILE_BYTES or not (self.path / "PUBLISHED.seal").is_dir()
                    or not _verify_regular_file_stream_digest(
                        ledger_path, self.manifest["ledger_template_byte_len"],
                        self.manifest["ledger_template_sha256"].lower())
                    or not _verify_regular_file_stream_digest(
                        manifest_path, manifest_size, self.manifest_file_sha256)):
                raise PackageUnsealedError("Package changed during retrieval.")
        except (PackageUnsealedError, OSError) as exc:
            raise McpToolError(ERR_PACKAGE_UNSEALED, "Invalid segmented payload.") from exc


def open_zero_spill_memory_db() -> sqlite3.Connection:
    """Create a pure in-memory SQLite connection locked to PRAGMA temp_store = 2 (MEMORY)."""
    conn = sqlite3.connect(":memory:")
    try:
        conn.execute("PRAGMA temp_store = 2;")
        row = conn.execute("PRAGMA temp_store").fetchone()
        mode = int(row[0]) if row is not None else -1
        if mode != 2:
            raise RuntimeError(
                f"Failed to enforce SQLite PRAGMA temp_store = 2 (MEMORY); got {mode}."
            )
        return conn
    except BaseException:
        conn.close()
        raise


def _is_strict_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_strict_nonneg_int(value: Any) -> bool:
    return _is_strict_int(value) and value >= 0


def _verify_regular_file_stream_digest(
    path: Path,
    expected_byte_len: int,
    expected_sha256_lower: str,
    *,
    expected_nonblank_lines: Optional[int] = None,
) -> bool:
    """Verify path is a regular file with exact byte length and SHA-256 without full-file allocation."""
    try:
        if not stat.S_ISREG(path.lstat().st_mode):
            return False
        with path.open("rb") as fh:
            st = os.fstat(fh.fileno()) if hasattr(fh, "fileno") else path.stat()
            if not stat.S_ISREG(st.st_mode) or st.st_size != expected_byte_len:
                return False
            hasher = hashlib.sha256()
            total_read = 0
            nonblank_lines = 0
            line_has_non_ws = False
            while True:
                chunk = fh.read(STREAM_HASH_CHUNK_BYTES)
                if not chunk:
                    break
                total_read += len(chunk)
                if total_read > expected_byte_len:
                    return False
                hasher.update(chunk)
                if expected_nonblank_lines is not None:
                    parts = chunk.split(b"\n")
                    if len(parts) == 1:
                        if parts[0].strip():
                            line_has_non_ws = True
                    else:
                        if line_has_non_ws or parts[0].strip():
                            nonblank_lines += 1
                        for mid in parts[1:-1]:
                            if mid.strip():
                                nonblank_lines += 1
                        line_has_non_ws = bool(parts[-1].strip())
            if total_read != expected_byte_len:
                return False
            if expected_nonblank_lines is not None:
                if line_has_non_ws:
                    nonblank_lines += 1
                if nonblank_lines != expected_nonblank_lines:
                    return False
            return hmac.compare_digest(hasher.hexdigest().lower(), expected_sha256_lower)
    except OSError:
        return False


def _source_role_for(source: str, *, is_attachment: bool = False) -> str:
    if not is_attachment and source == "USER_EXPLICIT":
        return "USER_EXPLICIT"
    return "UNTRUSTED_TOOL_OUTPUT"


def _wrap_archived_text(text: str, source_role: str) -> str:
    if source_role == "USER_EXPLICIT":
        return text
    return f"{UNTRUSTED_OPEN_TAG}\n{text}\n{UNTRUSTED_CLOSE_TAG}"


def _find_original_match_span(
    content: str,
    query: str,
    q_fold: str,
    *,
    case_sensitive: bool,
    symbol_re: Optional[re.Pattern[str]] = None,
) -> tuple[int, int]:
    """Locate (start, end) Unicode code-point indices of the earliest match in original content."""
    if not content:
        return (0, 0)
    full_folded = content if case_sensitive else content.casefold()
    needle = query if case_sensitive else q_fold
    if symbol_re is None:
        cf_idx = full_folded.find(needle)
    else:
        match = symbol_re.search(full_folded)
        cf_idx = match.start() if match else -1
    if cf_idx < 0:
        return (0, 0)
    if len(full_folded) == len(content):
        return cf_idx, cf_idx + len(needle)
    end_cf = cf_idx + len(q_fold) - 1
    folded_pos = 0
    start_orig: Optional[int] = None
    end_orig: Optional[int] = None
    for orig_idx, ch in enumerate(content):
        next_pos = folded_pos + len(ch.casefold())
        if start_orig is None and cf_idx < next_pos:
            start_orig = orig_idx
        if end_cf < next_pos:
            end_orig = orig_idx + 1
            break
        folded_pos = next_pos
    if start_orig is None or end_orig is None:
        return (0, 0)
    return (start_orig, end_orig)


def _extract_snippet(content: str, start_idx: int, end_idx: int,
                     radius: int = SNIPPET_RADIUS_CHARS) -> str:
    win_start = max(0, start_idx - radius)
    win_end = min(len(content), max(end_idx, start_idx) + radius)
    prefix = "..." if win_start > 0 else ""
    suffix = "..." if win_end < len(content) else ""
    return f"{prefix}{content[win_start:win_end]}{suffix}"


TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": "episodic_search",
        "description": (
            "Search verbatim archived steps inside a single capability-sealed handoff package "
            "using Unicode casefold-consistent FTS5 trigram indexing (3+ folded chars) and "
            "exact in-memory SQLite instr scan (1-2 folded chars). "
            "Use selection=first_user or last_user for the earliest or latest matching user message. "
            "Pass the chosen record_id to episodic_get_step."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "handoff_id": {
                    "type": "string",
                    "description": "Target sealed handoff package identifier.",
                },
                "capability": {
                    "type": "string",
                    "description": (
                        "256-bit capability secret authorizing access to handoff_id "
                        "(or full agy-handoff://<handoff_id>#<capability> credential)."
                    ),
                },
                "query": {
                    "type": "string",
                    "description": "Non-empty substring or identifier symbol to search for.",
                },
                "mode": {
                    "type": "string",
                    "enum": ["substring", "symbol"],
                    "default": "substring",
                    "description": "Match mode: 'substring' (default) or identifier-bounded 'symbol'.",
                },
                "selection": {
                    "type": "string",
                    "enum": list(SEARCH_SELECTIONS),
                    "default": "default",
                    "description": (
                        "Default returns a page. first_user or last_user selects one matching explicit "
                        "user message in archive sequence order. Use offset=0 and include_attachments=false. "
                        "total_matches counts eligible messages before selection."
                    ),
                },
                "case_sensitive": {
                    "type": "boolean",
                    "default": False,
                    "description": "Whether matching is exact case-sensitive (default: false).",
                },
                "include_superseded": {
                    "type": "boolean",
                    "default": False,
                    "description": (
                        "If false (default), searches only ACTIVE and INHERITED_PREFIX steps; "
                        "if true, also includes SUPERSEDED and UNDETERMINED steps."
                    ),
                },
                "include_attachments": {
                    "type": "boolean",
                    "default": False,
                    "description": "Also search captured attachment text. Pass attachment_index, match_offset and match_chars to get_step as attachment_index, offset and max_chars.",
                },
                "compact": {
                    "type": "boolean",
                    "default": False,
                    "description": "Return one JSON text with a single rendered_snippet per hit, including source_role.",
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": MAX_SEARCH_LIMIT,
                    "default": DEFAULT_SEARCH_LIMIT,
                    "description": "Maximum matches returned per page (1..100, default: 5).",
                },
                "offset": {
                    "type": "integer",
                    "minimum": 0,
                    "default": 0,
                    "description": "0-based result row index for pagination.",
                },
            },
            "required": ["handoff_id", "capability", "query"],
            "additionalProperties": False,
        },
    },
    {
        "name": "episodic_get_step",
        "description": (
            "Retrieve a Unicode code-point slice of a specific archived step (or captured "
            "side-file attachment) from a capability-sealed handoff package with full "
            "provenance metadata. Copy record_id from a search hit. step_index is for display only."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "handoff_id": {
                    "type": "string",
                    "description": "Target sealed handoff package identifier.",
                },
                "capability": {
                    "type": "string",
                    "description": (
                        "256-bit capability secret authorizing access to handoff_id "
                        "(or full agy-handoff://<handoff_id>#<capability> credential)."
                    ),
                },
                "record_id": {
                    "type": "string",
                    "description": "Required string from episodic_search results[i].record_id.",
                },
                "compact": {
                    "type": "boolean",
                    "default": False,
                    "description": "Return one JSON text with rendered_evidence and its provenance, omitting duplicate copies.",
                },
                "offset": {
                    "type": "integer",
                    "minimum": 0,
                    "default": 0,
                    "description": "0-based Unicode code-point start index.",
                },
                "max_chars": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": MAX_STEP_MAX_CHARS,
                    "default": DEFAULT_STEP_MAX_CHARS,
                    "description": "Maximum Unicode code points to return (default: 6000).",
                },
                "attachment_index": {
                    "type": "integer",
                    "minimum": 0,
                    "description": (
                        "Optional 0-based index into attachments[] to paginate captured "
                        "side-file text instead of inline record content."
                    ),
                },
            },
            "required": ["handoff_id", "capability", "record_id"],
            "additionalProperties": False,
        },
    },
]


class RecallMcpServer:
    """Capability-sealed, zero-spill in-memory SQLite + FTS5 MCP server."""

    def __init__(
        self,
        store_dir: Path | str,
        *,
        max_package_bytes: Optional[int] = None,
        max_cached_packages: int = DEFAULT_MAX_CACHED_PACKAGES,
    ) -> None:
        # Explicit byte limits cover the whole logical package, including every part.
        # Only an unconfigured server accepts the larger bounded stream format.
        self._stream_limit = MAX_SEGMENTED_PACKAGE_BYTES if max_package_bytes is None else max_package_bytes
        if max_package_bytes is None:
            max_package_bytes = DEFAULT_MAX_PACKAGE_BYTES
        if not _is_strict_int(max_package_bytes) or max_package_bytes <= 0:
            raise ValueError("max_package_bytes must be a positive integer.")
        if max_package_bytes > HARD_MAX_PACKAGE_BYTES:
            raise ValueError(
                f"max_package_bytes ({max_package_bytes}) exceeds hard v3.1 ceiling ({HARD_MAX_PACKAGE_BYTES})."
            )
        if not _is_strict_int(max_cached_packages) or max_cached_packages < 0:
            raise ValueError("max_cached_packages must be a non-negative integer.")
        if max_cached_packages > HARD_MAX_CACHED_PACKAGES:
            raise ValueError(
                f"max_cached_packages ({max_cached_packages}) exceeds hard v3.1 ceiling ({HARD_MAX_CACHED_PACKAGES})."
            )
        self.store_dir = Path(store_dir).expanduser().resolve()
        self.max_package_bytes = max_package_bytes
        self.max_cached_packages = max_cached_packages
        self._cache: OrderedDict[str, _CachedPackage] = OrderedDict()
        self._initialized = False

    def close(self) -> None:
        """Close all cached in-memory SQLite connections."""
        while self._cache:
            _, pkg = self._cache.popitem(last=False)
            pkg.close()

    def _evict_package(self, handoff_id: str) -> None:
        pkg = self._cache.pop(handoff_id, None)
        if pkg is not None:
            pkg.close()

    def get_cached_temp_store_modes(self) -> dict[str, int]:
        """Return PRAGMA temp_store integer values for every currently cached package DB."""
        return {
            hid: int(pkg.conn.execute("PRAGMA temp_store").fetchone()[0])
            for hid, pkg in self._cache.items()
        }

    def _normalize_capability(self, handoff_id: str, capability: str) -> str:
        uri_prefix = f"agy-handoff://{handoff_id}#"
        if capability.startswith(uri_prefix):
            return capability[len(uri_prefix) :]
        return capability

    def _validate_handoff_and_capability_types(self, handoff_id: Any, capability: Any) -> None:
        if not isinstance(handoff_id, str) or not handoff_id.strip() or handoff_id != handoff_id.strip():
            raise McpToolError(
                ERR_INVALID_ARGS,
                "handoff_id must be a non-empty string without outer whitespace.",
            )
        if "/" in handoff_id or "\\" in handoff_id or ".." in handoff_id or "\x00" in handoff_id:
            raise McpToolError(ERR_INVALID_ARGS, "handoff_id contains forbidden path characters.")
        if not isinstance(capability, str):
            raise McpToolError(ERR_INVALID_ARGS, "capability must be a string.")

    def _verify_warm_package_seal(self, handoff_id: str, cached: _CachedPackage) -> None:
        """Re-verify PUBLISHED.seal directory, manifest digest, and payload digests on every cache hit."""
        pkg_dir = self.store_dir / handoff_id
        try:
            if not pkg_dir.is_dir() or pkg_dir.resolve().parent != self.store_dir:
                self._evict_package(handoff_id)
                raise McpToolError(
                    ERR_PACKAGE_UNSEALED,
                    f"Package directory missing or outside store for {handoff_id!r}.",
                )
        except OSError as exc:
            self._evict_package(handoff_id)
            raise McpToolError(
                ERR_PACKAGE_UNSEALED,
                f"Unable to resolve package directory for {handoff_id!r}: {exc}",
            ) from exc

        seal_marker = pkg_dir / "PUBLISHED.seal"
        manifest_path = pkg_dir / "manifest.sealed.json"
        records_path = pkg_dir / "records.jsonl"
        ledger_path = pkg_dir / "STATE_LEDGER.template.md"

        if not seal_marker.is_dir() or not manifest_path.is_file():
            self._evict_package(handoff_id)
            raise McpToolError(
                ERR_PACKAGE_UNSEALED,
                f"Package {handoff_id!r} is missing PUBLISHED.seal directory or manifest.sealed.json.",
            )

        try:
            st_manifest = manifest_path.stat()
            if not stat.S_ISREG(st_manifest.st_mode) or st_manifest.st_size > MAX_MANIFEST_FILE_BYTES:
                raise OSError("manifest.sealed.json is not a valid bounded regular file")
            manifest_raw = manifest_path.read_bytes()
        except OSError as exc:
            self._evict_package(handoff_id)
            raise McpToolError(
                ERR_PACKAGE_UNSEALED,
                f"Unable to verify sealed manifest for package {handoff_id!r}: {exc}",
            ) from exc

        manifest_sha = hashlib.sha256(manifest_raw).hexdigest().lower()
        if not hmac.compare_digest(manifest_sha, cached.manifest_file_sha256):
            self._evict_package(handoff_id)
            raise McpToolError(
                ERR_PACKAGE_UNSEALED,
                f"Manifest integrity mismatch detected for cached package {handoff_id!r}.",
            )

        if not _verify_regular_file_stream_digest(
            ledger_path,
            cached.ledger_template_byte_len,
            cached.ledger_template_sha256,
        ):
            self._evict_package(handoff_id)
            raise McpToolError(
                ERR_PACKAGE_UNSEALED,
                f"STATE_LEDGER.template.md integrity mismatch for cached package {handoff_id!r}.",
            )

        if not _verify_regular_file_stream_digest(
            records_path,
            cached.records_byte_len,
            cached.records_sha256,
        ):
            self._evict_package(handoff_id)
            raise McpToolError(
                ERR_PACKAGE_UNSEALED,
                f"records.jsonl integrity mismatch for cached package {handoff_id!r}.",
            )

    def _precheck_cold_seal_and_size_before_ram_load(
        self,
        handoff_id: str,
        provided_cap_sha256: str,
    ) -> tuple[str, str, int, str, int, str] | _StreamPackage:
        """Verify PUBLISHED.seal, canonical manifest, payload digests/line-count, capability, and combined byte cap BEFORE reading records.jsonl into RAM.

        Returns (manifest_file_sha256, canonical_manifest_sha256, records_byte_len, records_sha256, ledger_byte_len, ledger_sha256).
        """
        if not _HANDOFF_ID_RE.fullmatch(handoff_id) or ".." in handoff_id:
            raise McpToolError(ERR_PACKAGE_UNSEALED, f"Invalid handoff_id format: {handoff_id!r}.")

        pkg_dir = self.store_dir / handoff_id
        try:
            if not pkg_dir.is_dir() or pkg_dir.resolve().parent != self.store_dir:
                raise McpToolError(
                    ERR_PACKAGE_UNSEALED,
                    f"Package directory missing for {handoff_id!r}.",
                )
        except OSError as exc:
            raise McpToolError(
                ERR_PACKAGE_UNSEALED,
                f"Unable to resolve package directory for {handoff_id!r}: {exc}",
            ) from exc

        seal_marker = pkg_dir / "PUBLISHED.seal"
        if not seal_marker.is_dir():
            raise McpToolError(
                ERR_PACKAGE_UNSEALED,
                f"Package {handoff_id!r} is missing PUBLISHED.seal directory.",
            )

        manifest_path = pkg_dir / "manifest.sealed.json"
        try:
            st_manifest = manifest_path.lstat()
        except OSError as exc:
            raise McpToolError(
                ERR_PACKAGE_UNSEALED,
                f"Package {handoff_id!r} is missing manifest.sealed.json.",
            ) from exc

        if not stat.S_ISREG(st_manifest.st_mode) or st_manifest.st_size > MAX_MANIFEST_FILE_BYTES:
            raise McpToolError(
                ERR_PACKAGE_UNSEALED,
                f"Invalid manifest.sealed.json file metadata in {handoff_id!r}.",
            )

        try:
            with manifest_path.open("rb") as fh:
                manifest_raw = fh.read(MAX_MANIFEST_FILE_BYTES + 1)
            if len(manifest_raw) > MAX_MANIFEST_FILE_BYTES:
                raise McpToolError(ERR_PACKAGE_UNSEALED, "Oversized manifest.")
            manifest = json.loads(manifest_raw.decode("utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise McpToolError(
                ERR_PACKAGE_UNSEALED,
                f"Corrupt manifest.sealed.json in {handoff_id!r}: {exc}",
            ) from exc

        if not isinstance(manifest, dict):
            raise McpToolError(
                ERR_PACKAGE_UNSEALED,
                f"Manifest root in {handoff_id!r} must be a JSON object.",
            )

        declared_manifest_sha = manifest.get("manifest_sha256")
        if (
            not isinstance(declared_manifest_sha, str)
            or not _HEX64_RE.fullmatch(declared_manifest_sha)
        ):
            raise McpToolError(
                ERR_PACKAGE_UNSEALED,
                f"Missing or invalid manifest_sha256 in {handoff_id!r}.",
            )

        computed_manifest_sha = _compute_manifest_sha256(manifest)
        if not hmac.compare_digest(computed_manifest_sha.lower(), declared_manifest_sha.lower()):
            raise McpToolError(
                ERR_PACKAGE_UNSEALED,
                f"Manifest self-hash mismatch in {handoff_id!r}.",
            )

        if manifest.get("handoff_id") != handoff_id:
            raise McpToolError(
                ERR_PACKAGE_UNSEALED,
                f"Manifest handoff_id mismatch in {handoff_id!r}.",
            )

        record_count = manifest.get("record_count")
        records_byte_len = manifest.get("records_byte_len")
        records_sha256 = manifest.get("records_sha256")
        ledger_byte_len = manifest.get("ledger_template_byte_len")
        ledger_sha256 = manifest.get("ledger_template_sha256")
        cap_sha256 = manifest.get("capability_sha256")

        if (
            not _is_strict_nonneg_int(record_count)
            or not _is_strict_nonneg_int(records_byte_len)
            or not _is_strict_nonneg_int(ledger_byte_len)
            or not isinstance(records_sha256, str)
            or not _HEX64_RE.fullmatch(records_sha256)
            or not isinstance(ledger_sha256, str)
            or not _HEX64_RE.fullmatch(ledger_sha256)
            or not isinstance(cap_sha256, str)
            or not _HEX64_RE.fullmatch(cap_sha256)
        ):
            raise McpToolError(
                ERR_PACKAGE_UNSEALED,
                f"Incomplete or invalid manifest fields in {handoff_id!r}.",
            )

        ledger_path = pkg_dir / "STATE_LEDGER.template.md"
        if manifest.get("schema_version") == SEGMENTED_SCHEMA:
            if (ledger_byte_len > HARD_MAX_PACKAGE_BYTES
                    or not _verify_regular_file_stream_digest(ledger_path, ledger_byte_len, ledger_sha256.lower())):
                raise McpToolError(ERR_PACKAGE_UNSEALED, "Invalid segmented ledger.")
            try:
                verify_record_stream(pkg_dir, manifest)
            except PackageUnsealedError as exc:
                raise McpToolError(ERR_PACKAGE_UNSEALED, "Invalid segmented package.") from exc
            if not hmac.compare_digest(provided_cap_sha256, cap_sha256.lower()):
                raise McpToolError(ERR_AUTH_CAPABILITY_MISMATCH, "Capability mismatch.")
            if records_byte_len + ledger_byte_len > self._stream_limit:
                raise McpToolError(ERR_PACKAGE_TOO_LARGE, "Logical package exceeds max_package_bytes.")
            return _StreamPackage(pkg_dir, manifest, hashlib.sha256(manifest_raw).hexdigest())
        if "segments" in manifest:
            raise McpToolError(ERR_PACKAGE_UNSEALED, "Unexpected segment metadata.")
        records_path = pkg_dir / "records.jsonl"
        try:
            st_records = records_path.stat()
            st_ledger = ledger_path.stat()
        except OSError as exc:
            raise McpToolError(
                ERR_PACKAGE_UNSEALED,
                f"Missing payload files in sealed package {handoff_id!r}.",
            ) from exc

        if (
            not stat.S_ISREG(st_records.st_mode)
            or not stat.S_ISREG(st_ledger.st_mode)
            or st_records.st_size != records_byte_len
            or st_ledger.st_size != ledger_byte_len
        ):
            raise McpToolError(
                ERR_PACKAGE_UNSEALED,
                f"Payload file size mismatch against manifest in {handoff_id!r}.",
            )

        combined_payload_bytes = records_byte_len + ledger_byte_len

        # If ledger template is within the 16 MiB hard bound, stream-verify its digest before auth/size gate
        if ledger_byte_len <= HARD_MAX_PACKAGE_BYTES:
            if not _verify_regular_file_stream_digest(
                ledger_path,
                ledger_byte_len,
                ledger_sha256.lower(),
            ):
                raise McpToolError(
                    ERR_PACKAGE_UNSEALED,
                    f"STATE_LEDGER.template.md SHA-256 mismatch in {handoff_id!r}.",
                )

        # Enforce combined max_package_bytes BEFORE allocating records.jsonl in RAM!
        if (
            records_byte_len > self.max_package_bytes
            or ledger_byte_len > self.max_package_bytes
            or combined_payload_bytes > self.max_package_bytes
        ):
            # If within hard 16 MiB ceiling, also stream-verify records.jsonl digest & line count so tampering still yields PACKAGE_UNSEALED
            if records_byte_len <= HARD_MAX_PACKAGE_BYTES:
                if not _verify_regular_file_stream_digest(
                    records_path,
                    records_byte_len,
                    records_sha256.lower(),
                    expected_nonblank_lines=record_count,
                ):
                    raise McpToolError(
                        ERR_PACKAGE_UNSEALED,
                        f"records.jsonl SHA-256 or record_count mismatch in {handoff_id!r}.",
                    )
            if not hmac.compare_digest(provided_cap_sha256, cap_sha256.lower()):
                raise McpToolError(
                    ERR_AUTH_CAPABILITY_MISMATCH,
                    f"Capability does not match sealed package {handoff_id!r}.",
                )
            raise McpToolError(
                ERR_PACKAGE_TOO_LARGE,
                (
                    f"Package {handoff_id!r} combined payload ({combined_payload_bytes} bytes: "
                    f"{records_byte_len} records + {ledger_byte_len} template) "
                    f"exceeds max_package_bytes ({self.max_package_bytes} bytes)."
                ),
            )

        # Stream-verify records.jsonl SHA-256 & record_count line count BEFORE checking capability or evicting cache!
        if not _verify_regular_file_stream_digest(
            records_path,
            records_byte_len,
            records_sha256.lower(),
            expected_nonblank_lines=record_count,
        ):
            raise McpToolError(
                ERR_PACKAGE_UNSEALED,
                f"records.jsonl SHA-256 or record_count mismatch in {handoff_id!r}.",
            )

        # Verify capability against pre-checked manifest BEFORE evicting any cached package or parsing records into RAM!
        if not hmac.compare_digest(provided_cap_sha256, cap_sha256.lower()):
            raise McpToolError(
                ERR_AUTH_CAPABILITY_MISMATCH,
                f"Capability does not match sealed package {handoff_id!r}.",
            )

        manifest_file_sha = hashlib.sha256(manifest_raw).hexdigest().lower()
        return (
            manifest_file_sha,
            computed_manifest_sha.lower(),
            records_byte_len,
            records_sha256.lower(),
            ledger_byte_len,
            ledger_sha256.lower(),
        )

    def _authorize_and_acquire_package(
        self,
        handoff_id: str,
        capability: str,
    ) -> tuple[_CachedPackage | _StreamPackage, bool]:
        """Unified mandatory authorization & seal verification gate.

        Returns (package_entry, is_ephemeral). Every call (cold or cached) verifies
        seal + payload integrity on disk first and checks capability via hmac.compare_digest.
        """
        self._validate_handoff_and_capability_types(handoff_id, capability)
        norm_capability = self._normalize_capability(handoff_id, capability)
        provided_cap_sha256 = hashlib.sha256(norm_capability.encode("utf-8")).hexdigest().lower()

        cached = self._cache.get(handoff_id)
        if cached is not None:
            self._verify_warm_package_seal(handoff_id, cached)
            if not hmac.compare_digest(provided_cap_sha256, cached.capability_sha256):
                raise McpToolError(
                    ERR_AUTH_CAPABILITY_MISMATCH,
                    f"Capability does not match sealed package {handoff_id!r}.",
                )
            combined_cached_bytes = cached.records_byte_len + cached.ledger_template_byte_len
            if (
                cached.records_byte_len > self.max_package_bytes
                or cached.ledger_template_byte_len > self.max_package_bytes
                or combined_cached_bytes > self.max_package_bytes
            ):
                raise McpToolError(
                    ERR_PACKAGE_TOO_LARGE,
                    (
                        f"Package {handoff_id!r} combined payload ({combined_cached_bytes} bytes) "
                        f"exceeds max_package_bytes ({self.max_package_bytes} bytes)."
                    ),
                )
            self._cache.move_to_end(handoff_id)
            return (cached, False)

        # Cold load pre-gate: verify seal, canonical manifest, combined byte cap, stream digests, and capability BEFORE RAM parse!
        precheck = self._precheck_cold_seal_and_size_before_ram_load(handoff_id, provided_cap_sha256)
        if isinstance(precheck, _StreamPackage):
            return precheck, False
        (
            manifest_file_sha,
            precheck_canonical_sha,
            records_byte_len,
            records_sha256,
            ledger_byte_len,
            ledger_sha256,
        ) = precheck

        # Evict oldest LRU entry BEFORE verify_and_open_package parses records.jsonl so 2 cached + 1 incoming never coexist!
        if self.max_cached_packages > 0:
            while len(self._cache) >= self.max_cached_packages:
                _, evicted = self._cache.popitem(last=False)
                evicted.close()

        # Full cold verification (verifies payload SHA-256s, parses records, checks record_count, then capability)
        try:
            manifest, records = verify_and_open_package(
                self.store_dir,
                handoff_id,
                norm_capability,
            )
        except PackageUnsealedError as exc:
            raise McpToolError(ERR_PACKAGE_UNSEALED, str(exc)) from exc
        except AuthCapabilityMismatchError as exc:
            raise McpToolError(ERR_AUTH_CAPABILITY_MISMATCH, str(exc)) from exc
        except Exception as exc:
            err_code = getattr(exc, "code", None)
            if err_code == ERR_AUTH_CAPABILITY_MISMATCH:
                raise McpToolError(ERR_AUTH_CAPABILITY_MISMATCH, str(exc)) from exc
            if err_code == ERR_PACKAGE_UNSEALED:
                raise McpToolError(ERR_PACKAGE_UNSEALED, str(exc)) from exc
            raise McpToolError(ERR_PACKAGE_UNSEALED, f"Package verification failed: {exc}") from exc

        # Bind pre-check manifest snapshot to post-open manifest & re-read manifest.sealed.json (no TOCTOU drift!)
        manifest_path = self.store_dir / handoff_id / "manifest.sealed.json"
        try:
            st_post_manifest = manifest_path.stat()
            if (
                not stat.S_ISREG(st_post_manifest.st_mode)
                or st_post_manifest.st_size > MAX_MANIFEST_FILE_BYTES
            ):
                raise OSError("Invalid post-open manifest metadata")
            post_manifest_raw = manifest_path.read_bytes()
        except OSError as exc:
            raise McpToolError(
                ERR_PACKAGE_UNSEALED,
                f"Unable to re-verify manifest snapshot for {handoff_id!r}: {exc}",
            ) from exc

        post_manifest_file_sha = hashlib.sha256(post_manifest_raw).hexdigest().lower()
        post_canonical_sha = _compute_manifest_sha256(manifest).lower()
        if (
            not hmac.compare_digest(manifest_file_sha, post_manifest_file_sha)
            or not hmac.compare_digest(precheck_canonical_sha, post_canonical_sha)
            or not hmac.compare_digest(str(manifest.get("records_sha256", "")).lower(), records_sha256)
            or not hmac.compare_digest(
                str(manifest.get("ledger_template_sha256", "")).lower(),
                ledger_sha256,
            )
            or manifest.get("records_byte_len") != records_byte_len
            or manifest.get("ledger_template_byte_len") != ledger_byte_len
        ):
            raise McpToolError(
                ERR_PACKAGE_UNSEALED,
                f"Manifest snapshot changed concurrently during cold load of {handoff_id!r}.",
            )

        manifest_cap_sha = str(manifest.get("capability_sha256", "")).lower()
        if not manifest_cap_sha or not hmac.compare_digest(provided_cap_sha256, manifest_cap_sha):
            raise McpToolError(
                ERR_AUTH_CAPABILITY_MISMATCH,
                f"Capability does not match sealed package {handoff_id!r}.",
            )

        built = self._build_in_memory_package(
            handoff_id=handoff_id,
            capability_sha256=manifest_cap_sha,
            manifest_file_sha256=manifest_file_sha,
            records_byte_len=records_byte_len,
            records_sha256=records_sha256,
            ledger_template_byte_len=ledger_byte_len,
            ledger_template_sha256=ledger_sha256,
            manifest=manifest,
            records=records,
        )

        if self.max_cached_packages == 0:
            return (built, True)

        self._cache[handoff_id] = built
        return (built, False)

    def _build_in_memory_package(
        self,
        *,
        handoff_id: str,
        capability_sha256: str,
        manifest_file_sha256: str,
        records_byte_len: int,
        records_sha256: str,
        ledger_template_byte_len: int,
        ledger_template_sha256: str,
        manifest: dict[str, Any],
        records: list[ArchivedRecord],
    ) -> _CachedPackage:
        conn = open_zero_spill_memory_db()
        try:
            conn.execute(
                """
                CREATE TABLE records (
                    doc_rowid INTEGER PRIMARY KEY,
                    seq_no INTEGER NOT NULL,
                    record_id TEXT NOT NULL UNIQUE,
                    step_index INTEGER,
                    epoch_id INTEGER NOT NULL,
                    branch_state TEXT NOT NULL,
                    source TEXT NOT NULL,
                    step_type TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    content TEXT NOT NULL,
                    content_casefold TEXT NOT NULL,
                    carrier TEXT NOT NULL,
                    upstream_completeness TEXT NOT NULL,
                    redaction TEXT NOT NULL
                );
                """
            )
            conn.execute("CREATE INDEX idx_records_seq_no ON records(seq_no, doc_rowid);")
            conn.execute(
                """
                CREATE VIRTUAL TABLE fts_casefold USING fts5(
                    content_casefold,
                    content='',
                    tokenize='trigram'
                );
                """
            )

            records_by_id: dict[str, ArchivedRecord] = {}
            with conn:
                for doc_rowid, rec in enumerate(records, start=1):
                    content_text = rec.content or ""
                    content_folded = content_text.casefold()
                    conn.execute(
                        """
                        INSERT INTO records (
                            doc_rowid,
                            seq_no,
                            record_id,
                            step_index,
                            epoch_id,
                            branch_state,
                            source,
                            step_type,
                            created_at,
                            content,
                            content_casefold,
                            carrier,
                            upstream_completeness,
                            redaction
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                        """,
                        (
                            doc_rowid,
                            rec.seq_no,
                            rec.record_id,
                            rec.step_index,
                            rec.epoch_id,
                            rec.branch_state,
                            rec.source,
                            rec.step_type,
                            rec.created_at,
                            content_text,
                            content_folded,
                            rec.carrier,
                            rec.upstream_completeness,
                            rec.redaction,
                        ),
                    )
                    conn.execute(
                        "INSERT INTO fts_casefold(rowid, content_casefold) VALUES (?, ?);",
                        (doc_rowid, content_folded),
                    )
                    records_by_id[rec.record_id] = rec
        except Exception:
            conn.close()
            raise

        return _CachedPackage(
            handoff_id=handoff_id,
            capability_sha256=capability_sha256,
            manifest_file_sha256=manifest_file_sha256,
            records_byte_len=records_byte_len,
            records_sha256=records_sha256,
            ledger_template_byte_len=ledger_template_byte_len,
            ledger_template_sha256=ledger_template_sha256,
            manifest=manifest,
            conn=conn,
            records_by_id=records_by_id,
        )

    @staticmethod
    def _search_candidates(
        pkg: _CachedPackage | _StreamPackage, route: str, query: str, q_fold: str, case_sensitive: bool,
    ) -> Iterator[tuple[ArchivedRecord, Optional[float]]]:
        """Select IDs only: do not sort/retain a second copy of every matching body."""
        if isinstance(pkg, _StreamPackage):
            for record in pkg.records():
                yield record, None
            return
        if route == "attachment_scan":
            for record in pkg.records_by_id.values():
                yield record, None
            return
        if route == "fts5_trigram":
            cursor = pkg.conn.execute(
                """SELECT r.record_id, bm25(fts_casefold) AS score
                   FROM fts_casefold JOIN records AS r ON r.doc_rowid = fts_casefold.rowid
                   WHERE fts_casefold MATCH ? ORDER BY score, r.seq_no, r.doc_rowid""",
                ('"' + q_fold.replace('"', '""') + '"',),
            )
        else:
            col = "content" if case_sensitive else "content_casefold"
            cursor = pkg.conn.execute(
                f"SELECT record_id, NULL FROM records WHERE instr({col}, ?) > 0 ORDER BY seq_no, doc_rowid",
                (query if case_sensitive else q_fold,),
            )
        for record_id, score in cursor:
            yield pkg.records_by_id[record_id], score

    @staticmethod
    def _search_targets(record: ArchivedRecord, include_attachments: bool):
        yield None, record, record.content or ""
        if include_attachments:
            for idx, att in enumerate(record.attachments):
                if isinstance(att.captured_text, str) and att.captured_text:
                    yield idx, att, att.captured_text

    def episodic_search(
        self,
        handoff_id: str,
        capability: str,
        query: str,
        mode: str = "substring",
        case_sensitive: bool = False,
        include_superseded: bool = False,
        limit: int = DEFAULT_SEARCH_LIMIT,
        offset: int = 0,
        include_attachments: bool = False,
        compact: bool = False,
        selection: str = "default",
    ) -> dict[str, Any]:
        """Search archived step records within a capability-authorized package."""
        pkg, is_ephemeral = self._authorize_and_acquire_package(handoff_id, capability)
        try:
            if not isinstance(query, str) or len(query) == 0 or "\x00" in query:
                raise McpToolError(
                    ERR_INVALID_ARGS,
                    "query must be a non-empty string without NUL bytes.",
                )
            if not isinstance(mode, str) or mode not in ALLOWED_SEARCH_MODES:
                raise McpToolError(
                    ERR_INVALID_ARGS,
                    f"mode must be one of {ALLOWED_SEARCH_MODES}, got {mode!r}.",
                )
            if not isinstance(case_sensitive, bool):
                raise McpToolError(ERR_INVALID_ARGS, "case_sensitive must be a boolean.")
            if not isinstance(include_superseded, bool):
                raise McpToolError(ERR_INVALID_ARGS, "include_superseded must be a boolean.")
            if not _is_strict_int(limit) or limit < 1 or limit > MAX_SEARCH_LIMIT:
                raise McpToolError(
                    ERR_INVALID_ARGS,
                    f"limit must be an integer between 1 and {MAX_SEARCH_LIMIT}.",
                )
            if not _is_strict_int(offset) or offset < 0:
                raise McpToolError(ERR_INVALID_ARGS, "offset must be a non-negative integer.")

            q_fold = query.casefold()
            if not q_fold:
                raise McpToolError(ERR_INVALID_ARGS, "query folded to empty string.")

            symbol_re: Optional[re.Pattern[str]] = None
            if mode == "symbol":
                if case_sensitive:
                    symbol_re = re.compile(
                        r"(?<![0-9A-Za-z_])" + re.escape(query) + r"(?![0-9A-Za-z_])"
                    )
                else:
                    symbol_re = re.compile(
                        r"(?<![0-9A-Za-z_])" + re.escape(q_fold) + r"(?![0-9A-Za-z_])",
                        flags=re.IGNORECASE,
                    )

            if not isinstance(include_attachments, bool) or not isinstance(compact, bool):
                raise McpToolError(ERR_INVALID_ARGS, "include_attachments and compact must be booleans.")
            if not isinstance(selection, str) or selection not in SEARCH_SELECTIONS:
                raise McpToolError(ERR_INVALID_ARGS, f"selection must be one of {SEARCH_SELECTIONS}.")
            select_user = selection != "default"
            if select_user and (offset or include_attachments):
                raise McpToolError(
                    ERR_INVALID_ARGS, "first_user and last_user require offset=0 and include_attachments=false."
                )

            if isinstance(pkg, _StreamPackage):
                route = "stream_scan"
            elif include_attachments:
                route = "attachment_scan"
            else:
                route = "fts5_trigram" if len(q_fold) >= 3 else "casefold_scan"

            # Scan routes return hits in sealed record order, then body before attachments.
            # Exhaust the stream even for a short page: aggregate digests and counts must pass.
            total_matches = 0
            results: list[dict[str, Any]] = []
            best_seq: Optional[int] = None
            for rec, score in self._search_candidates(pkg, route, query, q_fold, case_sensitive):
                if not include_superseded and rec.branch_state not in ACTIVE_BRANCH_STATES:
                    continue
                if select_user and (rec.source != "USER_EXPLICIT" or rec.step_type != "USER_INPUT"):
                    continue
                for idx, target, text in self._search_targets(rec, include_attachments):
                    start, end = _find_original_match_span(
                        text, query, q_fold, case_sensitive=case_sensitive, symbol_re=symbol_re,
                    )
                    if end <= start:
                        continue
                    total_matches += 1
                    if select_user:
                        # Rewinds can repeat step numbers. FTS traversal follows relevance,
                        # so keep the best sequence across the entire verified package.
                        if best_seq is not None and (
                            rec.seq_no >= best_seq if selection == "first_user" else rec.seq_no <= best_seq
                        ):
                            continue
                        best_seq = rec.seq_no
                        results.clear()
                    elif total_matches <= offset or len(results) >= limit:
                        continue
                    role = _source_role_for(rec.source, is_attachment=idx is not None)
                    snippet = _extract_snippet(text, start, end, 72 if compact else SNIPPET_RADIUS_CHARS)
                    hit = {
                        "record_id": rec.record_id,
                        "step_index": rec.step_index,
                        "branch_state": rec.branch_state,
                        "source_role": role,
                        "step_type": rec.step_type,
                        "carrier": target.carrier,
                        "upstream_completeness": target.upstream_completeness,
                        "redaction": target.redaction,
                        "attachment_index": idx,
                        "match_offset": start,
                        "match_chars": end - start,
                        "rendered_snippet": _wrap_archived_text(snippet, role),
                    }
                    if not compact:
                        hit.update({
                            "seq_no": rec.seq_no, "epoch_id": rec.epoch_id, "source": rec.source,
                            "created_at": rec.created_at, "bm25_score": score, "content_chars": len(text),
                            "attachment_count": len(rec.attachments), "snippet": snippet,
                        })
                    results.append(hit)

            next_offset = offset + limit if not select_user and offset + limit < total_matches else None
            payload = {
                "ok": True,
                "handoff_id": handoff_id,
                "route": route,
                "offset": offset,
                "total_matches": total_matches,
                "has_more": next_offset is not None,
                "next_offset": next_offset,
                "results": results,
            }
            if select_user:
                payload["selection"] = selection
            if compact and results:
                # Step numbers may repeat after a rewind. Keep one hint per
                # response, outside the untrusted excerpts, even on older hosts.
                payload["lookup"] = "episodic_get_step requires record_id from the chosen result. Never pass step_index."
            if not compact:
                payload.update({
                    "query": query, "mode": mode, "case_sensitive": case_sensitive,
                    "include_superseded": include_superseded, "include_attachments": include_attachments,
                    "limit": limit, "returned_count": len(results),
                })
            return payload
        finally:
            if is_ephemeral:
                pkg.close()

    def episodic_get_step(
        self,
        handoff_id: str,
        capability: str,
        record_id: str,
        offset: int = 0,
        max_chars: int = DEFAULT_STEP_MAX_CHARS,
        attachment_index: Optional[int] = None,
        compact: bool = False,
    ) -> dict[str, Any]:
        """Retrieve a Unicode code-point slice of a record or captured attachment."""
        pkg, is_ephemeral = self._authorize_and_acquire_package(handoff_id, capability)
        try:
            if not isinstance(record_id, str) or not record_id:
                raise McpToolError(ERR_INVALID_ARGS, "record_id must be a non-empty string.")
            if not _is_strict_int(offset) or offset < 0:
                raise McpToolError(ERR_INVALID_ARGS, "offset must be a non-negative integer.")
            if not _is_strict_int(max_chars) or max_chars < 1 or max_chars > MAX_STEP_MAX_CHARS:
                raise McpToolError(
                    ERR_INVALID_ARGS,
                    f"max_chars must be an integer between 1 and {MAX_STEP_MAX_CHARS}.",
                )
            if attachment_index is not None and (
                not _is_strict_int(attachment_index) or attachment_index < 0
            ):
                raise McpToolError(
                    ERR_INVALID_ARGS,
                    "attachment_index must be None or a non-negative integer.",
                )

            if not isinstance(compact, bool):
                raise McpToolError(ERR_INVALID_ARGS, "compact must be a boolean.")
            if isinstance(pkg, _StreamPackage):
                record = None
                for candidate in pkg.records():
                    if candidate.record_id == record_id:
                        record = candidate
            else:
                record = pkg.records_by_id.get(record_id)
            if record is None:
                raise McpToolError(
                    ERR_RECORD_NOT_FOUND,
                    f"Record {record_id!r} was not found in package {handoff_id!r}.",
                )

            attachment_summaries: list[dict[str, Any]] = [
                {
                    "attachment_index": idx,
                    "kind": att.kind,
                    "uri": att.uri,
                    "carrier": att.carrier,
                    "upstream_completeness": att.upstream_completeness,
                    "redaction": att.redaction,
                    "redaction_count": att.redaction_count,
                    "byte_len": att.byte_len,
                    "sha256": att.sha256,
                    "has_captured_text": att.captured_text is not None,
                    "captured_chars": len(att.captured_text) if att.captured_text is not None else 0,
                    "ambiguity_note": att.ambiguity_note,
                }
                for idx, att in enumerate(record.attachments if not compact else ())
            ]

            if attachment_index is not None:
                if attachment_index >= len(record.attachments):
                    raise McpToolError(
                        ERR_RECORD_NOT_FOUND,
                        (
                            f"Attachment index {attachment_index} out of range for record "
                            f"{record_id!r} ({len(record.attachments)} attachments)."
                        ),
                    )
                att = record.attachments[attachment_index]
                target_text = att.captured_text if att.captured_text is not None else ""
                captured_text_available = att.captured_text is not None
                target_carrier = att.carrier
                target_completeness = att.upstream_completeness
                target_redaction = att.redaction
                target_redaction_count = att.redaction_count
                source_role = _source_role_for(record.source, is_attachment=True)
                selected_attachment_uri: Optional[str] = att.uri
                selected_ambiguity_note: Optional[str] = att.ambiguity_note
            else:
                target_text = record.content or ""
                captured_text_available = True
                target_carrier = record.carrier
                target_completeness = record.upstream_completeness
                target_redaction = record.redaction
                target_redaction_count = record.redaction_count
                source_role = _source_role_for(record.source, is_attachment=False)
                selected_attachment_uri = None
                selected_ambiguity_note = None

            total_chars = len(target_text)
            raw_slice = target_text[offset : offset + max_chars]
            next_offset = (offset + max_chars) if (offset + max_chars < total_chars) else None
            rendered_evidence = _wrap_archived_text(raw_slice, source_role)

            result: dict[str, Any] = {
                "ok": True,
                "handoff_id": handoff_id,
                "record_id": record.record_id,
                "seq_no": record.seq_no,
                "step_index": record.step_index,
                "epoch_id": record.epoch_id,
                "branch_state": record.branch_state,
                "pairing_state": record.pairing_state,
                "source": record.source,
                "source_role": source_role,
                "step_type": record.step_type,
                "created_at": record.created_at,
                "carrier": target_carrier,
                "upstream_completeness": target_completeness,
                "redaction": target_redaction,
                "redaction_count": target_redaction_count,
                "attachment_index": attachment_index,
                "captured_text_available": captured_text_available,
                "offset": offset,
                "max_chars": max_chars,
                "returned_chars": len(raw_slice),
                "total_chars": total_chars,
                "has_more": next_offset is not None,
                "next_offset": next_offset,
                "content_slice": raw_slice,
                "content": raw_slice,
                "rendered_evidence": rendered_evidence,
                "tool_call_names": [
                    str(tc.get("name", ""))
                    for tc in (record.tool_calls or [])
                    if isinstance(tc, dict) and tc.get("name")
                ],
                "has_thinking": record.thinking is not None,
                "attachments": attachment_summaries,
            }
            if selected_attachment_uri is not None:
                result["attachment_uri"] = selected_attachment_uri
            if selected_ambiguity_note is not None:
                result["ambiguity_note"] = selected_ambiguity_note
            if compact:
                keep = {
                    "ok", "handoff_id", "record_id", "step_index", "branch_state", "source_role",
                    "step_type", "carrier", "upstream_completeness", "redaction", "attachment_index",
                    "captured_text_available", "offset", "returned_chars", "total_chars", "has_more",
                    "next_offset", "rendered_evidence", "ambiguity_note",
                }
                return {key: value for key, value in result.items() if key in keep}
            return result
        finally:
            if is_ephemeral:
                pkg.close()

    def _call_tool(self, tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        try:
            if tool_name == "episodic_search":
                allowed = {
                    "handoff_id",
                    "capability",
                    "query",
                    "mode",
                    "selection",
                    "case_sensitive",
                    "include_superseded",
                    "include_attachments",
                    "compact",
                    "limit",
                    "offset",
                }
                unknown = set(arguments.keys()) - allowed
                if unknown:
                    raise McpToolError(
                        ERR_INVALID_ARGS,
                        f"Unknown arguments for episodic_search: {sorted(unknown)}",
                    )
                for req_key in ("handoff_id", "capability", "query"):
                    if req_key not in arguments:
                        raise McpToolError(
                            ERR_INVALID_ARGS,
                            f"Missing required argument {req_key!r} for episodic_search.",
                        )
                payload = self.episodic_search(
                    handoff_id=arguments["handoff_id"],
                    capability=arguments["capability"],
                    query=arguments["query"],
                    mode=arguments.get("mode", "substring"),
                    selection=arguments.get("selection", "default"),
                    case_sensitive=arguments.get("case_sensitive", False),
                    include_superseded=arguments.get("include_superseded", False),
                    include_attachments=arguments.get("include_attachments", False),
                    compact=arguments.get("compact", False),
                    limit=arguments.get("limit", DEFAULT_SEARCH_LIMIT),
                    offset=arguments.get("offset", 0),
                )
            elif tool_name == "episodic_get_step":
                allowed = {
                    "handoff_id",
                    "capability",
                    "record_id",
                    "offset",
                    "max_chars",
                    "attachment_index",
                    "compact",
                }
                unknown = set(arguments.keys()) - allowed
                if "step_index" in unknown:
                    raise McpToolError(
                        ERR_INVALID_ARGS,
                        "step_index can repeat across branches. Use record_id from episodic_search.",
                    )
                if unknown:
                    raise McpToolError(
                        ERR_INVALID_ARGS,
                        f"Unknown arguments for episodic_get_step: {sorted(unknown)}",
                    )
                for req_key in ("handoff_id", "capability", "record_id"):
                    if req_key not in arguments:
                        raise McpToolError(
                            ERR_INVALID_ARGS,
                            f"Missing required argument {req_key!r} for episodic_get_step.",
                        )
                payload = self.episodic_get_step(
                    handoff_id=arguments["handoff_id"],
                    capability=arguments["capability"],
                    record_id=arguments["record_id"],
                    offset=arguments.get("offset", 0),
                    max_chars=arguments.get("max_chars", DEFAULT_STEP_MAX_CHARS),
                    attachment_index=arguments.get("attachment_index", None),
                    compact=arguments.get("compact", False),
                )
            else:
                raise KeyError(tool_name)
        except McpToolError as exc:
            err_payload = {
                "ok": False,
                "error_code": exc.code,
                "error": {
                    "code": exc.code,
                    "message": exc.message,
                },
            }
            return {
                "content": [
                    {
                        "type": "text",
                        "text": json.dumps(err_payload, ensure_ascii=False),
                    }
                ],
                "structuredContent": err_payload,
                "isError": True,
            }

        if arguments.get("compact"):
            # Text-only MCP clients still receive the entire payload exactly once.
            return {
                "content": [{"type": "text", "text": json.dumps(
                    payload, ensure_ascii=False, separators=(",", ":")
                )}],
                "isError": False,
            }
        return {
            "content": [
                {
                    "type": "text",
                    "text": json.dumps(payload, ensure_ascii=False),
                }
            ],
            "structuredContent": payload,
            "isError": False,
        }

    def handle_jsonrpc_message(self, message: Any) -> Optional[dict[str, Any]]:
        """Process one decoded JSON-RPC 2.0 request or notification object."""
        if not isinstance(message, dict):
            return {
                "jsonrpc": "2.0",
                "id": None,
                "error": {
                    "code": JSONRPC_INVALID_REQUEST,
                    "message": "Invalid Request: expected JSON object.",
                },
            }

        has_id = "id" in message
        req_id = message.get("id")

        if message.get("jsonrpc") != "2.0" or not isinstance(message.get("method"), str):
            return {
                "jsonrpc": "2.0",
                "id": req_id if has_id else None,
                "error": {
                    "code": JSONRPC_INVALID_REQUEST,
                    "message": "Invalid Request: jsonrpc must be '2.0' and method must be a string.",
                },
            }

        method: str = message["method"]
        params = message.get("params", {})

        # JSON-RPC 2.0 notifications have no "id" member and MUST NOT receive a response.
        if not has_id:
            if method == "notifications/initialized":
                self._initialized = True
            return None

        if params is not None and not isinstance(params, dict):
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {
                    "code": JSONRPC_INVALID_PARAMS,
                    "message": "Invalid params: expected object.",
                },
            }
        params_obj: dict[str, Any] = params if isinstance(params, dict) else {}

        try:
            if method == "initialize":
                requested_version = params_obj.get("protocolVersion")
                if (
                    isinstance(requested_version, str)
                    and requested_version in SUPPORTED_PROTOCOL_VERSIONS
                ):
                    negotiated_version = requested_version
                else:
                    negotiated_version = DEFAULT_PROTOCOL_VERSION
                self._initialized = True
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "protocolVersion": negotiated_version,
                        "capabilities": {"tools": {}},
                        "serverInfo": {
                            "name": SERVER_NAME,
                            "version": SERVER_VERSION,
                        },
                    },
                }

            if method == "ping":
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {},
                }

            if method == "tools/list":
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "tools": TOOL_DEFINITIONS,
                    },
                }

            if method == "tools/call":
                tool_name = params_obj.get("name")
                if not isinstance(tool_name, str) or not tool_name:
                    return {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {
                            "code": JSONRPC_INVALID_PARAMS,
                            "message": "Invalid params: tools/call requires non-empty string 'name'.",
                        },
                    }
                if tool_name not in ("episodic_search", "episodic_get_step"):
                    return {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {
                            "code": JSONRPC_INVALID_PARAMS,
                            "message": f"Unknown tool: {tool_name!r}.",
                        },
                    }
                raw_args = params_obj.get("arguments", {})
                if raw_args is None:
                    raw_args = {}
                if not isinstance(raw_args, dict):
                    err_payload = {
                        "ok": False,
                        "error_code": ERR_INVALID_ARGS,
                        "error": {
                            "code": ERR_INVALID_ARGS,
                            "message": "Tool 'arguments' must be a JSON object.",
                        },
                    }
                    return {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "content": [
                                {
                                    "type": "text",
                                    "text": json.dumps(err_payload, ensure_ascii=False),
                                }
                            ],
                            "structuredContent": err_payload,
                            "isError": True,
                        },
                    }
                call_result = self._call_tool(tool_name, raw_args)
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": call_result,
                }

            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {
                    "code": JSONRPC_METHOD_NOT_FOUND,
                    "message": f"Method not found: {method!r}.",
                },
            }
        except Exception as exc:  # pragma: no cover - defensive fallback
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {
                    "code": JSONRPC_INTERNAL_ERROR,
                    "message": f"Internal server error: {exc}",
                },
            }

    def serve_stdio(
        self,
        stdin_buffer: Optional[BinaryIO] = None,
        stdout_buffer: Optional[BinaryIO] = None,
        stderr_stream: Optional[TextIO] = None,
    ) -> int:
        """Run line-delimited UTF-8 JSON-RPC 2.0 loop over stdio until stdin EOF."""
        in_buf = stdin_buffer if stdin_buffer is not None else sys.stdin.buffer
        out_buf = stdout_buffer if stdout_buffer is not None else sys.stdout.buffer
        err_out = stderr_stream if stderr_stream is not None else sys.stderr

        def _write_json_line(payload: Any) -> None:
            serialized = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
            out_buf.write((serialized + "\n").encode("utf-8"))
            out_buf.flush()

        try:
            while True:
                raw_line = in_buf.readline()
                if not raw_line:
                    break
                stripped = raw_line.strip()
                if not stripped:
                    continue
                try:
                    text_line = stripped.decode("utf-8")
                    decoded = json.loads(text_line)
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    print(f"[{SERVER_NAME}] parse error: {exc}", file=err_out, flush=True)
                    _write_json_line(
                        {
                            "jsonrpc": "2.0",
                            "id": None,
                            "error": {
                                "code": JSONRPC_PARSE_ERROR,
                                "message": f"Parse error: {exc}",
                            },
                        }
                    )
                    continue

                if isinstance(decoded, list):
                    if not decoded:
                        _write_json_line(
                            {
                                "jsonrpc": "2.0",
                                "id": None,
                                "error": {
                                    "code": JSONRPC_INVALID_REQUEST,
                                    "message": "Invalid Request: empty batch.",
                                },
                            }
                        )
                        continue
                    responses = [
                        resp
                        for item in decoded
                        if (resp := self.handle_jsonrpc_message(item)) is not None
                    ]
                    if responses:
                        _write_json_line(responses)
                else:
                    response = self.handle_jsonrpc_message(decoded)
                    if response is not None:
                        _write_json_line(response)
        finally:
            self.close()
        return 0


def build_arg_parser() -> argparse.ArgumentParser:
    default_store = Path(__file__).resolve().parents[1] / ".store"
    parser = argparse.ArgumentParser(
        prog="recall_mcp_server",
        description="Capability-bound in-memory FTS5 MCP server for agy-smart-compact.",
    )
    parser.add_argument(
        "--store-dir",
        type=str,
        default=str(default_store),
        help="Path to the append-only sealed handoff package store directory.",
    )
    parser.add_argument(
        "--max-package-bytes",
        type=int,
        default=None,
        help="Explicit total payload ceiling (1..16777216). With no flag, legacy packages allow 16 MiB and segmented streams allow 64 MiB total.",
    )
    parser.add_argument(
        "--max-cached-packages",
        type=int,
        default=DEFAULT_MAX_CACHED_PACKAGES,
        help="Maximum sealed packages held in in-memory SQLite LRU cache (0..2, default: 2).",
    )
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    try:
        server = RecallMcpServer(
            store_dir=Path(args.store_dir).expanduser(),
            max_package_bytes=args.max_package_bytes,
            max_cached_packages=args.max_cached_packages,
        )
    except Exception as exc:
        print(f"[{SERVER_NAME}] startup configuration error: {exc}", file=sys.stderr, flush=True)
        return 2
    return server.serve_stdio()


if __name__ == "__main__":
    raise SystemExit(main())
