"""Core data models, orthogonal provenance enums, exceptions, and secret scrubbing for agy-smart-compact v3.1."""

from __future__ import annotations

from dataclasses import dataclass, field
import re
from typing import Any, Optional

CARRIER_VALUES = (
    "INLINE_FULL",
    "INLINE_COMPACT",
    "SIDE_FILE_CAPTURED",
    "EXTERNAL_REF_ONLY",
    "MISSING",
)
COMPLETENESS_VALUES = ("UNTRUNCATED", "UPSTREAM_TRUNCATED", "UNKNOWN")
REDACTION_VALUES = ("UNMODIFIED", "REDACTED")
BRANCH_STATES = ("ACTIVE", "INHERITED_PREFIX", "SUPERSEDED", "UNDETERMINED")
PAIRING_STATES = ("PAIR_VERIFIED", "COMPACT_ONLY", "FULL_ONLY", "PAIR_AMBIGUOUS")
SIDE_FILE_AMBIGUOUS = "SIDE_FILE_AMBIGUOUS"


class SmartCompactError(Exception):
    """Base error for agy-smart-compact carrying a machine-checkable error code."""

    default_code: str = "SMART_COMPACT_ERROR"

    def __init__(self, message: str, code: Optional[str] = None) -> None:
        self.code = code or self.default_code
        self.message = message
        formatted = message if self.code in message else f"[{self.code}] {message}"
        super().__init__(formatted)


class SourceConcurrentMutationError(SmartCompactError):
    """Raised when a source transcript file mutates, shrinks, or rotates during snapshot read."""

    default_code = "SOURCE_CONCURRENT_MUTATION"


class PackageUnsealedError(SmartCompactError):
    """Raised when a package lacks PUBLISHED.seal or fails manifest/file/count verification."""

    default_code = "PACKAGE_UNSEALED"


class AuthCapabilityMismatchError(SmartCompactError):
    """Raised when a provided capability token does not match the sealed package digest."""

    default_code = "AUTH_CAPABILITY_MISMATCH"


class PackageAlreadySealedError(SmartCompactError):
    """Raised on any attempt to re-seal or concurrently overwrite a package."""

    default_code = "PACKAGE_ALREADY_SEALED"


class BudgetExceededError(SmartCompactError):
    """Raised when the exported STATE_LEDGER exceeds the 3,500-token ceiling."""

    default_code = "BUDGET_EXCEEDED"


def _optional_int(val: Any) -> Optional[int]:
    if val is None or isinstance(val, bool):
        return None
    return int(val)


@dataclass
class AttachmentRecord:
    """Side-file or media attachment metadata with orthogonal carrier, completeness, and redaction."""

    kind: str
    uri: str
    captured_text: Optional[str]
    byte_len: Optional[int]
    sha256: Optional[str]
    carrier: str
    upstream_completeness: str
    redaction: str
    redaction_count: int
    ambiguity_note: Optional[str] = None

    def __post_init__(self) -> None:
        if self.carrier not in CARRIER_VALUES:
            raise ValueError(f"Invalid carrier: {self.carrier!r}")
        if self.upstream_completeness not in COMPLETENESS_VALUES:
            raise ValueError(f"Invalid upstream_completeness: {self.upstream_completeness!r}")
        if self.redaction not in REDACTION_VALUES:
            raise ValueError(f"Invalid redaction: {self.redaction!r}")
        self.redaction_count = int(self.redaction_count)
        if self.byte_len is not None:
            self.byte_len = int(self.byte_len)

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "uri": self.uri,
            "captured_text": self.captured_text,
            "byte_len": self.byte_len,
            "sha256": self.sha256,
            "carrier": self.carrier,
            "upstream_completeness": self.upstream_completeness,
            "redaction": self.redaction,
            "redaction_count": self.redaction_count,
            "ambiguity_note": self.ambiguity_note,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "AttachmentRecord":
        return cls(
            kind=str(d["kind"]),
            uri=str(d["uri"]),
            captured_text=d.get("captured_text"),
            byte_len=_optional_int(d.get("byte_len")),
            sha256=d.get("sha256"),
            carrier=str(d["carrier"]),
            upstream_completeness=str(d["upstream_completeness"]),
            redaction=str(d["redaction"]),
            redaction_count=int(d.get("redaction_count", 0)),
            ambiguity_note=d.get("ambiguity_note"),
        )


