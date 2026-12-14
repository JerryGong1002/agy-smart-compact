"""Atomic package sealing, manifest canonical hashing, and capability-verified export."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import stat
from typing import Any, Iterator

from .models import (
    ArchivedRecord,
    AuthCapabilityMismatchError,
    PackageAlreadySealedError,
    PackageUnsealedError,
    SmartCompactError,
)

# Exact 43-character placeholder matching len(secrets.token_urlsafe(32)) == 43
CAPABILITY_PLACEHOLDER = "<SEALED_CAPABILITY_32B_PLACEHOLDER________>"
_ALT_PLACEHOLDER_44 = "<SEALED_CAPABILITY_32B_PLACEHOLDER_________>"

MAX_SEALED_RECORDS_BYTES = 16_777_216  # v3.1 payload or one v4 part
MAX_SEGMENTED_PACKAGE_BYTES = 64 * 1024 * 1024  # total including ledger
MAX_MANIFEST_BYTES = 1024 * 1024
SEGMENTED_SCHEMA = "4.0"
_BLOCK_SIZE = 64 * 1024

_HANDOFF_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_HEX64_RE = re.compile(r"^[0-9a-fA-F]{64}$")


def _is_strict_nonneg_int(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool) and val >= 0


def _is_within_or_equal(candidate: Path, root: Path) -> bool:
    cand_norm = os.path.normcase(os.path.realpath(candidate))
    root_norm = os.path.normcase(os.path.realpath(root))
    if cand_norm == root_norm:
        return True
    prefix = root_norm if root_norm.endswith(os.sep) else root_norm + os.sep
    return cand_norm.startswith(prefix)


def _assert_not_global_config(path: Path) -> None:
    real_p = Path(os.path.realpath(path))
    posix_check = "/" + real_p.as_posix().lower().strip("/") + "/"
    if "/.gemini/config/" in posix_check:
        raise SmartCompactError(
            f"Refusing write inside global Antigravity config path: {path}",
            code="FORBIDDEN_CONFIG_PATH",
        )
    try:
        home_cfg = Path(os.path.realpath(Path.home() / ".gemini" / "config"))
        if _is_within_or_equal(real_p, home_cfg):
            raise SmartCompactError(
                f"Refusing write inside global Antigravity config path: {path}",
                code="FORBIDDEN_CONFIG_PATH",
            )
    except SmartCompactError:
        raise
    except OSError:
        pass


def _validate_handoff_id_for_seal(handoff_id: Any) -> str:
    if not isinstance(handoff_id, str) or not _HANDOFF_ID_RE.fullmatch(handoff_id) or ".." in handoff_id:
        raise SmartCompactError(f"Invalid handoff_id format: {handoff_id!r}", code="INVALID_ARGS")
    return handoff_id


def _validate_handoff_id_for_open(handoff_id: Any) -> str:
    if not isinstance(handoff_id, str) or not _HANDOFF_ID_RE.fullmatch(handoff_id) or ".." in handoff_id:
        raise PackageUnsealedError(f"Invalid handoff_id format: {handoff_id!r}")
    return handoff_id


def _write_bytes_fsync_exclusive(path: Path, data: bytes | bytearray) -> tuple[int, str]:
    """Create a brand-new binary file exclusively (`O_CREAT | O_EXCL | O_BINARY`) and fsync."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    fd = os.open(str(path), flags, 0o600)
    try:
        view = memoryview(data)
        written = 0
        while written < len(view):
            written += os.write(fd, view[written:])
        os.fsync(fd)
    finally:
        os.close(fd)
    return len(data), hashlib.sha256(data).hexdigest()


def generate_handoff_credentials() -> tuple[str, str, str]:
    """Generate a fresh `(handoff_id, capability, capability_sha256)` 256-bit credential tuple."""
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    handoff_id = f"hf_{ts}_{secrets.token_hex(6)}"
    capability = secrets.token_urlsafe(32)
    capability_sha256 = hashlib.sha256(capability.encode("utf-8")).hexdigest()
    return handoff_id, capability, capability_sha256


def compute_manifest_sha256(manifest_obj: dict[str, Any]) -> str:
    """Compute SHA-256 hex digest over canonical UTF-8 JSON excluding `manifest_sha256`."""
    if not isinstance(manifest_obj, dict):
        raise TypeError("manifest_obj must be a dict")
    payload = {k: v for k, v in manifest_obj.items() if k != "manifest_sha256"}
    canonical_bytes = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(canonical_bytes).hexdigest()


