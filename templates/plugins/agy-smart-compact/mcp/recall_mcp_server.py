"""Self-locating plugin wrapper entry point for agy-smart-compact MCP recall server."""

from __future__ import annotations

from pathlib import Path
import sys


def _locate_engine_parent() -> Path:
    here = Path(__file__).resolve()
    # Layout: <plugin_root>/mcp/recall_mcp_server.py
    plugin_root = here.parents[1]

    bundled_lib = plugin_root / "lib"
    if (bundled_lib / "smart_compact" / "recall_mcp_server.py").is_file():
        return bundled_lib

    source_hint = plugin_root / "source_repo_root.txt"
    if source_hint.is_file():
        hinted = Path(source_hint.read_text(encoding="utf-8").strip())
        if (hinted / "smart_compact" / "recall_mcp_server.py").is_file():
            return hinted

    for ancestor in here.parents:
        if (ancestor / "smart_compact" / "recall_mcp_server.py").is_file():
            return ancestor

    # Fallback relative to <repo>/.agents/plugins/agy-smart-compact/mcp/recall_mcp_server.py
    if len(here.parents) >= 5:
        return here.parents[4]
    return here.parent


def _bootstrap_and_run() -> int:
    engine_parent = str(_locate_engine_parent())
    if engine_parent not in sys.path:
        sys.path.insert(0, engine_parent)
    from smart_compact.recall_mcp_server import main

    return main()


if __name__ == "__main__":
    raise SystemExit(_bootstrap_and_run())