@dataclass
class ArchivedRecord:
    """Canonical archived step record produced by two-pass transcript pairing and branch reconstruction."""

    record_id: str
    seq_no: int
    step_index: Optional[int]
    epoch_id: int
    branch_state: str
    pairing_state: str
    source: str
    step_type: str
    created_at: str
    content: str
    thinking: Optional[str]
    tool_calls: list[dict[str, Any]]
    input_tokens: Optional[int]
    cache_read_tokens: Optional[int]
    output_tokens: Optional[int]
    carrier: str
    upstream_completeness: str
    redaction: str
    redaction_count: int
    provenance: dict[str, Any] = field(default_factory=dict)
    attachments: list[AttachmentRecord] = field(default_factory=list)

    def __post_init__(self) -> None:
        if self.branch_state not in BRANCH_STATES:
            raise ValueError(f"Invalid branch_state: {self.branch_state!r}")
        if self.pairing_state not in PAIRING_STATES:
            raise ValueError(f"Invalid pairing_state: {self.pairing_state!r}")
        if self.carrier not in CARRIER_VALUES:
            raise ValueError(f"Invalid carrier: {self.carrier!r}")
        if self.upstream_completeness not in COMPLETENESS_VALUES:
            raise ValueError(f"Invalid upstream_completeness: {self.upstream_completeness!r}")
        if self.redaction not in REDACTION_VALUES:
            raise ValueError(f"Invalid redaction: {self.redaction!r}")
        self.seq_no = int(self.seq_no)
        self.epoch_id = int(self.epoch_id)
        self.redaction_count = int(self.redaction_count)
        if self.step_index is not None:
            self.step_index = int(self.step_index)
        self.attachments = [
            AttachmentRecord.from_dict(a) if isinstance(a, dict) else a
            for a in (self.attachments or [])
        ]

    def to_dict(self) -> dict[str, Any]:
        return {
            "record_id": self.record_id,
            "seq_no": self.seq_no,
            "step_index": self.step_index,
            "epoch_id": self.epoch_id,
            "branch_state": self.branch_state,
            "pairing_state": self.pairing_state,
            "source": self.source,
            "step_type": self.step_type,
            "created_at": self.created_at,
            "content": self.content,
            "thinking": self.thinking,
            "tool_calls": list(self.tool_calls),
            "input_tokens": self.input_tokens,
            "cache_read_tokens": self.cache_read_tokens,
            "output_tokens": self.output_tokens,
            "carrier": self.carrier,
            "upstream_completeness": self.upstream_completeness,
            "redaction": self.redaction,
            "redaction_count": self.redaction_count,
            "provenance": dict(self.provenance),
            "attachments": [a.to_dict() for a in self.attachments],
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "ArchivedRecord":
        return cls(
            record_id=str(d["record_id"]),
            seq_no=int(d["seq_no"]),
            step_index=_optional_int(d.get("step_index")),
            epoch_id=int(d["epoch_id"]),
            branch_state=str(d["branch_state"]),
            pairing_state=str(d["pairing_state"]),
            source=str(d.get("source", "")),
            step_type=str(d.get("step_type", "")),
            created_at=str(d.get("created_at", "")),
            content=str(d.get("content", "")),
            thinking=d.get("thinking"),
            tool_calls=list(d.get("tool_calls") or []),
            input_tokens=_optional_int(d.get("input_tokens")),
            cache_read_tokens=_optional_int(d.get("cache_read_tokens")),
            output_tokens=_optional_int(d.get("output_tokens")),
            carrier=str(d["carrier"]),
            upstream_completeness=str(d["upstream_completeness"]),
            redaction=str(d["redaction"]),
            redaction_count=int(d.get("redaction_count", 0)),
            provenance=dict(d.get("provenance") or {}),
            attachments=[
                AttachmentRecord.from_dict(a) if isinstance(a, dict) else a
                for a in (d.get("attachments") or [])
            ],
        )


_AGY_HANDOFF_RE = re.compile(r"""agy-handoff://[^\s)\]>\"'`]+""")
_QUOTED_CAP_RE = re.compile(
    r"""(?i)((?:\\*["'])?capability(?:\\*["'])?\s*[:=]\s*(?:\\*["'])+)(?!\[REDACTED)(?!<SEALED_CAPABILITY)([^"'\s\\]+)"""
)
_KWARG_CAP_RE = re.compile(
    r"""(?i)(\bcapability\s*=\s*|--capability\s+)(?!\[REDACTED)(?!<SEALED_CAPABILITY)([A-Za-z0-9_-]{16,})"""
)
_CSRF_HEADER_RE = re.compile(
    r"""(?i)(x-codeium-csrf-token\s*[:=]\s*(?:\\?["'])?)(?!\[REDACTED)([^\s"',\\}\]]+)"""
)
_AUTH_BEARER_RE = re.compile(
    r"""(?i)(Authorization\s*:\s*Bearer\s+)(?!\[REDACTED)([A-Za-z0-9._~+/=-]{6,})"""
)
_STANDALONE_BEARER_RE = re.compile(
    r"""\b(Bearer\s+)(?!\[REDACTED)([A-Za-z0-9._~+/=-]{8,})"""
)
_SK_TOKEN_RE = re.compile(r"""\bsk-(?:[A-Za-z0-9]+-)*[A-Za-z0-9_-]{10,}\b""")
_GCP_KEY_RE = re.compile(r"""\bAIza[0-9A-Za-z_-]{10,}\b""")


def _looks_like_bearer_secret(candidate: str) -> bool:
    if len(candidate) >= 16:
        return True
    if any(ch.isdigit() or ch.isupper() or ch in "._~+/=-" for ch in candidate):
        return True
    return False


def redact_secrets(text: str) -> tuple[str, int]:
    """Scrub secret credentials, bare capability arguments, and agy-handoff:// URIs from text."""
    if not text:
        return text, 0

    # On long plain ASCII tool logs avoid running all eight regex engines.
    # Keep Unicode on the full path to preserve Python re.I case equivalences.
    if text.isascii():
        lower = text.lower()
        if not any(k in lower for k in ("agy-handoff://", "capability", "x-codeium-csrf-token",
                                        "bearer", "sk-", "aiza")):
            return text, 0
    total = 0

    text, n = _AGY_HANDOFF_RE.subn("[REDACTED_AGY_HANDOFF]", text)
    total += n

    text, n = _QUOTED_CAP_RE.subn(r"\1[REDACTED_CAPABILITY]", text)
    total += n

    text, n = _KWARG_CAP_RE.subn(r"\1[REDACTED_CAPABILITY]", text)
    total += n

    text, n = _CSRF_HEADER_RE.subn(r"\1[REDACTED_CSRF_TOKEN]", text)
    total += n

    text, n = _AUTH_BEARER_RE.subn(r"\1[REDACTED_BEARER]", text)
    total += n

    def _replace_standalone_bearer(match: re.Match[str]) -> str:
        nonlocal total
        prefix, tok = match.group(1), match.group(2)
        if _looks_like_bearer_secret(tok):
            total += 1
            return f"{prefix}[REDACTED_BEARER]"
        return match.group(0)

    text = _STANDALONE_BEARER_RE.sub(_replace_standalone_bearer, text)

    text, n = _SK_TOKEN_RE.subn("[REDACTED_API_KEY]", text)
    total += n

    text, n = _GCP_KEY_RE.subn("[REDACTED_GCP_KEY]", text)
    total += n

    return text, total
