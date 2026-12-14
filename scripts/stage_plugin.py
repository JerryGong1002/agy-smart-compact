"""Workspace-first, non-truncating additive plugin staging utility for `agy-smart-compact`.

Defaults strictly to the isolated workspace plugin directory:
    <repo_root>/templates/plugins/agy-smart-compact

Refuses to write `target_plugin_dir` OR `store_dir` anywhere inside global
`~/.gemini/config` unless `--global-opt-in` is explicitly passed by a human
operator, and never truncates or deletes existing files (`O_CREAT | O_EXCL` with
identical-byte idempotence).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Optional, Sequence

REPO_ROOT = Path(__file__).resolve().parent.parent
WORKSPACE_PLUGIN_DIR = REPO_ROOT / "templates" / "plugins" / "agy-smart-compact"
DEFAULT_STORE_DIR = REPO_ROOT / ".store"


def _is_subpath_or_equal(candidate: Path, parent: Path) -> bool:
    c_norm = os.path.normcase(str(candidate.resolve()))
    p_norm = os.path.normcase(str(parent.resolve()))
    if c_norm == p_norm:
        return True
    sep_prefix = p_norm if p_norm.endswith(os.sep) else p_norm + os.sep
    return c_norm.startswith(sep_prefix)


def _is_global_config_path(target_path: Path) -> bool:
    resolved = target_path.resolve()
    home_cfg = (Path.home() / ".gemini" / "config").resolve()
    if _is_subpath_or_equal(resolved, home_cfg):
        return True
    posix_lower = resolved.as_posix().lower()
    return posix_lower.endswith("/.gemini/config") or "/.gemini/config/" in posix_lower


def _write_bytes_non_truncating(dst_file: Path, data: bytes, *, global_opt_in: bool = False) -> bool:
    """Create `dst_file` exclusively with `fsync`, or skip without opening if byte-identical."""
    # Per-file global-config guard: re-check every destination file
    if not global_opt_in and _is_global_config_path(dst_file.resolve()):
        raise PermissionError(
            f"Refusing to write file under global Antigravity config without '--global-opt-in': {dst_file.resolve()}"
        )
    dst_file.parent.mkdir(parents=True, exist_ok=True)
    if dst_file.exists():
        if dst_file.is_file() and dst_file.read_bytes() == data:
            return False
        raise FileExistsError(
            f"Append-only guard: refusing to overwrite or truncate existing file with differing bytes: {dst_file}"
        )

    fd = os.open(str(dst_file), os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_BINARY', 0), 0o600)
    try:
        view = memoryview(data)
        written = 0
        while written < len(view):
            written += os.write(fd, view[written:])
        os.fsync(fd)
    finally:
        os.close(fd)
    return True


def _copy_tree_additive(
    src_dir: Path, dst_dir: Path, skip_rel_posix: frozenset[str] = frozenset(),
    *, global_opt_in: bool = False,
) -> list[str]:
    staged: list[str] = []
    for root, dirs, files in os.walk(src_dir):
        dirs[:] = [d for d in dirs if d != "__pycache__"]
        rel_root = Path(root).relative_to(src_dir)
        target_root = dst_dir / rel_root
        # Per-directory global-config guard
        if not global_opt_in and _is_global_config_path(target_root.resolve()):
            raise PermissionError(
                f"Refusing to stage into global Antigravity config dir without '--global-opt-in': {target_root.resolve()}"
            )
        target_root.mkdir(parents=True, exist_ok=True)
        for fname in files:
            if fname.endswith((".pyc", ".pyo")):
                continue
            rel_file_posix = (rel_root / fname).as_posix()
            if rel_file_posix in skip_rel_posix:
                continue
            src_file = Path(root) / fname
            dst_file = target_root / fname
            _write_bytes_non_truncating(dst_file, src_file.read_bytes(), global_opt_in=global_opt_in)
            staged.append(str(dst_file))
    return staged


def stage_plugin(
    *,
    target_plugin_dir: Path = WORKSPACE_PLUGIN_DIR,
    store_dir: Path = DEFAULT_STORE_DIR,
    global_opt_in: bool = False,
    short_server_id: bool = False,
) -> dict[str, object]:
    resolved_target = target_plugin_dir.resolve()
    resolved_store = store_dir.resolve()

    # Enforce global-config guard on BOTH target_plugin_dir and store_dir BEFORE any mkdir/write!
    if not global_opt_in:
        if _is_global_config_path(resolved_target):
            raise PermissionError(
                f"Refusing to write target_plugin_dir under global Antigravity config '{resolved_target}' "
                "without explicit '--global-opt-in'."
            )
        if _is_global_config_path(resolved_store):
            raise PermissionError(
                f"Refusing to place store_dir under global Antigravity config '{resolved_store}' "
                "without explicit '--global-opt-in'."
            )

    if _is_subpath_or_equal(resolved_target, resolved_store) or _is_subpath_or_equal(
        resolved_store, resolved_target
    ):
        raise ValueError(
            f"target_plugin_dir ({resolved_target}) and store_dir ({resolved_store}) must be disjoint."
        )

    resolved_target.mkdir(parents=True, exist_ok=True)
    resolved_store.mkdir(parents=True, exist_ok=True)

    is_in_place_workspace = (
        os.path.normcase(str(resolved_target))
        == os.path.normcase(str(WORKSPACE_PLUGIN_DIR.resolve()))
    )

    staged_files: list[str] = []

    if not is_in_place_workspace:
        # Skip mcp_config.json during template copy so it is written once below via O_CREAT | O_EXCL
        staged_files.extend(
            _copy_tree_additive(
                WORKSPACE_PLUGIN_DIR,
                resolved_target,
                skip_rel_posix=frozenset({"mcp_config.json"}),
                global_opt_in=global_opt_in,
            )
        )
        src_pkg = REPO_ROOT / "smart_compact"
        if src_pkg.is_dir():
            staged_files.extend(
                _copy_tree_additive(src_pkg, resolved_target / "lib" / "smart_compact",
                                    global_opt_in=global_opt_in)
            )

    mcp_config_obj = {
        "mcpServers": {
            ("recall" if short_server_id else "agy-smart-compact-recall"): {
                "command": "python",
                "args": [
                    "-X",
                    "utf8",
                    "${PLUGIN_ROOT}/mcp/recall_mcp_server.py",
                    "--store-dir",
                    "${PLUGIN_ROOT}/../../../.store" if is_in_place_workspace and resolved_store == DEFAULT_STORE_DIR.resolve() else resolved_store.as_posix(),
                ],
                "env": {
                    "PYTHONUTF8": "1",
                    "PYTHONIOENCODING": "utf-8",
                },
            }
        }
    }
    mcp_cfg_path = resolved_target / "mcp_config.json"
    mcp_bytes = (json.dumps(mcp_config_obj, indent=2, ensure_ascii=False) + "\n").encode(
        "utf-8"
    )
    _write_bytes_non_truncating(mcp_cfg_path, mcp_bytes, global_opt_in=global_opt_in)
    if str(mcp_cfg_path) not in staged_files:
        staged_files.append(str(mcp_cfg_path))

    plugin_json_path = resolved_target / "plugin.json"
    skill_md_path = resolved_target / "skills" / "smart-compact" / "SKILL.md"
    skill_cli_path = (
        resolved_target / "skills" / "smart-compact" / "scripts" / "compact_cli.py"
    )
    for required in (plugin_json_path, mcp_cfg_path, skill_md_path, skill_cli_path):
        if not required.is_file():
            raise FileNotFoundError(f"Expected staged plugin artifact missing: {required}")

    return {
        "status": "ok",
        "target_plugin_dir": str(resolved_target),
        "store_dir": resolved_store.as_posix(),
        "workspace_isolated": (
            not _is_global_config_path(resolved_target)
            and not _is_global_config_path(resolved_store)
        ),
        "staged_file_count": len(staged_files),
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="stage_plugin",
        description="Stage agy-smart-compact plugin (defaults to workspace templates/plugins/agy-smart-compact).",
    )
    parser.add_argument(
        "--target-plugin-dir",
        type=Path,
        default=None,
        help="Target plugin directory (defaults to workspace templates/plugins/agy-smart-compact)",
    )
    parser.add_argument(
        "--store-dir",
        type=Path,
        default=DEFAULT_STORE_DIR,
        help="Resolved --store-dir written into mcp_config.json (defaults to <repo>/.store)",
    )
    parser.add_argument(
        "--global-opt-in",
        action="store_true",
        default=False,
        help="Explicit human opt-in required before writing anywhere under ~/.gemini/config",
    )
    parser.add_argument("--short-server-id", action="store_true", help="Use recall for new staging targets with short MCP name limits.")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    reconf = getattr(sys.stdout, "reconfigure", None)
    if callable(reconf):
        try:
            reconf(encoding="utf-8")
        except Exception:
            pass

    parser = build_parser()
    args = parser.parse_args(argv)

    if args.target_plugin_dir is not None:
        target_dir = args.target_plugin_dir
    elif args.global_opt_in:
        target_dir = Path.home() / ".gemini" / "config" / "plugins" / "agy-smart-compact"
    else:
        target_dir = WORKSPACE_PLUGIN_DIR

    try:
        summary = stage_plugin(
            target_plugin_dir=target_dir,
            store_dir=args.store_dir,
            global_opt_in=bool(args.global_opt_in),
            short_server_id=args.short_server_id,
        )
        print(json.dumps(summary, ensure_ascii=False), flush=True)
        return 0
    except Exception as exc:
        err = {"status": "error", "error": type(exc).__name__, "message": str(exc)}
        print(json.dumps(err, ensure_ascii=False), file=sys.stderr, flush=True)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
