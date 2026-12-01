import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    'prepare_v7_remaining', ROOT / 'tools' / 'prepare_v7_remaining.py')
TOOL = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(TOOL)


class V7RemainingSliceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.lines = [
            b'a@example.com----one\r\n',
            b'b@example.com----two\n',
            b'not-an-account\n',
            b'c@example.com----three\r',
            b'd@example.com----four\n',
        ]
        self.source = self.root / 'accounts.txt'
        self.source.write_bytes(b''.join(self.lines))
        self.original = self.source.read_bytes()

    def tearDown(self):
        self.tmp.cleanup()

    def dense_db(self, name, rows):
        path = self.root / name
        db = sqlite3.connect(path)
        db.executescript('''
          CREATE TABLE meta(key TEXT PRIMARY KEY,value TEXT NOT NULL);
          CREATE TABLE results(row_id INTEGER PRIMARY KEY,status TEXT,email TEXT,payload TEXT);
        ''')
        db.execute("INSERT INTO meta VALUES('source_identity','fixture')")
        db.executemany(
            "INSERT INTO results VALUES(?,'locked','x','{}')",
            ((row,) for row in rows))
        db.commit(); db.close()
        return path

    def byte_db(self, name, offsets, task='fixture-task'):
        path = self.root / name
        db = sqlite3.connect(path)
        db.executescript('''
          CREATE TABLE byte_meta(key TEXT PRIMARY KEY,value TEXT NOT NULL);
          CREATE TABLE byte_terminal(line_start INTEGER PRIMARY KEY,kind TEXT NOT NULL);
        ''')
        manifest = {'task_id': task, 'fixed_plan_id': 'plan-one'}
        db.execute("INSERT INTO byte_meta VALUES('manifest',?)",
                   (json.dumps(manifest),))
        db.executemany("INSERT INTO byte_terminal VALUES(?,'valid')",
                       ((offset,) for offset in offsets))
        db.commit(); db.close()
        return path

    def test_dense_count_skips_same_number_of_physical_lines(self):
        database = self.dense_db('dense.sqlite3', [0, 1, 3])
        output = self.root / 'remaining.txt'
        result = TOOL.prepare_remaining(
            self.source, [database], output)
        cut = sum(len(line) for line in self.lines[:3])
        self.assertEqual(b''.join(self.lines[3:]), output.read_bytes())
        self.assertEqual(cut, result['slice_start_byte'])
        self.assertEqual(3, result['cut_after_valid_rows'])
        self.assertEqual('count', result['cut_policy'])
        self.assertEqual(self.original, self.source.read_bytes())

    def test_byte_ledger_count_skips_same_number_of_physical_lines(self):
        offsets = [0, len(self.lines[0]),
                   sum(len(line) for line in self.lines[:4])]
        database = self.byte_db('byte.sqlite3', offsets)
        output = self.root / 'remaining-byte.txt'
        result = TOOL.prepare_remaining(
            self.source, [database], output)
        cut = sum(len(line) for line in self.lines[:3])
        self.assertEqual(b''.join(self.lines[3:]), output.read_bytes())
        self.assertEqual('byte', result['mode'])
        self.assertEqual(cut, result['slice_start_byte'])

    def test_first_hole_policy_remains_available(self):
        database = self.dense_db('hole.sqlite3', [0, 1, 3])
        output = self.root / 'first-hole.txt'
        result = TOOL.prepare_remaining(
            self.source, [database], output, cut_policy='first-hole')
        cut = len(self.lines[0]) + len(self.lines[1]) + len(self.lines[2])
        self.assertEqual(b''.join(self.lines[3:]), output.read_bytes())
        self.assertEqual(cut, result['slice_start_byte'])
        self.assertEqual('first-hole', result['cut_policy'])

    def test_count_policy_can_overlap_for_approximate_resume(self):
        database = self.dense_db('overlap.sqlite3', [0, 1, 2])
        output = self.root / 'overlap.txt'
        result = TOOL.prepare_remaining(
            self.source, [database], output, overlap_lines=1)
        cut = len(self.lines[0]) + len(self.lines[1])
        self.assertEqual(b''.join(self.lines[2:]), output.read_bytes())
        self.assertEqual(2, result['cut_after_valid_rows'])

    def test_count_is_physical_even_if_one_source_line_is_invalid(self):
        database = self.dense_db('complete.sqlite3', [0, 1, 2, 3])
        output = self.root / 'empty.txt'
        result = TOOL.prepare_remaining(self.source, [database], output)
        self.assertEqual(self.lines[4], output.read_bytes())
        self.assertEqual(sum(len(line) for line in self.lines[:4]),
                         result['slice_start_byte'])

    def test_registry_only_is_rejected(self):
        path = self.root / 'success.sqlite3'
        db = sqlite3.connect(path)
        db.execute('CREATE TABLE winners(email TEXT PRIMARY KEY)')
        db.commit(); db.close()
        with self.assertRaisesRegex(TOOL.SliceError, 'winners'):
            TOOL.prepare_remaining(
                self.source, [path], self.root / 'should-not-exist.txt')

    def test_multiple_task_groups_auto_select_latest(self):
        first = self.byte_db('first.sqlite3', [0], task='one')
        second = self.byte_db('second.sqlite3', [0], task='two')
        os.utime(first, ns=(1_000_000_000, 1_000_000_000))
        os.utime(second, ns=(2_000_000_000, 2_000_000_000))
        result = TOOL.prepare_remaining(
            self.source, [first, second], self.root / 'latest.txt')
        self.assertTrue(result['group'].startswith('byte:two:'))
        self.assertEqual('auto_latest_database_mtime', result['group_selection'])
        self.assertEqual(2, len(result['candidate_groups']))

    def test_approximate_mode_allows_generation_id_mismatch(self):
        database = self.byte_db('mismatch.sqlite3', [0])
        db = sqlite3.connect(database)
        manifest = {'task_id': 'fixture-task', 'fixed_plan_id': 'plan-one',
                    'source_generation_id': 'different-source'}
        db.execute("UPDATE byte_meta SET value=? WHERE key='manifest'",
                   (json.dumps(manifest),))
        db.commit(); db.close()
        with self.assertRaisesRegex(TOOL.SliceError, 'source_generation_id'):
            TOOL.prepare_remaining(
                self.source, [database], self.root / 'strict.txt')
        result = TOOL.prepare_remaining(
            self.source, [database], self.root / 'approximate.txt',
            allow_source_mismatch=True)
        self.assertIn('source_generation_id',
                      result['source_identity_warnings'])
        self.assertEqual(b''.join(self.lines[1:]),
                         (self.root / 'approximate.txt').read_bytes())

    def test_progress_reports_count_before_source_location_and_copy(self):
        database = self.dense_db('progress.sqlite3', [0, 1])
        messages = []
        TOOL.prepare_remaining(
            self.source, [database], self.root / 'progress.txt',
            progress=messages.append)
        self.assertEqual(3, len(messages))
        self.assertIn('V7 大约已完成 2 条', messages[0])
        self.assertIn('第 3 行', messages[1])
        self.assertIn('正在复制剩余内容', messages[2])

    def test_prefer_live_count_skips_sqlite_open_and_scan(self):
        data = self.root / 'fast-live'; data.mkdir()
        (data / 'large.sqlite3').write_bytes(b'not-a-sqlite-fixture')
        (data / 'live-p0.json').write_text(
            json.dumps({'done': 2}), encoding='utf-8')
        result = TOOL.prepare_remaining(
            self.source, [data], self.root / 'fast-live.txt',
            prefer_live_count=True)
        self.assertEqual('live-count', result['mode'])
        self.assertEqual(2, result['durable_processed_records'])
        self.assertEqual(0, result['database_files'])
        self.assertEqual(b''.join(self.lines[2:]),
                         (self.root / 'fast-live.txt').read_bytes())

    def test_source_index_jumps_to_nearest_checkpoint(self):
        lines = [f'user{i}----p{i}\n'.encode() for i in range(20)]
        source = self.root / 'indexed.txt'; source.write_bytes(b''.join(lines))
        data = self.root / 'indexed-data'; indexes = data / 'source-indexes'
        indexes.mkdir(parents=True)
        (data / 'live-p0.json').write_text(
            json.dumps({'done': 12}), encoding='utf-8')
        checkpoint = sum(len(line) for line in lines[:10])
        (indexes / 'fixture-v1.fidx').write_text(json.dumps({
            'source_size': source.stat().st_size,
            'total_valid': 20, 'physical_lines': 20,
            'format_errors': 0, 'empty_lines': 0, 'oversized_lines': 0,
            'checkpoints': [[0, 0], [10, checkpoint]],
            'prepared_at': 100,
        }), encoding='utf-8')
        messages = []
        result = TOOL.prepare_remaining(
            source, [data], self.root / 'indexed-out.txt',
            prefer_live_count=True, prefer_source_index=True,
            progress=messages.append)
        self.assertEqual(10, result['source_index_checkpoint_row'])
        self.assertTrue(result['source_index'].endswith('fixture-v1.fidx'))
        self.assertIn('直接跳到第 11 行附近', messages[1])
        self.assertEqual(b''.join(lines[12:]),
                         (self.root / 'indexed-out.txt').read_bytes())

    def test_twelve_process_databases_are_merged_and_counted(self):
        lines = [f'user{i}@example.com----p{i}\n'.encode() for i in range(20)]
        source = self.root / 'twenty.txt'
        source.write_bytes(b''.join(lines))
        databases = [self.dense_db(f'p{i}.sqlite3', [i]) for i in range(12)]
        output = self.root / 'after-twelve.txt'
        result = TOOL.prepare_remaining(source, databases, output)
        self.assertEqual(12, result['database_files'])
        self.assertEqual(12, result['durable_processed_records'])
        self.assertEqual(12, result['cut_after_valid_rows'])
        self.assertEqual(b''.join(lines[12:]), output.read_bytes())

    def test_twelve_live_snapshots_fallback_to_summed_done_count(self):
        lines = [f'user{i}@example.com----p{i}\n'.encode() for i in range(30)]
        source = self.root / 'live-source.txt'
        source.write_bytes(b''.join(lines))
        data = self.root / 'live-data'; data.mkdir()
        for process in range(12):
            done = 2 if process < 8 else 1
            (data / f'live-p{process}.json').write_text(
                json.dumps({'done': done}), encoding='utf-8')
        output = self.root / 'live-remaining.txt'
        result = TOOL.prepare_remaining(source, [data], output)
        self.assertEqual('live-count', result['mode'])
        self.assertEqual(12, result['progress_files'])
        self.assertEqual(20, result['durable_processed_records'])
        self.assertEqual(b''.join(lines[20:]), output.read_bytes())


if __name__ == '__main__':
    unittest.main()
