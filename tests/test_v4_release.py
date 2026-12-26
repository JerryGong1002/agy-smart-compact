import json
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch
from zipfile import ZipFile

from scripts.release import build, switch, NAME, VERSION
from tests import make_test_run_dir, snapshot_tree


class ReleaseTest(TestCase):
    def test_switch_from_041_short_server_and_custom_store_guard(self):
        run = make_test_run_dir("release041")
        home = run / "isolated"
        packages = home / ".gemini/config/plugins"
        packages.mkdir(parents=True)
        active = packages / NAME
        (build(run / "build").parent / NAME).rename(active)
        meta = active / "plugin.json"
        old = json.loads(meta.read_bytes())
        old["version"] = "0.4.1"
        meta.write_text(json.dumps(old), encoding="utf-8")
        config = active / "mcp_config.json"
        original = config.read_bytes()
        with patch.object(Path, "home", return_value=home):
            config.write_bytes(original.replace(b"smart-compact-store", b"another-store"))
            with self.assertRaisesRegex(ValueError, "Custom store"):
                switch(home, "activate")
            config.write_bytes(original)
            before = snapshot_tree(active)
            saved = switch(home, "activate")
            self.assertEqual(before, snapshot_tree(saved))
            self.assertEqual(json.loads(meta.read_bytes())["version"], VERSION)
            switch(home, "rollback", saved)
            self.assertEqual(before, snapshot_tree(active))

    def test_offline_package_and_switch_revert_on_mock_home(self):
        run=make_test_run_dir("release")
        home=run/"isolated"
        root=home/".gemini"
        packages=root/"config/plugins"
        packages.mkdir(parents=True)
        active=packages/NAME
        archive=build(run/"build")
        self.assertEqual(archive.read_bytes(), build(run/"rebuild").read_bytes())
        with ZipFile(archive) as z:
            self.assertIsNone(z.testzip())
            manifest = json.loads(z.read("plugin.json"))
            self.assertEqual(manifest["version"], VERSION)
            self.assertIn(manifest["logo"], z.namelist())
            for module in (Path(__file__).resolve().parents[1]/"smart_compact").glob("*.py"):
                self.assertEqual(z.read("lib/smart_compact/"+module.name),module.read_bytes())
            self.assertIn("lib/smart_compact/continuity.py",z.namelist())
            self.assertFalse(any("ledger" in k.lower() or k.endswith(".jsonl") for k in z.namelist()))
        (archive.parent/NAME).rename(active)
        meta=active/"plugin.json"
        old=json.loads(meta.read_bytes())
        old["version"]="0.3.1"
        meta.write_text(json.dumps(old),encoding="utf-8")
        conf=active/"mcp_config.json"
        data=json.loads(conf.read_bytes())
        servers=data["mcpServers"]
        settings=servers.pop("recall")
        settings["args"][-1]=str(root/"antigravity/smart-compact-store")
        servers["agy-smart-compact-recall"]=settings
        conf.write_text(json.dumps(data),encoding="utf-8")
        before=snapshot_tree(active)
        saved=switch(home,"activate")
        self.assertEqual(before,snapshot_tree(saved))
        self.assertEqual(json.loads(meta.read_bytes())["version"],VERSION)
        preserved=switch(home,"rollback",saved)
        self.assertEqual(before,snapshot_tree(active))
        self.assertEqual(json.loads((preserved/"plugin.json").read_bytes())["version"],VERSION)
