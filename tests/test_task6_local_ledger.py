from pathlib import Path
import json
import os
import multiprocessing as mp
import tempfile
import unittest
from unittest.mock import patch

from gsanode import (CHECKPOINT_VERSION, LOCAL_RESULT_VERSION,
                     LedgerIdentityError, LocalResultLedger)


def _commit_until_killed(path, ready):
    ledger = LocalResultLedger(
        path, source_identity='kill-fixture', row_start=0, row_count=10000)
    for start in range(0, 5000, 100):
        ledger.commit_batch([{
            'source_row_id': index, 'email': f'u{index}@example.test',
            'password': f'p{index}', 'status': 'locked',
        } for index in range(start, start + 100)])
    ready.send(True)
    ready.close()
    # Deliberately wait forever; parent sends SIGTERM at a durable boundary.
    import time
    while True:
        time.sleep(1)


class Task6LocalLedgerTest(unittest.TestCase):
    def row(self, row_id, status='wrong_password'):
        return {
            'source_row_id': row_id, 'email': f'u{row_id}@example.test',
            'password': f'p{row_id}', 'status': status, 'http': 200,
        }

    def test_out_of_order_checkpoint_advances_only_across_durable_prefix(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / 'results.sqlite3'
            ledger = LocalResultLedger(
                path, source_identity='sha', row_start=10, row_count=5)
            state = ledger.commit_batch([self.row(11), self.row(13)])
            self.assertEqual(10, state['committed_prefix'])
            self.assertEqual(2, state['out_of_order'])
            state = ledger.commit_batch([self.row(10), self.row(12)])
            self.assertEqual(14, state['committed_prefix'])
            self.assertFalse(state['complete'])
            state = ledger.commit_batch([self.row(14)])
            self.assertEqual(15, state['committed_prefix'])
            self.assertTrue(state['complete'])
            self.assertEqual(CHECKPOINT_VERSION, state['checkpoint_version'])
            self.assertEqual(LOCAL_RESULT_VERSION, state['local_result_version'])
            ledger.close()

    def test_reopen_rejects_wrong_generation_and_duplicate_is_idempotent(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / 'results.sqlite3'
            ledger = LocalResultLedger(
                path, source_identity='one', row_start=0, row_count=2)
            ledger.commit_batch([self.row(0), self.row(0)])
            self.assertEqual(1, ledger.checkpoint()['committed'])
            ledger.close()
            reopened = LocalResultLedger.open_existing(path)
            self.assertEqual(1, reopened.checkpoint()['committed'])
            reopened.close()
            with self.assertRaises(LedgerIdentityError):
                LocalResultLedger(
                    path, source_identity='two', row_start=0, row_count=2)

    def test_resume_filter_streams_only_missing_rows(self):
        with tempfile.TemporaryDirectory() as root:
            ledger = LocalResultLedger(
                Path(root) / 'results.sqlite3', source_identity='sha',
                row_start=0, row_count=7)
            ledger.commit_batch([self.row(0), self.row(2), self.row(5)])
            source = ((index, f'u{index}', f'p{index}') for index in range(7))
            self.assertEqual([1, 3, 4, 6],
                             [row[0] for row in ledger.filter_uncommitted(source)])
            ledger.close()

    def test_sqlite_fact_source_rebuilds_torn_jsonl_without_password(self):
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            ledger = LocalResultLedger(
                root / 'results.sqlite3', source_identity='sha',
                row_start=0, row_count=3)
            ledger.commit_batch([self.row(0), self.row(1, 'timeout')])
            output = root / 'results.jsonl'
            output.write_bytes(b'{"partial":')
            ledger.rebuild_jsonl(output)
            rows = [json.loads(line) for line in output.read_text().splitlines()]
            self.assertEqual([0, 1], [row['source_row_id'] for row in rows])
            self.assertTrue(all('password' not in row for row in rows))
            ledger.close()

    def test_page_and_export_iteration_stay_bounded(self):
        with tempfile.TemporaryDirectory() as root:
            ledger = LocalResultLedger(
                Path(root) / 'results.sqlite3', source_identity='sha',
                row_start=0, row_count=5000)
            for start in range(0, 5000, 250):
                ledger.commit_batch([
                    self.row(index, 'timeout' if index % 2 else 'locked')
                    for index in range(start, start + 250)])
            page = ledger.page('timeout', '', 37, skip=100)
            self.assertEqual(2500, page['total'])
            self.assertEqual(37, len(page['rows']))
            self.assertEqual(2500, sum(1 for _ in ledger.iter_rows('locked')))
            ledger.close()

    def test_source_contains_durable_before_release_and_bounded_export(self):
        source = (Path(__file__).resolve().parent.parent / 'simple.py').read_text()
        merger = source[source.index('def result_merger():'):
                        source.index('def live_writer():')]
        self.assertLess(merger.index('ledger.commit_batch('),
                        merger.index('task_queue.complete_tickets('))
        web = (Path(__file__).resolve().parent.parent / 'web.py').read_text()
        self.assertIn('def _export_ledgers(', web)
        self.assertIn("_shutil.copyfileobj(source, self.wfile", web)
        self.assertIn('旧任务没有耐久索引，已禁用大文件无界导出', web)

    def test_web_pages_and_streams_from_ledger(self):
        import io
        import web
        with tempfile.TemporaryDirectory() as root:
            data = Path(root) / 'data'; data.mkdir()
            result = data / 'run-1.jsonl'; result.write_text('')
            ledger = LocalResultLedger(
                str(result) + '.ledger.sqlite3', source_identity='sha',
                row_start=0, row_count=3)
            ledger.commit_batch([
                self.row(0, 'timeout'), self.row(1, 'locked'),
                self.row(2, 'timeout')])
            ledger.close()
            page = web._ledger_result_page(
                [str(result)], 'timeout', '', 1, 2)
            self.assertEqual(2, page['total'])
            self.assertEqual(1, len(page['rows']))
            # 结果表要能直接看到 账号----密码，因此列表行保留 password；
            # JSONL 投影仍然脱敏（见 rebuild_jsonl 测试）。
            self.assertEqual('p0', page['rows'][0]['password'])
            handler = object.__new__(web.Handler)
            handler.wfile = io.BytesIO()
            handler.send_response = lambda *args: None
            handler.send_header = lambda *args: None
            handler.end_headers = lambda: None
            with patch.object(web, 'HERE', root):
                handler._export_ledgers([str(result)], 'timeout', 'txt')
            exported = handler.wfile.getvalue().decode()
            self.assertEqual(
                'u0@example.test----p0\nu2@example.test----p2\n', exported)
            self.assertEqual([], list(data.glob('.export-*')))

    def test_process_kill_resumes_missing_rows_without_duplicates(self):
        with tempfile.TemporaryDirectory() as root:
            path = str(Path(root) / 'results.sqlite3')
            parent, child = mp.Pipe(duplex=False)
            process = mp.get_context('fork').Process(
                target=_commit_until_killed, args=(path, child))
            process.start()
            self.assertTrue(parent.recv())
            process.terminate(); process.join(5)
            self.assertFalse(process.is_alive())
            ledger = LocalResultLedger.open_existing(path)
            first = ledger.checkpoint()
            self.assertEqual(5000, first['committed'])
            missing = ledger.filter_uncommitted(
                (index, f'u{index}', f'p{index}') for index in range(10000))
            for batch_start in range(0, 5000, 250):
                batch = []
                for _ in range(250):
                    row_id, email, password = next(missing)
                    batch.append({
                        'source_row_id': row_id, 'email': email,
                        'password': password, 'status': 'locked'})
                ledger.commit_batch(batch)
            final = ledger.checkpoint()
            self.assertTrue(final['complete'])
            self.assertEqual(10000, final['committed'])
            self.assertEqual(10000, final['committed_prefix'])
            ledger.close()


if __name__ == '__main__':
    unittest.main()


def test_legacy_writer_and_reader_refuse_byte_schema_without_mutating_it(tmp_path):
    import sqlite3
    import pytest
    from gsanode import ByteResultLedger
    manifest = dict(task_id='fixture', source_generation_id='source', fixed_plan_id='plan',
                    logical_shard_id=0, range_start=0, range_end=100, aligned_start=0,
                    route='full', limit=0, durability='process', parser_version=1, max_line_bytes=64)
    db = tmp_path / 'byte.sqlite3'
    with ByteResultLedger(db, jsonl_path=tmp_path / 'byte.jsonl', manifest=manifest):
        pass
    with pytest.raises(LedgerIdentityError):
        LocalResultLedger(db, source_identity='old', row_start=0, row_count=1)
    with pytest.raises(LedgerIdentityError):
        LocalResultLedger.open_existing(db)
    with sqlite3.connect(db) as reader:
        assert not reader.execute("SELECT name FROM sqlite_master WHERE name IN ('results','meta')").fetchall()
