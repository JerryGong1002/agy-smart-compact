"""Small offline checks for the marker replay. No local archives required."""
import unittest

from scripts import benchmark_v4 as replay
from smart_compact.continuity import prepared_state, recovery_state


class ContinuityReplayTest(unittest.TestCase):
    def test_measurement_distinguishes_missing_and_forbidden(self):
        score = replay.score("BIRCH31 STONE17 STONE17 MAPLE56 EMBER41 GHOST77")
        self.assertEqual(score["facts"], 3)
        self.assertEqual(score["stale_mentions"], 1)
        self.assertEqual(score["excluded_mentions"], 1)
        self.assertEqual(replay.grams("ABC 123，汉字"), {"abc123汉字"})
        self.assertFalse(replay.grams("太短"))

    def test_five_checkpoints_still_use_original_source(self):
        # Keep the text workload small for the unit suite; the benchmark
        # command runs the 512K to 5M prefix ladder separately.
        _, records = next(replay.synthetic())
        records = [r for r in records if r.step_type != "GENERIC"] + [
            r for r in records if "FAKE85" in r.content
        ]
        records.sort(key=lambda r: r.seq_no)
        for cycle in range(1, 6):
            if cycle > 1:
                n = records[-1].seq_no + 1
                records.append(replay.record(n, "USER_INPUT", f"继续汇总第 {cycle} 组结果。"))
                records.append(replay.record(n + 1, "CHECKPOINT", "保留 BIRCH31。采用 LILAC40。"))
            brief, _ = replay.measure(prepared_state, records[:-1], 360)
            recovery, _ = replay.measure(recovery_state, records, 2000)
            combined = replay.score(records[-1].content + "\n" + recovery)
            self.assertEqual(combined["facts"], sum(map(len, replay.FACTS.values())))
            self.assertEqual(replay.score(brief)["constraints"], len(replay.FACTS["constraints"]))
            for state in (brief, recovery):
                self.assertEqual(replay.score(state)["stale_mentions"], 0)
                self.assertEqual(replay.score(state)["excluded_mentions"], 0)


if __name__ == "__main__":
    unittest.main()
