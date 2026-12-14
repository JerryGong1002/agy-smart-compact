"""Command-line interface for `agy-smart-compact` v3.1.

Provides:
- `package`: one-shot parse -> compress -> pre-seal budget & export-target gate -> seal -> verify -> export
- `build-draft`: step 1 of two-step workflow (stages template & archived records without plaintext capability)
- `finalize`: step 2 of two-step workflow (verifies <= 3,500 token budget with real capability in memory
  and export target readiness before sealing; raises `BudgetExceededError` without sealing if > 3,500)
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import time
from typing import Any, Optional, Sequence

from .models import (
    ArchivedRecord,
    BudgetExceededError,
    PackageAlreadySealedError,
    SmartCompactError,
    redact_secrets,
)
from .package_seal import (
    CAPABILITY_PLACEHOLDER,
    export_ledger_with_capability,
    generate_handoff_credentials,
    seal_package,
    verify_and_open_package,
)
from .trajectory_compressor import (
    TOTAL_BUDGET_TOKENS,
    build_ledger_template,
    estimate_tokens_v1,
)
from .transcript_parser import parse_session_logs

from .paths import (DEFAULT_EXPORT_DIR, DEFAULT_STORE_DIR, REPO_ROOT,
                    _is_global_config_path, _is_subpath_or_equal)

_HANDOFF_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


def _ensure_utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconf = getattr(stream, "reconfigure", None)
        if callable(reconf):
            try:
                reconf(encoding="utf-8")
            except Exception:
                pass


def _validate_handoff_id(handoff_id: str) -> str:
    if (
        not isinstance(handoff_id, str)
        or not _HANDOFF_ID_RE.fullmatch(handoff_id)
        or ".." in handoff_id
    ):
        err = SmartCompactError(
            f"Invalid handoff_id {handoff_id!r}: must match ^[A-Za-z0-9][A-Za-z0-9._-]{{0,127}}$ with no '..'."
        )
        err.code = "INVALID_HANDOFF_ID"  # type: ignore[attr-defined]
        raise err
    return handoff_id


def _assert_not_global_config(target_path: Path, label: str) -> Path:
    resolved = target_path.resolve()
    if _is_global_config_path(resolved):
        err = SmartCompactError(
            f"Refusing to use global Antigravity config path for {label}: {resolved}"
        )
        err.code = "FORBIDDEN_GLOBAL_CONFIG_PATH"  # type: ignore[attr-defined]
        raise err
    return resolved


def _reject_symlink_reparse(target: Path, expected_parent: Path, label: str) -> None:
    """Reject `target` if it is a symlink or Windows reparse point that escapes `expected_parent`."""
    if target.exists() or os.path.islink(str(target)):
        # Check Python-level symlink
        if os.path.islink(str(target)):
            err = SmartCompactError(
                f"{label} path is a symlink, which could escape store_dir: {target}"
            )
            err.code = "SYMLINK_ESCAPE"  # type: ignore[attr-defined]
            raise err
        # Check Windows FILE_ATTRIBUTE_REPARSE_POINT (0x0400) if on Windows
        if hasattr(os.stat(str(target)), "st_file_attributes"):
            attrs = os.stat(str(target)).st_file_attributes  # type: ignore[attr-defined]
            if attrs & 0x0400:  # FILE_ATTRIBUTE_REPARSE_POINT
                err = SmartCompactError(
                    f"{label} path has REPARSE_POINT attribute, which could escape store_dir: {target}"
                )
                err.code = "REPARSE_POINT_ESCAPE"  # type: ignore[attr-defined]
                raise err
        # Verify resolved path is still under expected_parent
        if not _is_subpath_or_equal(target.resolve(), expected_parent):
            err = SmartCompactError(
                f"{label} resolves outside expected parent ({expected_parent}): {target.resolve()}"
            )
            err.code = "PATH_ESCAPE"  # type: ignore[attr-defined]
            raise err


def _assert_export_outside_store(export_target: Path, store_dir: Path, label: str) -> None:
    """Block export_target inside store_dir. Allow export_dir to be an ancestor of store_dir
    (e.g. workspace root) as long as the final export_path itself is outside store_dir."""
    if _is_subpath_or_equal(export_target, store_dir):
        err = SmartCompactError(
            f"{label} ({export_target.resolve()}) must not be inside or equal to store_dir "
            f"({store_dir.resolve()}) so plaintext capabilities never touch store_dir."
        )
        err.code = "INVALID_EXPORT_PATH"  # type: ignore[attr-defined]
        raise err


def _write_text_fsync(target_path: Path, text: str) -> None:
    target_path.parent.mkdir(parents=True, exist_ok=True)
    data = text.encode("utf-8")
    fd = os.open(str(target_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        view = memoryview(data)
        written = 0
        while written < len(view):
            written += os.write(fd, view[written:])
        os.fsync(fd)
    finally:
        os.close(fd)


def _build_source_metadata(
    compact_path: Optional[Path],
    full_path: Optional[Path],
    workspace_root: Optional[Path],
    include_thinking: bool,
) -> dict[str, Any]:
    return {
        "compact_path": str(compact_path.resolve()) if compact_path is not None else None,
        "full_path": str(full_path.resolve()) if full_path is not None else None,
        "workspace_root": str(workspace_root.resolve()) if workspace_root is not None else None,
        "include_thinking": bool(include_thinking),
        "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }


def _seal_verify_and_export(
    *,
    store_dir: Path,
    export_dir: Path,
    handoff_id: str,
    capability: str,
    capability_sha256: str,
    records: list[ArchivedRecord],
    ledger_template_md: str,
    source_metadata: dict[str, Any],
    register_workspace: bool = True,
) -> dict[str, Any]:
    _validate_handoff_id(handoff_id)
    resolved_store = _assert_not_global_config(Path(store_dir), "store_dir")
    resolved_export = _assert_not_global_config(Path(export_dir), "export_dir")
    _assert_export_outside_store(resolved_export, resolved_store, "export_dir")

    export_path = (resolved_export / f"STATE_LEDGER_{handoff_id}.md").resolve()
    _assert_not_global_config(export_path, "export_path")
    _assert_export_outside_store(export_path, resolved_store, "export_path")
    if export_path.parent != resolved_export:
        raise SmartCompactError(f"Export path escaped export_dir: {export_path}")

    if CAPABILITY_PLACEHOLDER not in ledger_template_md:
        raise SmartCompactError(
            f"Ledger template for {handoff_id} is missing CAPABILITY_PLACEHOLDER"
        )

    # Mandatory pre-seal budget gate on exact exported markdown (with real capability injected)
    preview_exported_md = ledger_template_md.replace(CAPABILITY_PLACEHOLDER, capability)
    estimated_tokens = estimate_tokens_v1(preview_exported_md)
    if estimated_tokens > TOTAL_BUDGET_TOKENS:
        raise BudgetExceededError(
            f"Exported STATE_LEDGER estimated tokens ({estimated_tokens}) exceeds hard budget "
            f"({TOTAL_BUDGET_TOKENS}); refusing to seal package '{handoff_id}'."
        )

    if (resolved_store / handoff_id / "PUBLISHED.seal").exists():
        raise PackageAlreadySealedError(
            f"Package '{handoff_id}' is already sealed; refusing to overwrite."
        )

    # Pre-validate export_dir writability & target non-existence BEFORE sealing so export cannot strand package
    if resolved_export.exists() and not resolved_export.is_dir():
        raise SmartCompactError(
            f"export_dir exists and is not a directory: {resolved_export}"
        )
    resolved_export.mkdir(parents=True, exist_ok=True)
    if not os.access(resolved_export, os.W_OK):
        raise SmartCompactError(f"export_dir is not writable: {resolved_export}")
    if export_path.exists():
        raise SmartCompactError(
            f"Export target already exists (append-only policy): {export_path}"
        )

    resolved_store.mkdir(parents=True, exist_ok=True)

    seal_package(
        store_dir=resolved_store,
        handoff_id=handoff_id,
        records=records,
        ledger_template_md=ledger_template_md,
        capability_sha256=capability_sha256,
        source_metadata=source_metadata,
    )

    # Mandatory read-side verification barrier before releasing plaintext capability outside store
    verify_and_open_package(
        store_dir=resolved_store,
        handoff_id=handoff_id,
        capability=capability,
    )

    export_ledger_with_capability(
        store_dir=resolved_store,
        handoff_id=handoff_id,
        capability=capability,
        export_path=export_path,
    )

    exported_text = export_path.read_text(encoding="utf-8")
    final_tokens = estimate_tokens_v1(exported_text)

    ws_root_str = source_metadata.get("workspace_root") if isinstance(source_metadata, dict) else None
    if register_workspace and isinstance(ws_root_str, str) and ws_root_str.strip():
        try:
            ws_norm = os.path.normcase(str(Path(ws_root_str.strip()).resolve()))
            ws_key = hashlib.sha256(ws_norm.encode("utf-8")).hexdigest()[:24]
            src_conv = "manual_cli"
            c_path_str = source_metadata.get("compact_path")
            if isinstance(c_path_str, str) and c_path_str:
                c_parts = Path(c_path_str).parts
                if len(c_parts) >= 4 and c_parts[-2] == "logs" and c_parts[-3] == ".system_generated":
                    src_conv = c_parts[-4]
            events_dir = resolved_store / "_hook_events"
            events_dir.mkdir(parents=True, exist_ok=True)
            handoff_event = {
                "handoff_id": handoff_id,
                "export_path": str(export_path),
                "estimated_tokens": final_tokens,
                "record_count": len(records),
                "source_conversation_id": src_conv,
                "workspace_key": ws_key,
                "trigger_reason": "cli_seal_export",
                "created_ts": time.time(),
            }
            line_bytes = (
                json.dumps(handoff_event, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
                + "\n"
            ).encode("utf-8")
            with open(events_dir / "workspace_handoffs.jsonl", "ab") as fh:
                fh.write(line_bytes)
                fh.flush()
                os.fsync(fh.fileno())
        except OSError:
            pass

    return {
        "handoff_id": handoff_id,
        "export_path": str(export_path),
        "store_dir": str(resolved_store),
        "estimated_tokens": final_tokens,
        "record_count": len(records),
    }


def run_package(
    *,
    compact_path: Path,
    full_path: Optional[Path] = None,
    store_dir: Path = DEFAULT_STORE_DIR,
    export_dir: Path = DEFAULT_EXPORT_DIR,
    workspace_root: Optional[Path] = None,
    include_thinking: bool = False,
    summary_text: str = "",
    handoff_id: Optional[str] = None,
    register_workspace: bool = True,
) -> dict[str, Any]:
    """One-shot build, budget-verify, seal, verify, and export `STATE_LEDGER_<handoff_id>.md`."""
    resolved_store = _assert_not_global_config(Path(store_dir), "store_dir")
    resolved_export = _assert_not_global_config(Path(export_dir), "export_dir")
    _assert_export_outside_store(resolved_export, resolved_store, "export_dir")

    gen_id, capability, capability_sha256 = generate_handoff_credentials()
    effective_handoff_id = _validate_handoff_id(handoff_id if handoff_id else gen_id)

    records = parse_session_logs(
        compact_path=Path(compact_path),
        full_path=Path(full_path) if full_path is not None else None,
        handoff_id=effective_handoff_id,
        include_thinking=include_thinking,
    )

    ledger_template_md = build_ledger_template(
        handoff_id=effective_handoff_id,
        records=records,
        workspace_root=Path(workspace_root) if workspace_root is not None else None,
        extra_summary=summary_text,
    )

    source_metadata = _build_source_metadata(
        compact_path=Path(compact_path),
        full_path=Path(full_path) if full_path is not None else None,
        workspace_root=Path(workspace_root) if workspace_root is not None else None,
        include_thinking=include_thinking,
    )

    return _seal_verify_and_export(
        store_dir=resolved_store,
        export_dir=resolved_export,
        handoff_id=effective_handoff_id,
        capability=capability,
        capability_sha256=capability_sha256,
        records=records,
        ledger_template_md=ledger_template_md,
        source_metadata=source_metadata,
        register_workspace=register_workspace,
    )


def run_build_draft(
    *,
    compact_path: Path,
    full_path: Optional[Path] = None,
    store_dir: Path = DEFAULT_STORE_DIR,
    export_dir: Path = DEFAULT_EXPORT_DIR,
    workspace_root: Optional[Path] = None,
    include_thinking: bool = False,
    summary_text: str = "",
    handoff_id: Optional[str] = None,
    draft_dir: Optional[Path] = None,
) -> dict[str, Any]:
    """Stage an unsealed draft under `<store_dir>/_drafts/<handoff_id>` with zero plaintext capability."""
    resolved_store = _assert_not_global_config(Path(store_dir), "store_dir")
    resolved_export = _assert_not_global_config(Path(export_dir), "export_dir")
    _assert_export_outside_store(resolved_export, resolved_store, "export_dir")

    gen_id, _, _ = generate_handoff_credentials()
    effective_handoff_id = _validate_handoff_id(handoff_id if handoff_id else gen_id)

    if draft_dir is not None:
        target_draft_dir = _assert_not_global_config(Path(draft_dir), "draft_dir")
    else:
        drafts_root = (resolved_store / "_drafts").resolve()
        # Reject symlink/reparse _drafts escaping resolved_store
        _reject_symlink_reparse(drafts_root, resolved_store, "_drafts")
        target_draft_dir = (drafts_root / effective_handoff_id).resolve()
        if target_draft_dir.parent != drafts_root:
            raise SmartCompactError(
                f"Draft directory escaped _drafts root: {target_draft_dir}"
            )
        _assert_not_global_config(target_draft_dir, "draft_dir")

    if target_draft_dir.exists():
        raise SmartCompactError(
            f"Draft directory already exists (append-only policy): {target_draft_dir}"
        )

    records = parse_session_logs(
        compact_path=Path(compact_path),
        full_path=Path(full_path) if full_path is not None else None,
        handoff_id=effective_handoff_id,
        include_thinking=include_thinking,
    )

    ledger_template_md = build_ledger_template(
        handoff_id=effective_handoff_id,
        records=records,
        workspace_root=Path(workspace_root) if workspace_root is not None else None,
        extra_summary=summary_text,
    )

    target_draft_dir.parent.mkdir(parents=True, exist_ok=True)
    os.mkdir(target_draft_dir)

    records_jsonl = "".join(
        json.dumps(rec.to_dict(), sort_keys=True, separators=(",", ":"), ensure_ascii=False) + "\n"
        for rec in records
    )
    records_path = target_draft_dir / "draft_records.jsonl"
    template_path = target_draft_dir / "STATE_LEDGER.template.md"
    meta_path = target_draft_dir / "draft_meta.json"

    source_metadata = _build_source_metadata(
        compact_path=Path(compact_path),
        full_path=Path(full_path) if full_path is not None else None,
        workspace_root=Path(workspace_root) if workspace_root is not None else None,
        include_thinking=include_thinking,
    )
    draft_meta = {
        "handoff_id": effective_handoff_id,
        "store_dir": str(resolved_store),
        "export_dir": str(resolved_export),
        "record_count": len(records),
        "source_metadata": source_metadata,
    }

    _write_text_fsync(records_path, records_jsonl)
    _write_text_fsync(template_path, ledger_template_md)
    _write_text_fsync(
        meta_path,
        json.dumps(draft_meta, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
    )

    return {
        "handoff_id": effective_handoff_id,
        "draft_dir": str(target_draft_dir),
        "template_path": str(template_path),
        "store_dir": str(resolved_store),
        "export_dir": str(resolved_export),
        "estimated_tokens": estimate_tokens_v1(ledger_template_md),
        "record_count": len(records),
    }


def _parse_jsonl_records_lf_only(raw_text: str) -> list[ArchivedRecord]:
    """Split strictly on `\\n` (never `str.splitlines()`, which splits U+2028/U+2029 inside JSON)."""
    parsed: list[ArchivedRecord] = []
    for idx, line in enumerate(raw_text.split("\n"), start=1):
        if line.endswith("\r"):
            line = line[:-1]
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError as exc:
            raise SmartCompactError(
                f"Corrupt JSON record at draft_records.jsonl line {idx}: {exc}"
            ) from exc
        parsed.append(ArchivedRecord.from_dict(obj))
    return parsed


def run_finalize(
    *,
    handoff_id: Optional[str] = None,
    draft_dir: Optional[Path] = None,
    template_path: Optional[Path] = None,
    compact_path: Optional[Path] = None,
    full_path: Optional[Path] = None,
    store_dir: Path = DEFAULT_STORE_DIR,
    export_dir: Optional[Path] = None,
    workspace_root: Optional[Path] = None,
    include_thinking: bool = False,
    summary_text: str = "",
) -> dict[str, Any]:
    """Finalize a staged draft (or direct log input), enforcing <= 3,500 tokens BEFORE sealing."""
    resolved_store = _assert_not_global_config(Path(store_dir), "store_dir")
    if handoff_id is not None:
        _validate_handoff_id(handoff_id)

    if draft_dir is not None or handoff_id is not None:
        if draft_dir is not None:
            resolved_draft = _assert_not_global_config(Path(draft_dir), "draft_dir")
        else:
            assert handoff_id is not None
            drafts_root = (resolved_store / "_drafts").resolve()
            # Reject symlink/reparse _drafts escaping resolved_store
            _reject_symlink_reparse(drafts_root, resolved_store, "_drafts")
            resolved_draft = (drafts_root / handoff_id).resolve()
            if resolved_draft.parent != drafts_root:
                raise SmartCompactError(
                    f"Draft directory escaped _drafts root: {resolved_draft}"
                )

        if resolved_draft.is_dir():
            meta_path = resolved_draft / "draft_meta.json"
            records_path = resolved_draft / "draft_records.jsonl"
            default_tpl_path = resolved_draft / "STATE_LEDGER.template.md"

            if not meta_path.is_file() or not records_path.is_file():
                raise SmartCompactError(f"Incomplete draft directory: {resolved_draft}")

            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            draft_meta_handoff_id = str(meta.get("handoff_id") or "")
            # Reject --handoff-id that disagrees with draft_meta["handoff_id"]
            if handoff_id is not None and draft_meta_handoff_id and handoff_id != draft_meta_handoff_id:
                err = SmartCompactError(
                    f"--handoff-id '{handoff_id}' disagrees with draft_meta handoff_id "
                    f"'{draft_meta_handoff_id}'; refusing to finalize with mismatched identity."
                )
                err.code = "HANDOFF_ID_MISMATCH"  # type: ignore[attr-defined]
                raise err
            effective_handoff_id = _validate_handoff_id(
                str(handoff_id or draft_meta_handoff_id or "")
            )

            if (resolved_store / effective_handoff_id / "PUBLISHED.seal").exists():
                raise PackageAlreadySealedError(
                    f"Package '{effective_handoff_id}' is already sealed; refusing repeat finalize."
                )

            records = _parse_jsonl_records_lf_only(
                records_path.read_text(encoding="utf-8")
            )
            if "record_count" in meta and int(meta["record_count"]) != len(records):
                raise SmartCompactError(
                    f"Draft record_count mismatch: expected {meta['record_count']}, parsed {len(records)}"
                )

            tpl_file = (
                Path(template_path).resolve()
                if template_path is not None
                else default_tpl_path
            )
            ledger_template_md = tpl_file.read_text(encoding="utf-8")

            if summary_text and summary_text.strip():
                redacted_sum, _ = redact_secrets(summary_text.strip())
                ledger_template_md = (
                    ledger_template_md.rstrip("\n")
                    + "\n\n### Finalize Summary\n"
                    + f"- {redacted_sum}\n"
                )

            raw_export_dir = (
                Path(export_dir)
                if export_dir is not None
                else Path(meta.get("export_dir") or DEFAULT_EXPORT_DIR)
            )
            effective_export_dir = _assert_not_global_config(raw_export_dir, "export_dir")
            _assert_export_outside_store(effective_export_dir, resolved_store, "export_dir")
            source_metadata = dict(meta.get("source_metadata") or {})

            _, capability, capability_sha256 = generate_handoff_credentials()
            return _seal_verify_and_export(
                store_dir=resolved_store,
                export_dir=effective_export_dir,
                handoff_id=effective_handoff_id,
                capability=capability,
                capability_sha256=capability_sha256,
                records=records,
                ledger_template_md=ledger_template_md,
                source_metadata=source_metadata,
            )

        if compact_path is None:
            if handoff_id and (resolved_store / handoff_id / "PUBLISHED.seal").exists():
                raise PackageAlreadySealedError(
                    f"Package '{handoff_id}' is already sealed; refusing repeat finalize."
                )
            raise SmartCompactError(
                f"Draft directory not found at {resolved_draft} and no --compact-path provided."
            )

    if compact_path is None:
        raise SmartCompactError(
            "finalize requires either --handoff-id / --draft-dir (from build-draft) or --compact-path."
        )

    effective_export_dir = _assert_not_global_config(
        Path(export_dir) if export_dir is not None else DEFAULT_EXPORT_DIR,
        "export_dir",
    )
    _assert_export_outside_store(effective_export_dir, resolved_store, "export_dir")

    if template_path is not None:
        gen_id, capability, capability_sha256 = generate_handoff_credentials()
        effective_handoff_id = _validate_handoff_id(handoff_id if handoff_id else gen_id)
        if (resolved_store / effective_handoff_id / "PUBLISHED.seal").exists():
            raise PackageAlreadySealedError(
                f"Package '{effective_handoff_id}' is already sealed; refusing repeat finalize."
            )
        records = parse_session_logs(
            compact_path=Path(compact_path),
            full_path=Path(full_path) if full_path is not None else None,
            handoff_id=effective_handoff_id,
            include_thinking=include_thinking,
        )
        ledger_template_md = Path(template_path).read_text(encoding="utf-8")
        if summary_text and summary_text.strip():
            redacted_sum, _ = redact_secrets(summary_text.strip())
            ledger_template_md = (
                ledger_template_md.rstrip("\n")
                + "\n\n### Finalize Summary\n"
                + f"- {redacted_sum}\n"
            )
        source_metadata = _build_source_metadata(
            compact_path=Path(compact_path),
            full_path=Path(full_path) if full_path is not None else None,
            workspace_root=Path(workspace_root) if workspace_root is not None else None,
            include_thinking=include_thinking,
        )
        return _seal_verify_and_export(
            store_dir=resolved_store,
            export_dir=effective_export_dir,
            handoff_id=effective_handoff_id,
            capability=capability,
            capability_sha256=capability_sha256,
            records=records,
            ledger_template_md=ledger_template_md,
            source_metadata=source_metadata,
        )

    return run_package(
        compact_path=Path(compact_path),
        full_path=Path(full_path) if full_path is not None else None,
        store_dir=resolved_store,
        export_dir=effective_export_dir,
        workspace_root=Path(workspace_root) if workspace_root is not None else None,
        include_thinking=include_thinking,
        summary_text=summary_text,
        handoff_id=handoff_id,
    )


def _add_common_source_args(sub: argparse.ArgumentParser, compact_required: bool) -> None:
    sub.add_argument(
        "--compact-path",
        type=Path,
        required=compact_required,
        default=None,
        help="Path to session transcript.jsonl",
    )
    sub.add_argument(
        "--full-path",
        type=Path,
        default=None,
        help="Optional path to session transcript_full.jsonl",
    )
    sub.add_argument(
        "--store-dir",
        type=Path,
        default=DEFAULT_STORE_DIR,
        help="Append-only package store directory (defaults to <repo>/.store)",
    )
    sub.add_argument(
        "--export-dir",
        type=Path,
        default=None,
        help="Directory for exported STATE_LEDGER_<handoff_id>.md (defaults to <repo>/.exports)",
    )
    sub.add_argument(
        "--workspace-root",
        type=Path,
        default=None,
        help="Optional workspace root for safe package-time file hashing and git status",
    )
    sub.add_argument(
        "--include-thinking",
        action="store_true",
        default=False,
        help="Opt-in to retain model thinking fields in archived records",
    )
    sub.add_argument(
        "--summary-text",
        type=str,
        default="",
        help="Optional handoff summary note",
    )
    sub.add_argument(
        "--handoff-id",
        type=str,
        default=None,
        help="Optional explicit handoff_id",
    )


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="smart-compact",
        description="Antigravity Smart Compact v3.1 — capability-sealed trajectory handoff packager.",
    )
    subparsers = parser.add_subparsers(dest="subcommand", required=True)

    p_pkg = subparsers.add_parser(
        "package",
        help="One-shot parse, compress, budget-verify, seal, and export STATE_LEDGER_<handoff_id>.md",
    )
    _add_common_source_args(p_pkg, compact_required=True)

    p_draft = subparsers.add_parser(
        "build-draft",
        help="Stage an unsealed draft template and archived records under <store-dir>/_drafts/<handoff_id>",
    )
    _add_common_source_args(p_draft, compact_required=True)
    p_draft.add_argument(
        "--draft-dir",
        type=Path,
        default=None,
        help="Optional explicit draft directory path",
    )

    p_fin = subparsers.add_parser(
        "finalize",
        help="Verify <= 3,500 token budget with injected capability, seal package, and export STATE_LEDGER",
    )
    _add_common_source_args(p_fin, compact_required=False)
    p_fin.add_argument(
        "--draft-dir",
        type=Path,
        default=None,
        help="Draft directory created by build-draft",
    )
    p_fin.add_argument(
        "--template-path",
        type=Path,
        default=None,
        help="Optional path to customized STATE_LEDGER.template.md",
    )

    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    _ensure_utf8_stdio()
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    try:
        if args.subcommand == "package":
            result = run_package(
                compact_path=args.compact_path,
                full_path=args.full_path,
                store_dir=args.store_dir,
                export_dir=args.export_dir if args.export_dir is not None else DEFAULT_EXPORT_DIR,
                workspace_root=args.workspace_root,
                include_thinking=args.include_thinking,
                summary_text=args.summary_text,
                handoff_id=args.handoff_id,
            )
        elif args.subcommand == "build-draft":
            result = run_build_draft(
                compact_path=args.compact_path,
                full_path=args.full_path,
                store_dir=args.store_dir,
                export_dir=args.export_dir if args.export_dir is not None else DEFAULT_EXPORT_DIR,
                workspace_root=args.workspace_root,
                include_thinking=args.include_thinking,
                summary_text=args.summary_text,
                handoff_id=args.handoff_id,
                draft_dir=args.draft_dir,
            )
        elif args.subcommand == "finalize":
            result = run_finalize(
                handoff_id=args.handoff_id,
                draft_dir=args.draft_dir,
                template_path=args.template_path,
                compact_path=args.compact_path,
                full_path=args.full_path,
                store_dir=args.store_dir,
                export_dir=args.export_dir,
                workspace_root=args.workspace_root,
                include_thinking=args.include_thinking,
                summary_text=args.summary_text,
            )
        else:
            parser.error(f"Unknown subcommand: {args.subcommand}")
            return 2

        print(json.dumps(result, ensure_ascii=False), flush=True)
        return 0
    except BudgetExceededError as exc:
        err_payload = {
            "error": type(exc).__name__,
            "code": getattr(exc, "code", "BUDGET_EXCEEDED"),
            "message": str(exc),
        }
        print(json.dumps(err_payload, ensure_ascii=False), file=sys.stderr, flush=True)
        return 3
    except SmartCompactError as exc:
        err_payload = {
            "error": type(exc).__name__,
            "code": getattr(exc, "code", "SMART_COMPACT_ERROR"),
            "message": str(exc),
        }
        print(json.dumps(err_payload, ensure_ascii=False), file=sys.stderr, flush=True)
        return 2
    except Exception as exc:
        err_payload = {
            "error": type(exc).__name__,
            "code": "INTERNAL_ERROR",
            "message": str(exc),
        }
        print(json.dumps(err_payload, ensure_ascii=False), file=sys.stderr, flush=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