def _part_name(index: int) -> str:
    return f"records.{index:04d}.part"


def _write_records(
    pkg_dir: Path, records: list[ArchivedRecord], ledger_size: int
) -> tuple[int, str, list[dict[str, Any]]]:
    """Pack the canonical JSONL byte stream once. A part may split a UTF-8 character.

    Reserve room for the ledger in part zero, so small packages remain exactly
    v3.1. The parts are an ordered stream, never independently published packages.
    """
    buf = bytearray()
    parts: list[dict[str, Any]] = []
    digest = hashlib.sha256()
    total = 0
    capacity = MAX_SEALED_RECORDS_BYTES - ledger_size

    def emit_part() -> None:
        name = _part_name(len(parts))
        size, sha = _write_bytes_fsync_exclusive(pkg_dir / name, buf)
        parts.append({"name": name, "byte_len": size, "sha256": sha})
        buf.clear()

    for record in records:
        line = json.dumps(record.to_dict(), sort_keys=True, separators=(",", ":"),
                          ensure_ascii=False).encode("utf-8") + b"\n"
        total += len(line)
        if total + ledger_size > MAX_SEGMENTED_PACKAGE_BYTES:
            raise SmartCompactError("Combined payload exceeds 64 MiB.", code="PACKAGE_TOO_LARGE")
        digest.update(line)
        remaining = memoryview(line)
        while remaining:
            if len(buf) == capacity:
                emit_part()
                capacity = MAX_SEALED_RECORDS_BYTES
            n = min(capacity - len(buf), len(remaining))
            buf.extend(remaining[:n])
            remaining = remaining[n:]
    if parts:
        emit_part()
    else:
        _write_bytes_fsync_exclusive(pkg_dir / "records.jsonl", buf)
    return total, digest.hexdigest(), parts


def _part_specs(manifest: dict[str, Any]) -> Iterator[tuple[str, int, str]]:
    """Derive all filenames locally. Never open a manifest-supplied path."""
    total = manifest["records_byte_len"]
    ledger_size = manifest["ledger_template_byte_len"]
    if manifest.get("schema_version") != SEGMENTED_SCHEMA:
        if "segments" in manifest or total + ledger_size > MAX_SEALED_RECORDS_BYTES:
            raise PackageUnsealedError("Invalid v3.1 payload layout.")
        yield "records.jsonl", total, manifest["records_sha256"].lower()
        return
    parts = manifest.get("segments")
    if (not isinstance(parts, list) or not 2 <= len(parts) <= 4
            or ledger_size >= MAX_SEALED_RECORDS_BYTES
            or not MAX_SEALED_RECORDS_BYTES < total + ledger_size <= MAX_SEGMENTED_PACKAGE_BYTES):
        raise PackageUnsealedError("Invalid segmented package size or part count.")
    left = total
    for i, part in enumerate(parts):
        size = min(left, MAX_SEALED_RECORDS_BYTES - (ledger_size if i == 0 else 0))
        if (not isinstance(part, dict) or part.get("name") != _part_name(i)
                or not _is_strict_nonneg_int(part.get("byte_len"))
                or part["byte_len"] != size or not size
                or not isinstance(part.get("sha256"), str) or not _HEX64_RE.fullmatch(part["sha256"])):
            raise PackageUnsealedError(f"Invalid metadata for part {i}.")
        yield _part_name(i), size, part["sha256"].lower()
        left -= size
    if left:
        raise PackageUnsealedError("Incomplete segment list.")


