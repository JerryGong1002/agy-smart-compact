"""Small offline reproduction of ten rounds of task and configuration changes.

No model calls or bulk filler. Test what the two messages would expose to the
host before each checkpoint. A prior model answer is included as stale evidence.
"""
import json
import re
from unittest import TestCase

from smart_compact.lifecycle import _prepare
from smart_compact.trajectory_compressor import estimate_tokens_v1
from tests import make_test_run_dir


class CheckpointSequence(TestCase):
    def test_active_state_across_ten_rounds(self):
        root = make_test_run_dir("state_sequence")
        compact, full = root / "transcript.jsonl", root / "transcript_full.jsonl"
        step = 0

        def add(kind, text):
            nonlocal step
            role = {"USER_INPUT": "USER_EXPLICIT", "PLANNER_RESPONSE": "MODEL",
                    "CHECKPOINT": "SYSTEM", "SYSTEM_MESSAGE": "SYSTEM_SDK"}[kind]
            row = dict(step_index=step, source=role, type=kind, status="DONE", content=text)
            for path in (compact, full):
                if path == full and kind in ("PLANNER_RESPONSE", "CHECKPOINT"):
                    row["response_id"] = f"response-{step}"
                with path.open("ab") as f:
                    f.write(json.dumps(row, ensure_ascii=False).encode() + b"\n")
            step += 1

        tasks = {
            "CORAL21": "验证 CORAL21", "STONE17": "导出 STONE17",
            "SLOPE22": "核对 SLOPE22", "PLUME74": "复查 PLUME74",
            "OPAL33": "检查 OPAL33 偏差", "LARCH87": "抽查 LARCH87",
            "GRAPE27": "抽验 GRAPE27", "SALT88": "验证 SALT88",
        }
        # Each round closes one item and opens or reopens another.
        rounds = (
            ("TIDAL92", "PALM63", "BASIN97", "CORAL21", "OPAL33"),
            ("FROST26", "RUBY83", "JADE29", "SLOPE22", "LARCH87"),
            ("GREEN53", "ASTER81", "ACORN45", "OPAL33", "GRAPE27"),
            ("AQUA56", "PINE20", "ROSE38", "LARCH87", "SALT88"),
            ("COVE52", "PEBBLE49", "WILLOW37", "PLUME74", "OPAL33"),
            ("DAWN26", "FERN58", "CHERRY11", "SALT88", "PLUME74"),
            ("HILL79", "SOIL15", "APPLE86", "OPAL33", "SLOPE22"),
            ("VALLEY32", "ELM66", "GLOW12", "GRAPE27", "SALT88"),
            ("CREEK57", "GULL35", "PEAR56", "SLOPE22", "STONE17"),
            ("OAK99", "BAY73", "MINT61", "CORAL21", "LARCH87"),
        )
        add("USER_INPUT", "目标：复核 IRIS71 水样。必须保留 BIRCH31 原表。禁止外发 CEDAR72。"
            "只读 DELTA19。部署区域：EMBER41。输出格式：LYNX62。决定采用 LILAC40 索引。"
            "决定采用 RIVER18 算法。" + "".join(f"待办：{v}。" for v in list(tasks.values())[:4]))
        add("USER_INPUT", "约束：必须记录 ATLAS85 单位。约束：禁止覆盖 SABLE20。"
            "更正：部署区域改为 MAPLE56。输出格式改为 ORBIT48。新增约束：必须保留 KURO34 批号。")
        fixed = set("IRIS71 BIRCH31 CEDAR72 DELTA19 ATLAS85 SABLE20 KURO34 LILAC40 RIVER18".split())
        pending, done = set(list(tasks)[:4]), set()
        retired = {"EMBER41", "LYNX62", "MAPLE56", "ORBIT48"}

        for i, (region, fmt, rule, close, open_) in enumerate(rounds, 1):
            with self.subTest(cycle=i):
                state = {"cycle": str(i)}
                add("USER_INPUT", f"已完成：{tasks[close]}。更正：部署区域改为 {region}。")
                pending.remove(close)
                done.add(close)
                add("PLANNER_RESPONSE", "OK")
                add("USER_INPUT", f"更正：输出格式改为 {fmt}。新增约束：必须保留 {rule} 样品记录。")
                fixed.add(rule)
                first, _, state["prepared"] = _prepare(compact, full, root, root, state, "demo", False)
                self.assertLessEqual(estimate_tokens_v1(first), 400)
                add("SYSTEM_MESSAGE", first)
                add("PLANNER_RESPONSE", "OK")
                add("USER_INPUT", f"待办：{tasks[open_]}。本轮只答 OK。")
                pending.add(open_)
                done.discard(open_)
                if i == 2:
                    add("USER_INPUT", "待办：验证 CORAL21。已完成：导出 STONE17。")
                    pending.remove("STONE17")
                    done.add("STONE17")
                    pending.add("CORAL21")
                    done.remove("CORAL21")
                delta, _, _ = _prepare(compact, full, root, root, state, "demo", True)
                self.assertLessEqual(estimate_tokens_v1(delta), 300)
                text = first + "\n" + delta
                for code in fixed | {region, fmt}:
                    self.assertIn(code, text)
                self.assertFalse([code for code in retired if code in text])
                retired.update((region, fmt))
                # A later update may supersede an earlier status in this round.
                latest = {}
                for line in text.splitlines():
                    match = re.match(r"^\[(?:当前)?(待办|已完成) s\d+\]", line)
                    if match:
                        for code in tasks:
                            if code in line:
                                latest[code] = match[1]
                self.assertEqual({k for k, v in latest.items() if v == "待办"}, pending)
                self.assertEqual({k for k, v in latest.items() if v == "已完成"}, done)
                add("SYSTEM_MESSAGE", delta)
                add("CHECKPOINT", "summary")
                add("PLANNER_RESPONSE", json.dumps({"待办": sorted(pending), "已完成": sorted(done)},
                                                  ensure_ascii=False))
        self.assertEqual(len(fixed) + 2 + len(pending) + len(done), 29)
