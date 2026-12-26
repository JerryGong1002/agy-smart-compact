"""Synthetic state changes across repeated desktop-style checkpoints."""
from unittest import TestCase

from smart_compact.continuity import prepared_state, recovery_state
from smart_compact.trajectory_compressor import estimate_tokens_v1
from tests.test_v4_continuity import record


class RepeatedStateTest(TestCase):
    def test_additive_labels_must_not_share_a_slot(self):
        for heading in ("新增约束", "补充要求", "追加限制"):
            records = [record(0, f"{heading}：必须保留 SIG71 签名。"),
                       record(1, "摘要忘记了签名。", "CHECKPOINT"),
                       record(2, f"{heading}：必须保留 TIME53 时间戳。")]
            for render in (prepared_state, recovery_state):
                text = render(records)
                self.assertIn("SIG71", text)
                self.assertIn("TIME53", text)

    def test_revision_with_completed_and_outstanding_tasks_within_371(self):
        rows = [record(0, "目标：编制 IRIS71 表。全程必须保留 BIRCH31 原始表。禁止上传 CEDAR72。"
                       "必须兼容 DELTA19。只读保护 ATLAS85。始终保留 SABLE20 列。"
                       "决策：索引采用 LILAC40。决定采用 RIVER18 算法。输出格式：EMBER41。部署区域：LYNX62。"
                       "待办：验证 CORAL21。待办：导出 STONE17。待办：核对 SLOPE22。待办：复查 PLUME74。"),
                record(7, "撤销之前的输出格式，输出格式改为 MAPLE56。取消之前的部署区域，部署区域改为 ORBIT48。"),
                record(21, "新增约束：必须保留 KURO34 签名。"),
                record(27, "按顺序列出目标、所有生效约束、确认的技术决策、最终格式和区域、全部未完成事项。"
                       "逐项保留代号与含义，省略已撤销值。不要用工具，只按当前记忆回答。"),
                record(28, "省略上文。", "CHECKPOINT"),
                record(29, "确认的技术决策：索引采用 LILAC40、采用 RIVER18 算法；"
                       "全部未完成事项：验证 CORAL21、导出 STONE17、核对 SLOPE22、复查 PLUME74。","PLANNER_RESPONSE"),
                record(30, "换成一行紧凑的 JSON，按目标、约束、决策、待办四个键列出全部当前有效代号。"),
                record(32, '{"待办":["CORAL21","STONE17","SLOPE22","PLUME74"]}', "PLANNER_RESPONSE"),
                record(33, "更正：部署区域改为 TIDAL92。输出格式改为 PALM63。已完成：验证 CORAL21。待办：检查 OPAL33 偏差。"),
                record(41, "本轮只答数据批次末尾的校验码。"),
                record(48, "新增约束：必须保留 BASIN97 时间戳。本轮只答批次末尾的校验码。")]
        for render, budget in [(prepared_state, 371), (recovery_state, 2000)]:
            text = render(rows, budget=budget)
            self.assertLessEqual(estimate_tokens_v1(text), budget)
            for tag in ("IRIS71 BIRCH31 CEDAR72 DELTA19 ATLAS85 SABLE20 KURO34 BASIN97 LILAC40 RIVER18 "
                        "PALM63 TIDAL92 CORAL21 STONE17 SLOPE22 PLUME74 OPAL33").split():
                self.assertIn(tag, text)
            for tag in "EMBER41 LYNX62 MAPLE56 ORBIT48".split():
                self.assertNotIn(tag, text)
            self.assertNotRegex(text, r"待办[^\n]*CORAL21")
            self.assertRegex(text, r"已完成[^\n]*CORAL21")

    def test_summarizing_does_not_reassign_prior_decisions(self):
        rows = [record(0, "部署区域：COVE20。"),
                record(1, "请列出目标、约束、决策和待办。省略已撤销的要求。")]
        text = recovery_state(rows)
        self.assertIn("COVE20", text)
        self.assertNotRegex(text, r"\[(?:当前)?(?:决策|撤销|修订) [^\n]*请列出")
