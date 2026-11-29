from argparse import Namespace
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from gsanode import IndexedLocalFileSource, PreparationService, TaskRunner, TaskSpec
from gsanode.task_spec import ExecutionSpec, STREAM_ORDER_POLICY
from run_mp import build_jobs
from simple import open_account_rows


class Task5RangeExecutionTest(unittest.TestCase):
    def prepare(self, root, count=103, payload_size=0):
        path = Path(root) / 'accounts.txt'
        padding = 'x' * payload_size
        with path.open('w', encoding='utf-8') as handle:
            for index in range(count):
                handle.write(f'user{index:08d}@example.test----pw{index:08d}{padding}\n')
        service = PreparationService(
            Path(root) / 'indexes', checkpoint_every=25,
            checkpoint_bytes=128 * 1024, max_record_bytes=4096)
        return path, service.prepare(path)

    @staticmethod
    def args(**updates):
        values = dict(accounts='accounts.txt', processes=8, threads=100,
                      total_concurrency=800, offset=0, limit=0,
                      result_prefix='', slot_base=0)
        values.update(updates)
        return Namespace(**values)

    def test_process_counts_and_total_concurrency_are_exact(self):
        cases = ((0, 0, 0), (1, 1, 1), (2, 1, 2),
                 (12, 1, 12), (16, 1, 16), (101, 2, 101),
                 (1000, 8, 800))
        for rows, expected_processes, expected_threads in cases:
            with self.subTest(rows=rows):
                jobs = build_jobs(self.args(), rows)
                self.assertEqual(expected_processes, len(jobs))
                self.assertEqual(expected_threads,
                                 sum(job['threads'] for job in jobs))
        jobs = build_jobs(self.args(processes=16, total_concurrency=1000,
                                    threads=63), 1000)
        self.assertEqual(16, len(jobs))
        self.assertEqual(1000, sum(job['threads'] for job in jobs))
        self.assertEqual([63] * 8 + [62] * 8,
                         [job['threads'] for job in jobs])

    def test_ranges_cover_exact_set_without_overlap(self):
        for processes in (1, 2, 12, 16):
            jobs = build_jobs(self.args(processes=processes,
                                        total_concurrency=37), 103)
            ids = [row for job in jobs
                   for row in range(job['offset'], job['offset'] + job['limit'])]
            self.assertEqual(list(range(103)), ids)
            self.assertEqual(len(ids), len(set(ids)))
            self.assertLessEqual(sum(job['threads'] for job in jobs), 37)

    def test_offsets_limits_and_invalid_values(self):
        jobs = build_jobs(self.args(offset=7, limit=11,
                                    total_concurrency=20), 103)
        ids = [row for job in jobs
               for row in range(job['offset'], job['offset'] + job['limit'])]
        self.assertEqual(list(range(7, 18)), ids)
        self.assertEqual([], build_jobs(self.args(offset=103), 103))
        self.assertEqual([], build_jobs(self.args(offset=999), 103))
        with self.assertRaises(ValueError):
            build_jobs(self.args(offset=-1), 103)
        with self.assertRaises(ValueError):
            build_jobs(self.args(limit=-1), 103)
        with self.assertRaises(ValueError):
            build_jobs(self.args(total_concurrency=-1), 103)
        with self.assertRaises(ValueError):
            ExecutionSpec(processes=1, per_process_threads=1,
                          total_concurrency=0)
        with self.assertRaises(ValueError):
            ExecutionSpec(processes=1, per_process_threads=1, offset=-1)

    def test_indexed_open_does_not_call_legacy_full_loader(self):
        with tempfile.TemporaryDirectory() as root:
            path, prepared = self.prepare(root)
            with patch('simple.load_accounts', side_effect=AssertionError('full load')):
                rows, count, reader, mode = open_account_rows(
                    str(path), prepared.index_path, 9, 7)
                self.assertEqual(7, count)
                self.assertEqual('indexed_range', mode)
                self.assertEqual(
                    [(index, f'user{index:08d}@example.test', f'pw{index:08d}')
                     for index in range(9, 16)], list(rows))
            self.assertIsInstance(reader, IndexedLocalFileSource)
            self.assertGreater(reader.last_read_bytes, 0)

    def test_eight_indexed_process_ranges_do_not_each_scan_whole_source(self):
        with tempfile.TemporaryDirectory() as root:
            path, prepared = self.prepare(root, count=8192, payload_size=1024)
            jobs = build_jobs(self.args(), prepared.total)
            seen = []
            total_read = 0
            for job in jobs:
                reader = IndexedLocalFileSource(prepared)
                rows = list(reader.iter_range(job['offset'], job['limit']))
                seen.extend(row.row_id for row in rows)
                total_read += reader.last_read_bytes
                self.assertLess(reader.last_read_bytes, path.stat().st_size)
            self.assertEqual(list(range(prepared.total)), seen)
            self.assertLess(total_read, path.stat().st_size * 3)

    def test_stream_task_spec_is_explicit(self):
        spec = TaskSpec.from_stream_local(
            'accounts.txt', processes=8, total_concurrency=1000)
        self.assertEqual(STREAM_ORDER_POLICY, spec.order_policy)
        self.assertEqual(1000, spec.execution.total_concurrency)
        self.assertEqual(125, spec.execution.per_process_threads)


if __name__ == '__main__':
    unittest.main()