def _verified_record_chunks(pkg_dir: Path, manifest: dict[str, Any]) -> Iterator[bytes]:
    """Consume to exhaustion before returning any data to a caller."""
    combined = hashlib.sha256()
    lines = 0
    last = b""
    try:
        for name, size, sha in _part_specs(manifest):
            path = pkg_dir / name
            if not stat.S_ISREG(path.lstat().st_mode):
                raise PackageUnsealedError(f"Expected regular file {name}.")
            with path.open("rb") as fh:
                meta = os.fstat(fh.fileno())
                if not stat.S_ISREG(meta.st_mode) or meta.st_size != size:
                    raise PackageUnsealedError(f"Invalid size for {name}.")
                digest = hashlib.sha256()
                remaining = size
                while remaining:
                    chunk = fh.read(min(_BLOCK_SIZE, remaining))
                    if not chunk:
                        raise PackageUnsealedError(f"Short read of {name}.")
                    remaining -= len(chunk)
                    combined.update(chunk)
                    digest.update(chunk)
                    lines += chunk.count(b"\n")
                    last = chunk[-1:]
                    yield chunk
                if fh.read(1) or not hmac.compare_digest(digest.hexdigest(), sha):
                    raise PackageUnsealedError(f"Payload mismatch for {name}.")
    except OSError as exc:
        raise PackageUnsealedError("Missing or unreadable record payload.") from exc
    if (last not in (b"", b"\n")
            or not hmac.compare_digest(combined.hexdigest(), manifest["records_sha256"].lower())
            or (manifest.get("schema_version") == SEGMENTED_SCHEMA and lines != manifest["record_count"])):
        raise PackageUnsealedError("Record stream digest, count or terminator mismatch.")


def verify_record_stream(pkg_dir: Path, manifest: dict[str, Any]) -> None:
    """Bounded integrity preflight before capability checks or JSON parsing."""
    for _ in _verified_record_chunks(pkg_dir, manifest):
        pass


def iter_verified_records(pkg_dir: Path, manifest: dict[str, Any]) -> Iterator[ArchivedRecord]:
    """Read one logical line at a time. Callers must exhaust the iterator before release."""
    line = bytearray()
    count = 0
    seen = set()
    try:
        for chunk in _verified_record_chunks(pkg_dir, manifest):
            start = 0
            while True:
                end = chunk.find(b"\n", start)
                if end == -1:
                    line.extend(chunk[start:])
                    break
                line.extend(chunk[start:end])
                start = end + 1
                if line and not line.isspace():
                    record = ArchivedRecord.from_dict(json.loads(line.decode("utf-8")))
                    if record.record_id in seen:
                        raise PackageUnsealedError("Duplicate record id.")
                    seen.add(record.record_id)
                    count += 1
                    line.clear()
                    yield record
                else:
                    line.clear()
    except PackageUnsealedError:
        raise
    except (ValueError, KeyError, TypeError, AttributeError, OverflowError, RecursionError) as exc:
        raise PackageUnsealedError("Invalid archived record.") from exc
    if line or count != manifest["record_count"]:
        raise PackageUnsealedError("Parsed record count or terminator mismatch.")


