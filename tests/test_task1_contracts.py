from argparse import Namespace
import unittest

from gsanode import (CallbackResultSink, LegacyListAccountSource, SourceSpec,
                     TaskRunner, TaskSpec)


class Task1ContractsTest(unittest.TestCase):
    def test_task_spec_rejects_inline_secrets(self):
        with self.assertRaises(ValueError):
            TaskSpec.from_legacy_local(
                "/tmp/accounts.txt", processes=1, per_process_threads=1,
                settings={"proxy_api": "secret"})

    def test_task_spec_serializes_versioned_legacy_semantics(self):
        spec = TaskSpec.from_legacy_local(
            "relative.txt", processes=8, per_process_threads=100,
            limit=123, timeout=20, run_id="run-1")
        data = spec.to_dict()
        self.assertEqual(1, data["schema_version"])
        self.assertEqual("legacy_seeded_shuffle", data["order_policy"])
        self.assertEqual(100, data["execution"]["per_process_threads"])
        self.assertEqual("run-1", data["run_id"])
        with self.assertRaises(TypeError):
            spec.settings["verify_web"] = True

    def test_web_plan_preserves_current_shrinking(self):
        spec = TaskSpec.from_legacy_local(
            "/tmp/a", processes=8, per_process_threads=100)
        runner = TaskRunner(spec)
        ten = runner.plan_web_start(10)
        self.assertEqual((10, 1, 10, 10), (
            ten.effective_total, ten.process_count,
            ten.per_process_threads, ten.total_threads))
        full = runner.plan_web_start(800)
        self.assertEqual((800, 8, 100, 800), (
            full.effective_total, full.process_count,
            full.per_process_threads, full.total_threads))

    def test_worker_ranges_preserve_current_distribution(self):
        spec = TaskSpec.from_legacy_local(
            "/tmp/a", processes=8, per_process_threads=100)
        plan = TaskRunner(spec).plan_worker_ranges(101)
        self.assertEqual([51, 50], [item.row_count for item in plan.ranges])
        self.assertEqual([51, 50], [item.threads for item in plan.ranges])
        self.assertEqual([0, 51], [item.row_start for item in plan.ranges])

    def test_legacy_source_loads_once_and_ranges_by_legacy_position(self):
        calls = []
        def loader(path, limit, shuffle=True):
            calls.append((path, limit, shuffle))
            return [("b", "2"), ("a", "1"), ("c", "3")]
        source = LegacyListAccountSource("accounts.txt", loader)
        self.assertEqual(3, source.total)
        rows = list(source.iter_range(1, 2))
        self.assertEqual([(1, "a"), (2, "c")],
                         [(row.row_id, row.account) for row in rows])
        self.assertEqual(1, len(calls))

    def test_callback_result_sink_is_thin_adapter(self):
        seen = []
        sink = CallbackResultSink(seen.append)
        sink.emit({"row_id": 1, "status": "ok"})
        sink.close()
        self.assertEqual([{"row_id": 1, "status": "ok"}], seen)


if __name__ == "__main__":
    unittest.main()
