"""Self-locating plugin lifecycle hook wrapper (`<plugin_root>/hooks/auto_compact_hook.py`).

Automatically resolves `--store-dir` from `<plugin_root>/mcp_config.json` and delegates
`PreInvocation`, `SessionStart`, and `Stop` events to `smart_compact.auto_hook.main()`.
"""

from __future__ import annotations

import json
from pathlib import Path
import sys
from typing import Optional, Sequence


def _locate_plugin_root() -> Path:
    # Layout: <plugin_root>/hooks/auto_compact_hook.py
    return Path(__file__).resolve().parents[1]


def _ensure_engine_on_sys_path(plugin_root: Path) -> None:
    bundled_lib = plugin_root / "lib"
    if (bundled_lib / "smart_compact" / "__init__.py").is_file():
        if str(bundled_lib) not in sys.path:
            sys.path.insert(0, str(bundled_lib))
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


def main(argv: Optional[Sequence[str]] = None) -> int:
    plugin_root = _locate_plugin_root()
    _ensure_engine_on_sys_path(plugin_root)
    from smart_compact.auto_hook import main as hook_main

    raw_args = list(sys.argv[1:] if argv is None else argv)
    configured_store = _read_configured_store_dir(plugin_root)
    if configured_store and not any(
        a == "--store-dir" or a.startswith("--store-dir=") for a in raw_args
    ):
        raw_args = ["--store-dir", configured_store] + raw_args
        if not any(
            a == "--export-dir" or a.startswith("--export-dir=") for a in raw_args
        ):
            store_path = Path(configured_store).resolve()
            if store_path.name == "smart-compact-store":
                export_path = store_path.parent / "smart-compact-exports"
            else:
                export_path = store_path.parent / ".exports"
            raw_args = ["--export-dir", str(export_path)] + raw_args

    return hook_main(raw_args)


if __name__ == "__main__":
    raise SystemExit(main())
