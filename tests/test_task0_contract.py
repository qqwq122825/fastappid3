import json
from pathlib import Path
import tempfile
import unittest

from tests.synthetic_support import (OfflineExecutor, SyntheticBudget,
                                     write_synthetic_accounts)


HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
BUDGET = HERE / "fixtures" / "task0_test_budget.json"


class Task0ContractTest(unittest.TestCase):
    def test_budget_is_typed_and_bounded(self):
        budget = SyntheticBudget.load(BUDGET)
        self.assertTrue(budget.raw["synthetic_only"])
        self.assertLessEqual(
            budget.raw["ready_queue_max_records"],
            budget.raw["pipeline_max_records"],
        )

    def test_budget_rejects_external_target(self):
        budget = SyntheticBudget.load(BUDGET)
        budget.assert_loopback_url("http://127.0.0.1:18080")
        with self.assertRaises(ValueError):
            budget.assert_loopback_url("https://example.com")

    def test_bad_budget_value_is_rejected(self):
        data = json.loads(BUDGET.read_text(encoding="utf-8"))
        data["memory_budget_bytes"] = 0
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "budget.json"
            path.write_text(json.dumps(data), encoding="utf-8")
            with self.assertRaises(ValueError):
                SyntheticBudget.load(path)

    def test_synthetic_file_is_deterministic(self):
        with tempfile.TemporaryDirectory() as tmp:
            left = Path(tmp) / "left.txt"
            right = Path(tmp) / "right.txt"
            self.assertEqual(
                write_synthetic_accounts(left, 100),
                write_synthetic_accounts(right, 100),
            )
            self.assertEqual(left.read_bytes(), right.read_bytes())
            self.assertEqual(len(left.read_text().splitlines()), 100)

    def test_offline_executor_is_deterministic(self):
        executor = OfflineExecutor()
        first = executor.execute(7, "synthetic@example.invalid", "pw")
        second = executor.execute(7, "synthetic@example.invalid", "pw")
        self.assertEqual(first, second)
        self.assertEqual(first["row_id"], 7)

    def test_task_plan_freezes_required_boundaries(self):
        plan = (ROOT / "TASKS.md").read_text(encoding="utf-8")
        for required in (
            "order_policy=source_order",
            "Task 11A/11B/11C",
            "11A 节点正文",
            "11B 总控正文",
            "11C 单分片",
            "Task 12A",
            "index_format_version",
            "outbox_schema_version",
            "result_format_version",
            "生产 ASGI",
        ):
            self.assertIn(required, plan)


if __name__ == "__main__":
    unittest.main()
