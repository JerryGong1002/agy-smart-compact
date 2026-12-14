"""Storage defaults for source workspaces and the installed plugin."""
import os
from pathlib import Path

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


REPO_ROOT = Path(__file__).resolve().parent.parent
if _is_global_config_path(REPO_ROOT):
    DEFAULT_STORE_DIR = Path.home() / ".gemini" / "antigravity" / "smart-compact-store"
    DEFAULT_EXPORT_DIR = Path.home() / ".gemini" / "antigravity" / "smart-compact-exports"
else:
    DEFAULT_STORE_DIR = REPO_ROOT / ".store"
    DEFAULT_EXPORT_DIR = REPO_ROOT / ".exports"

