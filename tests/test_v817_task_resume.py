import json
import os
import tempfile
import unittest
from unittest import mock

import web


class _FakeProcess:
    pid = 987654

    def poll(self):
        return None


class TaskResumeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name
        self.data = os.path.join(self.root, 'data')
        self.history = os.path.join(self.data, 'task-history')
        self.runs = os.path.join(self.data, 'tasks')
        os.makedirs(self.history)
        os.makedirs(self.runs)
        self.live = os.path.join(self.data, 'live.json')
        self.task_state = os.path.join(self.data, 'task-process.json')
        self.accounts = os.path.join(self.root, 'accounts.txt')
        with open(self.accounts, 'w', encoding='utf-8') as handle:
            handle.write('a@example.com----one\nb@example.com----two\n')
        self.task_id = 'run-1795840200125'
        self.run_dir = os.path.join(self.runs, self.task_id)
        os.makedirs(self.run_dir)
        self.run_out = os.path.join(self.run_dir, self.task_id + '.jsonl')
        self.plan = os.path.join(self.run_dir, self.task_id + '.byte-plan.json')
        with open(self.plan, 'w', encoding='utf-8') as handle:
            json.dump({'schema': 1, 'source_size': os.path.getsize(self.accounts)}, handle)
        self.patches = [
            mock.patch.object(web, 'HERE', self.root),
            mock.patch.object(web, 'LIVE', self.live),
            mock.patch.object(web, 'TASK_STATE', self.task_state),
            mock.patch.object(web, 'TASK_HISTORY_DIR', self.history),
            mock.patch.object(web, 'TASK_RUNS_DIR', self.runs),
            mock.patch.object(web, 'LOCAL_FILE_ACCESS', True),
            mock.patch.dict(web.STATE, {
                'accounts': self.accounts, 'proc': None, 'threads': 0,
                'limit': 0, 'started': None,
                'log': os.path.join(self.data, 'run.log'),
                'pending_accounts': None, 'take_pending': False,
                'run_out': '', 'started_at': 0.0, 'total': 0,
                'processes': 1, 'success_registry': '',
                'cleanup_success': False, 'detected_stop_reason': '',
                'last_process_exit_code': None,
            }, clear=True),
        ]
        for patch in self.patches:
            patch.start()

    def tearDown(self):
        for patch in reversed(self.patches):
            patch.stop()
        self.tmp.cleanup()

    def record(self):
        return {
            'id': self.task_id,
            'accounts': self.accounts,
            'account_name': 'accounts.txt',
            'source_identity': web._source_identity(self.accounts),
            'run_out': self.run_out,
            'byte_plan': self.plan,
            'byte_stream': True,
            'success_registry': self.run_out[:-6] + '-successful-accounts.sqlite3',
            'status': 'resumable', 'resumable': True,
            'done': 21, 'total': 36, 'threads': 4, 'processes': 2,
            'total_threads': 8, 'attempt_no': 1,
            'attempts': [{'attempt': 1, 'started_at': 1.0}],
            'settings': {
                'limit': 0, 'verify_web': False, 'per_ip': 6,
                'ip_ttl': 50.0, 'timeout': 20.0, 'anisette_workers': 0,
                'no_register': False, 'retry': 2,
                'anisette_proxy': False, 'device_max_uses': 100,
                'otp_reuse': 15, 'total_concurrency': 8,
                'debug_mode': False,
            },
        }

    def test_stop_snapshot_becomes_resumable_and_records_unknown_work(self):
        record = self.record()
        record['processes'] = 1
        web._write_task_history_record(record)
        with open(self.live, 'w', encoding='utf-8') as handle:
            json.dump({'finished': False, 'status': 'running'}, handle)
        with open(os.path.join(self.data, 'live-p0.json'), 'w', encoding='utf-8') as handle:
            json.dump({
                'checkpoint': {'next_safe_offset': 1234,
                               'durable_valid_terminal': 20,
                               'durable_skipped_terminal': 1},
                'scheduler': {'admitted': 7},
            }, handle)
        resumed = web._mark_task_resumable(record, 'user_manual_stop')
        self.assertTrue(resumed['resumable'])
        self.assertEqual('resumable', resumed['status'])
        self.assertEqual(7, resumed['unknown_inflight'])
        self.assertEqual(1234, resumed['checkpoints'][0]['next_safe_offset'])
        with open(web._resume_manifest_path(self.task_id), encoding='utf-8') as handle:
            manifest = json.load(handle)
        self.assertEqual(self.task_id, manifest['id'])
        self.assertEqual(7, manifest['unknown_inflight'])

    def test_changed_source_is_blocked_before_resume(self):
        record = self.record()
        with open(self.accounts, 'a', encoding='utf-8') as handle:
            handle.write('changed@example.com----three\n')
        allowed, reason = web._task_can_resume(record)
        self.assertFalse(allowed)
        self.assertIn('源文件已变化', reason)

    def test_immediate_stop_before_plan_publish_can_resume(self):
        record = self.record()
        os.remove(self.plan)
        allowed, reason = web._task_can_resume(record)
        self.assertTrue(allowed)
        self.assertEqual('', reason)

    def test_history_resume_reuses_task_and_adds_resume_switches(self):
        record = self.record()
        web._write_task_history_record(record)
        commands = []

        def fake_popen(cmd, **kwargs):
            commands.append(list(cmd))
            return _FakeProcess()

        with mock.patch.object(web, 'is_running', return_value=False), \
                mock.patch.object(web, '_use_byte_stream', return_value=True), \
                mock.patch.object(web, 'proxy_api', return_value='https://proxy/{num}'), \
                mock.patch.object(web, '_count_device_slots', return_value=0), \
                mock.patch.object(web, 'set_diagnostic_capture'), \
                mock.patch.object(web, 'set_debug_mode'), \
                mock.patch.object(web, '_pid_start_token', return_value='fixture'), \
                mock.patch.object(web.subprocess, 'Popen', side_effect=fake_popen), \
                mock.patch.object(web.os, 'getpgid', return_value=987654):
            result = web.resume_task(self.task_id)

        self.assertTrue(result['ok'])
        self.assertTrue(result['resumed'])
        self.assertEqual(self.task_id, result['task_id'])
        self.assertEqual(2, result['attempt_no'])
        command = commands[0]
        self.assertIn('--resume', command)
        self.assertEqual(self.plan, command[command.index('--byte-plan') + 1])
        self.assertEqual(self.run_out[:-6], command[command.index('--result-prefix') + 1])
        saved = web._read_task_history_record(self.task_id)
        self.assertEqual('running', saved['status'])
        self.assertEqual(2, saved['attempt_no'])
        self.assertEqual([1, 2], [item['attempt'] for item in saved['attempts']])

    def test_page_exposes_resume_action(self):
        self.assertNotIn('data-resume-task=', web.PAGE)

    def test_unprepared_txt_task_can_start_with_resumable_byte_ledger(self):
        self.assertTrue(web._use_byte_stream(self.accounts))
        binary = os.path.join(self.root, 'fixture.bin')
        with open(binary, 'wb') as handle:
            handle.write(b'x')
        self.assertFalse(web._use_byte_stream(binary))

    def test_start_during_preload_cancels_scan_and_launches_byte_stream(self):
        commands = []

        def fake_popen(cmd, **kwargs):
            commands.append(list(cmd))
            return _FakeProcess()

        with mock.patch.object(web, 'is_running', return_value=False), \
                mock.patch.object(web, '_cancel_source_preparation',
                                  return_value=True) as cancel, \
                mock.patch.object(web, '_ensure_source_preparation') as ensure, \
                mock.patch.object(web, 'proxy_api',
                                  return_value='https://proxy/{num}'), \
                mock.patch.object(web, '_count_device_slots', return_value=0), \
                mock.patch.object(web, 'set_diagnostic_capture'), \
                mock.patch.object(web, 'set_debug_mode'), \
                mock.patch.object(web, '_write_task_history_record'), \
                mock.patch.object(web, '_pid_start_token', return_value='fixture'), \
                mock.patch.object(web.subprocess, 'Popen', side_effect=fake_popen), \
                mock.patch.object(web.os, 'getpgid', return_value=987654):
            result = web.start_job(
                self.accounts, 4, 0, processes=2, total_concurrency=8)

        self.assertTrue(result['ok'])
        cancel.assert_called_once_with(self.accounts)
        ensure.assert_not_called()
        self.assertIn('--byte-stream', commands[0])
        self.assertEqual('0', commands[0][commands[0].index('--limit') + 1])


if __name__ == '__main__':
    unittest.main()