def seal_package(
    store_dir: Path,
    handoff_id: str,
    records: list[ArchivedRecord],
    ledger_template_md: str,
    capability_sha256: str,
    source_metadata: dict[str, Any],
) -> Path:
    """Atomically write and seal an immutable archive package under `store_dir / handoff_id`."""
    valid_id = _validate_handoff_id_for_seal(handoff_id)
    if not isinstance(capability_sha256, str) or not _HEX64_RE.fullmatch(capability_sha256):
        raise SmartCompactError("capability_sha256 must be a 64-character hex SHA-256 digest.")

    store_root = Path(os.path.realpath(store_dir))
    _assert_not_global_config(store_root)
    candidate_pkg_dir = store_root / valid_id
    _assert_not_global_config(candidate_pkg_dir)

    ledger_bytes = ledger_template_md.encode("utf-8")
    if len(ledger_bytes) > MAX_SEALED_RECORDS_BYTES or (records and len(ledger_bytes) == MAX_SEALED_RECORDS_BYTES):
        raise SmartCompactError("Ledger exceeds part capacity.", code="PACKAGE_TOO_LARGE")
    if len({record.record_id for record in records}) != len(records):
        raise SmartCompactError("Duplicate record id.", code="INVALID_ARGS")

    store_root.mkdir(parents=True, exist_ok=True)
    pkg_dir = store_root / valid_id
    _assert_not_global_config(pkg_dir)
    if Path(os.path.realpath(pkg_dir)).parent != store_root:
        raise SmartCompactError(f"Package path escapes store root: {valid_id!r}")

    pkg_dir.mkdir(parents=True, exist_ok=True)
    seal_dir = pkg_dir / "PUBLISHED.seal"
    if seal_dir.exists():
        raise PackageAlreadySealedError(
            f"Package {valid_id!r} already has PUBLISHED.seal and is immutable."
        )

    lock_dir = pkg_dir / ".build.lock"
    try:
        os.mkdir(lock_dir)
    except FileExistsError as exc:
        raise PackageAlreadySealedError(
            f"Package {valid_id!r} build lock is already held or previously finalized."
        ) from exc

    if seal_dir.exists():
        raise PackageAlreadySealedError(
            f"Package {valid_id!r} is already sealed."
        )

    try:
        records_byte_len, records_sha256, parts = _write_records(pkg_dir, records, len(ledger_bytes))
        ledger_byte_len, ledger_sha256 = _write_bytes_fsync_exclusive(
            pkg_dir / "STATE_LEDGER.template.md", ledger_bytes
        )

        manifest: dict[str, Any] = {
            "schema_version": SEGMENTED_SCHEMA if parts else "3.1",
            "handoff_id": valid_id,
            "sealed_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H%M%SZ"),
            "capability_sha256": capability_sha256.lower(),
            "record_count": len(records),
            "records_byte_len": records_byte_len,
            "records_sha256": records_sha256,
            "ledger_template_byte_len": ledger_byte_len,
            "ledger_template_sha256": ledger_sha256,
            "source_metadata": dict(source_metadata or {}),
        }
        if parts:
            manifest["segments"] = parts
        manifest["manifest_sha256"] = compute_manifest_sha256(manifest)

        manifest_bytes = json.dumps(manifest, indent=2, sort_keys=True, ensure_ascii=False).encode(
            "utf-8"
        )
        if len(manifest_bytes) > MAX_MANIFEST_BYTES:
            raise SmartCompactError("Manifest exceeds 1 MiB.", code="PACKAGE_TOO_LARGE")
        _write_bytes_fsync_exclusive(pkg_dir / "manifest.sealed.json", manifest_bytes)
    except FileExistsError as exc:
        raise PackageAlreadySealedError(
            f"Refusing to overwrite existing package artifact inside {valid_id!r}."
        ) from exc

    os.mkdir(seal_dir)
    return pkg_dir


