import json
from pathlib import Path
from unittest import TestCase
from zipfile import ZipFile

from scripts.release import build, switch, NAME
from tests import make_test_run_dir, snapshot_tree


class ReleaseTest(TestCase):
    def test_offline_package_and_switch_revert_on_mock_home(self):
        run=make_test_run_dir("release")
        home=run/"isolated"
        root=home/".gemini"
        packages=root/"config/plugins"
        packages.mkdir(parents=True)
        active=packages/NAME
        archive=build(run/"build")
        with ZipFile(archive) as z:
            self.assertIsNone(z.testzip())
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
        self.assertEqual(json.loads(meta.read_bytes())["version"],"0.4.1")
        preserved=switch(home,"rollback",saved)
        self.assertEqual(before,snapshot_tree(active))
        self.assertEqual(json.loads((preserved/"plugin.json").read_bytes())["version"],"0.4.1")
