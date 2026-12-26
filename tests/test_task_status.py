"""Explicit state changes, stale model evidence and ambiguous close requests."""
import unittest

from smart_compact.continuity import prepared_state, recovery_state
from smart_compact.trajectory_compressor import build_ledger_template
from tests.test_v4_continuity import record


class TaskStatus(unittest.TestCase):
    def test_fields_do_not_consume_similar_names_or_values(self):
        rows = [record(0, "生产部署区域：KEEP22。生产输出格式：KEEP33。输出格式：FILE32。"
                          "目标：原计划 ORIG11。载荷：包含输出格式 KEEP44。"),
                record(1, "部署区域改为 WEST77。更正：输出格式改为 FAST62。更正：目标改为 PLAN55。"),
                record(2, "部署区域：FINAL88。")]
        for render in (prepared_state, recovery_state):
            for subset in (rows[:2], rows):
                text = render(subset, budget=800)
                for code in ("KEEP22", "KEEP33", "KEEP44", "FAST62", "PLAN55"):
                    self.assertIn(code, text)
                for old in ("FILE32", "ORIG11"):
                    self.assertNotIn(old, text)
            self.assertNotIn("WEST77", text)
            self.assertIn("FINAL88", text)

    def test_bare_id_cannot_disambiguate_an_action_in_a_model_list(self):
        rows = [record(0, "待办：验证 CORAL21。"),
                record(1, '{"待办":["CORAL21","SECOND32"]}', "PLANNER_RESPONSE"),
                record(2, "已完成：CORAL21。")]
        for render in (prepared_state, recovery_state):
            self.assertIn("SECOND32", render(rows))

    def test_chinese_correction_prefix_is_not_part_of_field_name(self):
        rows = [record(0, "生产部署区域：KEEP22。部署区域：NORTH44。输出格式：PDF。"),
                record(1, "更正：部署区域改为 EAST55。"),
                record(2, "更正: 部署区域改为 SOUTH66。"),
                record(3, "纠正：输出格式改为 JSON。")]
        for render in (prepared_state, recovery_state):
            text = render(rows)
            for x in ("KEEP22", "SOUTH66", "JSON"):
                self.assertIn(x, text)
            for x in ("NORTH44", "EAST55", "PDF"):
                self.assertNotIn(x, text)
        self.assertIn("KEEP22", recovery_state([record(0, "生产部署区域：KEEP22。"), rows[1]]))
        mixed = rows[:2] + [record(2, "部署区域改为 WEST77。"),record(3, "更正：部署区域改为 SOUTH66。")]
        self.assertNotIn("WEST77", recovery_state(mixed))

    def test_completion_and_new_task_follow_the_original_user_not_model(self):
        for initial in ("待办：验证 CORAL21。待办：导出 STONE17。待办：核对 SLOPE22。待办：复查 PLUME74。",
                        "待办：验证 CORAL21；待办：导出 STONE17；待办：核对 SLOPE22；待办：复查 PLUME74。"):
            with self.subTest(initial=initial):
                rows = [record(0, "原始目标：检查报告。必须保留 BIRCH31。"+initial),
                        record(1, "决策：采用 MAPLE56。全部未完成事项：验证 CORAL21、导出 STONE17、核对 SLOPE22、复查 PLUME74。",
                               "PLANNER_RESPONSE"),
                        record(2,'{"待办":["CORAL21","STONE17","SLOPE22","PLUME74"]}',"PLANNER_RESPONSE"),
                        record(3, "已完成：验证 CORAL21。待办：检查 OPAL33 偏差。"),
                        record(4, "已统计数据。", "CHECKPOINT")]
                for render in (prepared_state, recovery_state):
                    text = render(rows)
                    self.assertNotIn("全部未完成事项", text)
                    self.assertNotIn('"待办"', text)
                    self.assertIn("MAPLE56", text)
                    self.assertIn("BIRCH31", text)
                    self.assertEqual(text.count("CORAL21"), 1)
                    self.assertRegex(text, r"\[(?:当前)?已完成 [^\]]+\] 已完成：验证 CORAL21")
                    for t in ("STONE17", "SLOPE22", "PLUME74", "OPAL33"):
                        self.assertRegex(text, r"\[(?:当前)?待办 [^\]]+\][^\n]*" + t)
                ledger = build_ledger_template("demo", rows)
                self.assertNotIn("全部未完成事项", ledger)
                self.assertNotIn('"待办"',ledger)
                self.assertNotIn("待办：验证 CORAL21", ledger)

    def test_mmr_does_not_return_prior_model_task(self):
        rows = [record(0, "待办：验证 CORAL21。"),
                record(1, "全部未完成事项：验证 CORAL21、导出 STONE17。", "PLANNER_RESPONSE"),
                record(2, "已完成：验证 CORAL21。")]
        text = recovery_state(rows)
        self.assertNotIn("全部未完成事项", text)
        self.assertEqual(text.count("CORAL21"), 1)

    def test_json_filter_targets_pending_items_only(self):
        for payload in ('{"待办":["验证 CORAL21","核对 JOB77"]}',
                        '{"待办":"验证 CORAL21、核对 JOB77"}',
                        '{\n"待办": [\n"CORAL21",\n"JOB77"\n]}'):
            rows=[record(0,"待办：验证 CORAL21。待办：核对 JOB77。"),
                  record(1,payload,"PLANNER_RESPONSE"),
                  record(2,"已完成：验证 CORAL21。")]
            for render in (prepared_state,recovery_state):
                result=render(rows)
                self.assertNotIn('"待办"',result)
                self.assertEqual(result.count("CORAL21"),1)
                self.assertIn("核对 JOB77",result)
        rows[1]=record(1,'{"待办":["JOB77"], "已完成":["CORAL21"]}', "PLANNER_RESPONSE")
        self.assertIn('"待办"',prepared_state(rows))
        rows[1]=record(1,'{"待办":["CORAL21"]}', "PLANNER_RESPONSE")
        rows.append(record(3,"待办：导出 CORAL21。"))
        self.assertIn('"待办"',prepared_state(rows))

    def test_different_task_with_same_id_preserved(self):
        rows=[record(0, "待办：验证 CORAL21。待办：导出 CORAL21。待办：验证 CORAL210。"),
              record(1, "已完成：验证 CORAL21。")]
        for render in (prepared_state,recovery_state):
            text = render(rows)
            self.assertNotIn("待办：验证 CORAL21。",text)
            self.assertIn("待办：导出 CORAL21。",text)
            self.assertIn("待办：验证 CORAL210。",text)

    def test_ambiguous_completion_keeps_pending(self):
        task = record(0, "待办：验证 CORAL21。")
        completion = "已完成：验证 CORAL21。"
        for extra in ([record(1, completion, "PLANNER_RESPONSE")],
                      [record(1, completion, "GENERIC")],
                      [record(1, completion, upstream_completeness="UPSTREAM_TRUNCATED")],
                      [record(1, completion, branch_state="SUPERSEDED")],
                      [record(1, completion, source="TOOL")],
                      [record(1, "已完成：验证 CORAL21？")],
                      [record(1, "已完成：CORAL21。")],
                      [record(1, "已完成：验证 CORAL21 和 STONE17。")],
                      [record(1, task.content),record(2,completion)]):
            self.assertIn(task.content,recovery_state([task,*extra]))
        self.assertIn("待办：核对账单。", recovery_state([record(0, "待办：核对账单。"),record(1,"已完成：核对账单。")]))
        complex_task="待办：验证 CORAL21、STONE17 的交集。"
        self.assertIn(complex_task, recovery_state([record(0, complex_task),record(1, completion)]))

    def test_reopened_task_is_pending(self):
        rows = [record(0, "待办：核对 JOB00。"),record(1,"已完成核对 JOB00。"),
                record(2,"待办：核对 JOB00。")]
        text = recovery_state(rows)
        self.assertNotIn("已完成核对 JOB00", text)
        self.assertIn("待办：核对 JOB00。", text)

    def test_english_reopen_filters_old_done_list_and_keeps_new_rules(self):
        rows = [
            record(0, "Goal: Check the queue. TODO: verify TASK-51. Region: COLD09."),
            record(1, "Completed: verify TASK-51. Additional rule: Keep BLUE13."),
            record(2, '{"completed":["TASK-51"],"pending":["TASK-52"]}', "PLANNER_RESPONSE"),
            record(3, "Correction: Region to HOT41. TODO: verify TASK-51. Additional rule: Keep ICE12."),
        ]
        for render in (prepared_state, recovery_state):
            text = render(rows)
            self.assertIn("TODO: verify TASK-51", text)
            for tag in ("BLUE13", "ICE12", "HOT41"):
                self.assertIn(tag, text)
            for old in ("COLD09", '"completed"', "Completed: verify TASK-51"):
                self.assertNotIn(old, text)

    def test_reopened_task_suppresses_earlier_model_completion(self):
        rows = [record(0, "待办：检查 JOB77。"), record(1,"已完成：检查 JOB77。"),
                record(2, "已完成：检查 JOB77。", "PLANNER_RESPONSE"),
                record(3, '{"已完成":["JOB77"], "待办":["OTHER33"]}', "PLANNER_RESPONSE"),
                record(4, "待办：检查 JOB77。")]
        for render in (prepared_state,recovery_state):
            text = render(rows)
            self.assertEqual(text.count("JOB77"), 1)
            self.assertIn("待办：检查 JOB77",text)


if __name__=="__main__":
    unittest.main()