def _verify_and_open_package_with_ledger(
    store_dir: Path, handoff_id: str, capability: str, *, collect_records: bool = True
) -> tuple[dict[str, Any], list[ArchivedRecord], bytes]:
    """Internal reader returning `(manifest, records, verified_ledger_bytes)` without TOCTOU re-reads."""
    valid_id = _validate_handoff_id_for_open(handoff_id)
    store_root = Path(os.path.realpath(store_dir))
    pkg_dir = store_root / valid_id
    try:
        if Path(os.path.realpath(pkg_dir)).parent != store_root or not pkg_dir.is_dir():
            raise PackageUnsealedError(f"Package directory missing for {valid_id!r}.")
    except OSError as exc:
        raise PackageUnsealedError(f"Unable to resolve package directory for {valid_id!r}.") from exc

    seal_dir = pkg_dir / "PUBLISHED.seal"
    if not seal_dir.is_dir():
        raise PackageUnsealedError(f"Package {valid_id!r} is missing PUBLISHED.seal marker.")

    manifest_path = pkg_dir / "manifest.sealed.json"
    if not manifest_path.is_file():
        raise PackageUnsealedError(f"Package {valid_id!r} is missing manifest.sealed.json.")

    try:
        if not stat.S_ISREG(manifest_path.lstat().st_mode):
            raise PackageUnsealedError("Invalid manifest file.")
        with manifest_path.open("rb") as fh:
            manifest_raw = fh.read(MAX_MANIFEST_BYTES + 1)
        if len(manifest_raw) > MAX_MANIFEST_BYTES:
            raise PackageUnsealedError("Manifest exceeds 1 MiB.")
        manifest = json.loads(manifest_raw.decode("utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise PackageUnsealedError(f"Corrupt manifest.sealed.json in {valid_id!r}: {exc}") from exc

    if not isinstance(manifest, dict):
        raise PackageUnsealedError(f"Manifest root in {valid_id!r} must be a JSON object.")

    declared_manifest_sha = manifest.get("manifest_sha256")
    if not isinstance(declared_manifest_sha, str) or not _HEX64_RE.fullmatch(declared_manifest_sha):
        raise PackageUnsealedError(f"Missing or invalid manifest_sha256 in {valid_id!r}.")

    computed_manifest_sha = compute_manifest_sha256(manifest)
    if not hmac.compare_digest(computed_manifest_sha, declared_manifest_sha.lower()):
        raise PackageUnsealedError(f"Manifest self-hash mismatch in {valid_id!r}.")

    if manifest.get("handoff_id") != valid_id:
        raise PackageUnsealedError(
            f"Manifest handoff_id {manifest.get('handoff_id')!r} does not match directory {valid_id!r}."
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
        raise PackageUnsealedError(f"Incomplete or invalid manifest fields in {valid_id!r}.")

    ledger_path = pkg_dir / "STATE_LEDGER.template.md"
    try:
        if ledger_byte_len > MAX_SEALED_RECORDS_BYTES or not stat.S_ISREG(ledger_path.lstat().st_mode):
            raise PackageUnsealedError("Invalid ledger size or file type.")
        with ledger_path.open("rb") as fh:
            ledger_bytes = fh.read(ledger_byte_len + 1)
    except OSError as exc:
        raise PackageUnsealedError(f"Unable to read payload files in {valid_id!r}: {exc}") from exc

    if len(ledger_bytes) != ledger_byte_len or not hmac.compare_digest(
        hashlib.sha256(ledger_bytes).hexdigest(), ledger_sha256.lower()
    ):
        raise PackageUnsealedError(
            f"STATE_LEDGER.template.md size or SHA-256 mismatch in {valid_id!r}."
        )

    parsed_records: list[ArchivedRecord] = []
    for record in iter_verified_records(pkg_dir, manifest):
        if collect_records:
            parsed_records.append(record)

    # Seal integrity verified; now enforce constant-time capability token authentication
    if not isinstance(capability, str) or not capability:
        raise AuthCapabilityMismatchError("Missing capability token.")
    provided_sha = hashlib.sha256(capability.encode("utf-8")).hexdigest()
    if not hmac.compare_digest(provided_sha, cap_sha256.lower()):
        raise AuthCapabilityMismatchError(
            f"Capability token digest does not match sealed package {valid_id!r}."
        )

    return manifest, parsed_records, ledger_bytes


def verify_and_open_package(
    store_dir: Path, handoff_id: str, capability: str
) -> tuple[dict[str, Any], list[ArchivedRecord]]:
    """Verify full seal completeness FIRST, then authenticate `capability` in constant time."""
    manifest, parsed_records, _ = _verify_and_open_package_with_ledger(
        store_dir=store_dir, handoff_id=handoff_id, capability=capability
    )
    return manifest, parsed_records


def export_ledger_with_capability(
    store_dir: Path, handoff_id: str, capability: str, export_path: Path
) -> Path:
    """Verify seal and capability, validate confinement, and exclusively export `STATE_LEDGER` via fsync."""
    store_root = Path(os.path.realpath(store_dir))
    _assert_not_global_config(store_root)

    target_in = Path(export_path)
    if target_in.exists() and target_in.is_dir():
        target = target_in / f"STATE_LEDGER_{handoff_id}.md"
    else:
        target = target_in

    resolved_target = Path(os.path.realpath(target))
    _assert_not_global_config(resolved_target)
    if _is_within_or_equal(resolved_target, store_root):
        raise SmartCompactError(
            f"Refusing to export plaintext capability ledger inside store_dir: {target}",
            code="INVALID_EXPORT_PATH",
        )

    _, _, verified_ledger_bytes = _verify_and_open_package_with_ledger(
        store_dir=store_root, handoff_id=handoff_id, capability=capability, collect_records=False
    )

    try:
        template_text = verified_ledger_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise PackageUnsealedError(f"Non-UTF8 STATE_LEDGER.template.md in {handoff_id!r}.") from exc

    exported_text = template_text.replace(CAPABILITY_PLACEHOLDER, capability)
    if _ALT_PLACEHOLDER_44 in exported_text:
        exported_text = exported_text.replace(_ALT_PLACEHOLDER_44, capability)

    resolved_target.parent.mkdir(parents=True, exist_ok=True)
    try:
        _write_bytes_fsync_exclusive(resolved_target, exported_text.encode("utf-8"))
    except FileExistsError as exc:
        raise SmartCompactError(
            f"Export ledger already exists (append-only protection refuses overwrite): {resolved_target}",
            code="EXPORT_ALREADY_EXISTS",
        ) from exc
    return target
