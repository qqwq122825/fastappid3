from pathlib import Path
import tempfile
import unittest

from scripts.task7_acceptance import build_parser, run_acceptance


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
        self.assertEqual(10.0, args.size_gib)
        self.assertEqual(12, args.processes)
        self.assertEqual(2000, args.total_concurrency)


if __name__ == '__main__':
    unittest.main()
