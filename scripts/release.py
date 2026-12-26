"""Build an offline bundle, or explicitly switch a verified local installation.

No network, no changes to an installation during build. Never run this during
an active Antigravity session. A stopped client can be restarted after a swap.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import sys
from zipfile import ZipFile, ZipInfo, ZIP_DEFLATED
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scripts.stage_plugin import stage_plugin
from smart_compact import __version__ as VERSION

NAME = "agy-smart-compact"
PREVIOUS = ("0.3.1", "0.4.1")


def build(base):
    base = Path(base).resolve()
    base.mkdir(parents=True, exist_ok=False)
    target = base / NAME
    # Stage in a private scratch tree; resolve the actual home only at runtime.
    stage_plugin(target_plugin_dir=target, store_dir=base / "store", short_server_id=True)
    checked(target, VERSION)
    cfg = target / "mcp_config.json"
    data = json.loads(cfg.read_bytes())
    data["mcpServers"]["recall"]["args"][-1] = "~/.gemini/antigravity/smart-compact-store"
    cfg.write_bytes((json.dumps(data, indent=2)+"\n").encode("utf-8"))
    archive = base / f"{NAME}-{VERSION}.zip"
    with ZipFile(archive,"x",compression=ZIP_DEFLATED) as zf:
        for file in sorted(target.rglob("*")):
            if file.is_file() and "__pycache__" not in file.parts:
                # Normalize timestamps and permissions across fresh checkouts.
                member = ZipInfo(file.relative_to(target).as_posix())
                member.create_system = 3
                member.external_attr = 0o100644 << 16
                zf.writestr(member, file.read_bytes(), compress_type=ZIP_DEFLATED)
    return archive


def checked(folder, expected):
    folder = Path(folder)
    if (not folder.is_dir() or folder.is_symlink() or getattr(folder, "is_junction", lambda: False)()
            or folder.resolve() != folder):
        raise ValueError("Expected a direct local plugin directory")
    meta = json.loads((folder/"plugin.json").read_bytes())
    allowed = (expected,) if isinstance(expected, str) else expected
    if meta["name"] != NAME or meta["version"] not in allowed:
        raise ValueError("Unexpected plugin identity/version")
    for path in ("hooks.json", "lib/smart_compact/auto_hook.py", "mcp_config.json"):
        if not (folder / path).is_file():
            raise ValueError("Incomplete plugin")
    return folder


def swap(active, next_dir, backup):
    """Same volume, no overwrites; restore original on interrupted activation."""
    if (backup.exists() or backup.is_symlink() or backup.resolve()!=backup
            or active.name!=NAME or next_dir.name!=NAME or active in next_dir.parents
            or next_dir in active.parents or active in backup.parents
            or len({active.drive, next_dir.drive, backup.drive}) != 1):
        raise ValueError("Refusing ambiguous paths or cross-volume switch")
    active.rename(backup)
    try:
        next_dir.rename(active)
    except BaseException:
        if not active.exists():
            backup.rename(active)
        raise


def switch(home, action, previous=None):
    root = (Path(home)/".gemini").resolve(strict=True)
    plugins = (root/"config/plugins").resolve(strict=True)
    if plugins != root/"config/plugins":
        raise ValueError("Unexpected plugin root")
    current = checked(plugins/NAME, PREVIOUS if action=="activate" else VERSION)
    backups = root/"antigravity"/"smart-compact-releases"
    if backups.resolve()!=backups:
        raise ValueError("Unexpected release root")
    if action=="rollback":
        source = Path(previous).resolve(strict=True)
        if source.parent.parent!=backups or source.name!=NAME:
            raise ValueError("Rollback requires the exact backup printed by activate")
        candidate = checked(source, PREVIOUS)
    else:
        cfg = json.loads((current/"mcp_config.json").read_bytes())
        servers = cfg["mcpServers"]
        server = servers.get("recall") or servers.get("agy-smart-compact-recall")
        if not server or len(servers) != 1:
            raise ValueError("Unexpected recall configuration")
        args = server["args"]
        original = Path(args[args.index("--store-dir")+1])
        if original.parts[:1] == ("~",):
            original = Path(home).joinpath(*original.parts[1:])
        original = original.resolve()
        if original != root/"antigravity"/"smart-compact-store":
            raise ValueError("Custom store configured; keep manual deployment")
    run_dir = backups/uuid.uuid4().hex
    run_dir.mkdir(parents=True,exist_ok=False)
    if action=="activate":
        archive = build(run_dir/"staged")
        candidate = checked(archive.parent/NAME, VERSION)
    backup = run_dir/NAME
    print("Backup destination:", backup, flush=True)
    swap(current, candidate, backup)
    return backup


if __name__=="__main__":
    command=argparse.ArgumentParser(description=__doc__)
    commands=command.add_subparsers(dest="action", required=True)
    commands.add_parser("build").add_argument("out",type=Path)
    for name in ("activate","rollback"):
        parser=commands.add_parser(name)
        parser.add_argument("--global-opt-in",action="store_true",required=True)
        if name=="rollback":
            parser.add_argument("backup",type=Path)
    args=command.parse_args()
    if args.action=="build":
        archive=build(args.out)
        print(archive,hashlib.sha256(archive.read_bytes()).hexdigest())
    else:
        switch(Path.home(),args.action,getattr(args,"backup",None))
