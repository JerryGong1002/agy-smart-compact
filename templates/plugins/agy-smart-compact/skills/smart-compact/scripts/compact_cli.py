"""Skill-local CLI entry point (`skills/smart-compact/scripts/compact_cli.py`).

Locates the `smart_compact` engine regardless of current working directory and
defaults `--store-dir` to the exact path configured in `<plugin_root>/mcp_config.json`
when `--store-dir` is not explicitly supplied on the command line.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Optional, Sequence

_SUBCOMMANDS = frozenset({"package", "build-draft", "finalize"})


def _locate_plugin_root() -> Path:
    # Layout: <plugin_root>/skills/smart-compact/scripts/compact_cli.py
    return Path(__file__).resolve().parents[3]


def _ensure_engine_on_sys_path(plugin_root: Path) -> None:
    bundled_lib = plugin_root / "lib"
    if (bundled_lib / "smart_compact" / "__init__.py").is_file():
        if str(bundled_lib) not in sys.path:
            sys.path.insert(0, str(bundled_lib))
        return

    source_hint = plugin_root / "source_repo_root.txt"
    if source_hint.is_file():
        hinted = Path(source_hint.read_text(encoding="utf-8").strip())
        if (hinted / "smart_compact" / "__init__.py").is_file():
            if str(hinted) not in sys.path:
                sys.path.insert(0, str(hinted))
            return

    for parent in Path(__file__).resolve().parents:
        if (parent / "smart_compact" / "__init__.py").is_file():
            if str(parent) not in sys.path:
                sys.path.insert(0, str(parent))
            return


def _read_configured_store_dir(plugin_root: Path) -> Optional[str]:
    mcp_cfg_path = plugin_root / "mcp_config.json"
    if not mcp_cfg_path.is_file():
        return None
    try:
        cfg = json.loads(mcp_cfg_path.read_text(encoding="utf-8"))
        servers = cfg.get("mcpServers") or {}
        server_cfg = servers.get("agy-smart-compact-recall") or servers.get("recall")
        if server_cfg is None and servers:
            server_cfg = next(iter(servers.values()))
        if not isinstance(server_cfg, dict):
            return None
        args_list = server_cfg.get("args") or []
        for idx, token in enumerate(args_list):
            if token == "--store-dir" and idx + 1 < len(args_list):
                raw_val = str(args_list[idx + 1]).replace(
                    "${PLUGIN_ROOT}", plugin_root.as_posix()
                )
                return str(Path(raw_val).expanduser())
            if isinstance(token, str) and token.startswith("--store-dir="):
                raw_val = token.split("=", 1)[1].replace(
                    "${PLUGIN_ROOT}", plugin_root.as_posix()
                )
                return str(Path(raw_val).expanduser())
    except Exception:
        return None
    return None


def _inject_default_store_dir(argv: list[str], configured_store_dir: Optional[str]) -> list[str]:
    if not configured_store_dir:
        return argv
    if any(arg == "--store-dir" or arg.startswith("--store-dir=") for arg in argv):
        return argv
    for idx, token in enumerate(argv):
        if token in _SUBCOMMANDS:
            if any(h in argv[idx + 1 :] for h in ("-h", "--help")):
                return argv
            return argv[: idx + 1] + ["--store-dir", configured_store_dir] + argv[idx + 1 :]
    return argv


def main(argv: Optional[Sequence[str]] = None) -> int:
    plugin_root = _locate_plugin_root()
    _ensure_engine_on_sys_path(plugin_root)
    from smart_compact.cli import main as cli_main

    raw_args = list(sys.argv[1:] if argv is None else argv)
    configured_store = _read_configured_store_dir(plugin_root)
    effective_args = _inject_default_store_dir(raw_args, configured_store)
    return cli_main(effective_args)


if __name__ == "__main__":
    raise SystemExit(main())
