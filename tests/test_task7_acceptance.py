from pathlib import Path
import json
import tempfile
import unittest

from scripts.task7_acceptance import build_parser, run_acceptance
from scripts.task7_ui_probe import _assert_loopback, percentile


class Task7AcceptanceHarnessTest(unittest.TestCase):
    def test_small_joint_gate_stops_resumes_and_covers_exact_set(self):
        with tempfile.TemporaryDirectory() as root:
            args = build_parser().parse_args([
                '--work-dir', root,
                '--size-gib', str(2 / 1024),
                '--line-bytes', '1024',
                '--processes', '2',
                '--total-concurrency', '8',
                '--stop-records', '32',
                '--checkpoint-every', '128',
                '--checkpoint-bytes', '65536',
                '--ready-max', '64',
                '--scheduler-records', '128',
                '--scheduler-mib', '1',
                '--result-queue', '32',
                '--commit-batch', '16',
                '--synthetic-delay-ms', '1',
                '--rss-budget-mib', '1024',
                # Two 1MiB reader chunks dominate this deliberately tiny
                # fixture; the formal 10GiB profile remains capped at 1.35x.
                '--max-read-amplification', '3.0',
                '--phase-timeout', '120',
            ])
            result = run_acceptance(args)
            self.assertTrue(result['accepted'])
            self.assertEqual(2048, result['stages']['verification']['exact_rows'])
            self.assertEqual(2, result['stages']['plan']['processes'])
            self.assertEqual(8, result['stages']['plan']['total_threads'])
            self.assertEqual(
                8, result['stages']['stop']['worker_threads_started_sum'])
            self.assertEqual(
                8, result['stages']['stop']['worker_threads_peak_alive_sum'])
            self.assertEqual(
                8, result['stages']['resume']['worker_threads_started_sum'])
            self.assertEqual(64, result['stages']['stop']['persisted_this_phase'])
            self.assertEqual(
                [32, 32],
                [worker['stop_claimed']
                 for worker in result['stages']['stop']['workers']])
            self.assertEqual(2048, result['stages']['export']['rows'])
            self.assertTrue(Path(result['report_path']).is_file())
            self.assertTrue(all(
                worker['checkpoint']['complete']
                for worker in result['stages']['resume']['workers']))

    def test_formal_defaults_are_frozen(self):
        args = build_parser().parse_args(['--work-dir', '/tmp/task7'])
        budget = json.loads(Path(args.budget_file).read_text())
        self.assertEqual(10.0, args.size_gib)
        self.assertEqual(12, args.processes)
        self.assertEqual(2000, args.total_concurrency)
        self.assertEqual(
            budget['memory_budget_bytes'], args.rss_budget_mib * 1024 ** 2)
        self.assertEqual(
            budget['ready_queue_max_records'], args.ready_max)
        self.assertEqual(
            budget['pipeline_max_records'], args.scheduler_records)
        self.assertEqual(
            budget['pipeline_max_bytes'], args.scheduler_mib * 1024 ** 2)
        self.assertEqual(
            budget['stop_deadline_seconds'], args.stop_deadline_seconds)
        self.assertEqual(budget['ui_p95_limit_ms'], args.ui_p95_limit_ms)

    def test_configuration_cannot_exceed_frozen_process_group_budget(self):
        with tempfile.TemporaryDirectory() as root:
            args = build_parser().parse_args([
                '--work-dir', root,
                '--size-gib', str(1 / 1024),
                '--rss-budget-mib', '1025',
            ])
            with self.assertRaisesRegex(
                    RuntimeError, 'exceeds frozen Task 0 budget'):
                run_acceptance(args)
            self.assertEqual([], list(Path(root).iterdir()))

    def test_ui_probe_rejects_non_loopback_and_uses_nearest_rank(self):
        self.assertEqual(3.0, percentile([1, 2, 3], 0.95))
        _assert_loopback('http://127.0.0.1:8778', ['127.0.0.1'])
        with self.assertRaises(ValueError):
            _assert_loopback('https://example.com', ['127.0.0.1'])


if __name__ == '__main__':
    unittest.main()
