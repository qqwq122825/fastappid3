"""Offline console regressions: fake HTTP streams and a stubbed JavaScript DOM."""
from __future__ import annotations

import importlib.util
import hashlib
import io
import json
import os
import shutil
import stat
import subprocess
import tempfile
import unittest
from email.message import Message
from html.parser import HTMLParser
from unittest.mock import Mock, patch


# Exercise saved source snapshots with exactly the same tests during rollback.
_source = os.environ.get('WEB_TEST_SOURCE')
if _source:
    _spec = importlib.util.spec_from_file_location('web_under_test', _source)
    web = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(web)
else:
    import web

import upload_store


def make_handler(path, payload=None, *, cookie=None, raw=None, length=None):
    handler = object.__new__(web.Handler)
    handler.path = path
    handler.headers = Message()
    handler.headers['Content-Type'] = 'application/json'
    if cookie is not None:
        handler.headers['Cookie'] = cookie
    body = raw if raw is not None else json.dumps(payload).encode('utf-8')
    handler.headers['Content-Length'] = str(len(body) if length is None else length)
    handler.rfile = io.BytesIO(body)
    handler.wfile = io.BytesIO()
    handler.close_connection = False
    handler._json = Mock(side_effect=lambda value: value)
    handler.send_response = Mock()
    handler.send_header = Mock()
    handler.end_headers = Mock()
    return handler


class ConsoleRequestTests(unittest.TestCase):
    def cookie(self):
        return 'gsa_auth=' + web._cookie_token()

    def test_exact_auth_cookie_is_accepted(self):
        handler = make_handler('/api/state', cookie='theme=light; ' + self.cookie())
        self.assertTrue(handler._authorized())

    def test_cookie_substrings_are_not_credentials(self):
        token = web._cookie_token()
        for cookie in (f'other_gsa_auth={token}', f'gsa_auth={token}extra',
                       f'session=gsa_auth={token}', f'gsa_auth="{token}extra"'):
            with self.subTest(cookie=cookie):
                self.assertFalse(make_handler('/api/state', cookie=cookie)._authorized())

    def test_missing_malformed_and_non_ascii_cookies_are_rejected(self):
        for cookie in (None, '', 'gsa_auth="unterminated', 'gsa_auth=\u00e9'):
            with self.subTest(cookie=cookie):
                self.assertFalse(make_handler('/api/state', cookie=cookie)._authorized())

    def test_saving_configuration_requires_login(self):
        handler = make_handler('/api/set-api', {'api': 'https://fixture.invalid/?num=1'})
        with patch.object(web, 'save_api') as save:
            response = handler._do_post()
        save.assert_not_called()
        self.assertTrue(response.get('need_login'))

    def test_authenticated_configuration_save_still_works(self):
        handler = make_handler('/api/set-api', {'api': 'https://fixture.invalid/?num=1'},
                               cookie=self.cookie())
        with patch.object(web, 'validate_proxy_api', return_value=True) as validate, \
             patch.object(web, 'save_api') as save:
            response = handler._do_post()
        validate.assert_called_once_with('https://fixture.invalid/?num={num}')
        save.assert_called_once_with('https://fixture.invalid/?num={num}')
        self.assertTrue(response['ok'])

    def test_diagnostics_reports_runtime_and_opt_in_benchmark(self):
        handler = make_handler('/api/diagnostics?benchmark=1', cookie=self.cookie())
        fixture = {'threading_lock': {'operations_per_second': 123}}
        with patch.object(web, 'is_running', return_value=False), \
             patch.object(web, 'runtime_benchmark', return_value=fixture) as bench:
            response = handler._do_get()
        bench.assert_called_once_with()
        self.assertEqual(fixture, response['benchmark'])
        self.assertIn('python', response['runtime'])
        self.assertIn('srp_backend', response['runtime'])

    def test_diagnostics_does_not_benchmark_during_a_task(self):
        handler = make_handler('/api/diagnostics?benchmark=1', cookie=self.cookie())
        with patch.object(web, 'is_running', return_value=True), \
             patch.object(web, 'runtime_benchmark') as bench:
            response = handler._do_get()
        bench.assert_not_called()
        self.assertIn('任务运行中', response['benchmark_error'])

    def test_runtime_benchmark_has_lock_and_srp_measurements(self):
        result = web.runtime_benchmark(thread_count=2, lock_loops=2, srp_loops=1)
        self.assertEqual(4, result['threading_lock']['operations'])
        self.assertEqual(4, result['semaphore_1']['operations'])
        self.assertEqual(1, result['srp']['operations'])
        self.assertGreater(result['srp']['milliseconds_per_operation'], 0)

    def test_supplier_error_is_rejected_before_configuration_save(self):
        handler = make_handler('/api/set-api', {'api': 'https://fixture.invalid/?num=1'},
                               cookie=self.cookie())
        with patch.object(web, 'validate_proxy_api',
                          side_effect=ValueError('供应商未返回代理：29776密码错误')), \
             patch.object(web, 'save_api') as save:
            response = handler._do_post()
        save.assert_not_called()
        self.assertIn('29776密码错误', response['error'])

    def test_masked_password_can_never_overwrite_saved_credential(self):
        handler = make_handler('/api/set-api',
                               {'api': 'https://proxy.invalid/list?password=***&num=1'},
                               cookie=self.cookie())
        with patch.object(web, 'validate_proxy_api') as validate, \
             patch.object(web, 'save_api') as save:
            response = handler._do_post()
        validate.assert_not_called()
        save.assert_not_called()
        self.assertIn('隐藏后的地址', response['error'])

    def test_invalid_secrets_json_is_preserved(self):
        with tempfile.TemporaryDirectory() as directory, \
             patch.object(web, 'HERE', directory):
            path = os.path.join(directory, 'secrets.json')
            original = b'{"keep": true,}'
            with open(path, 'wb') as handle:
                handle.write(original)
            with self.assertRaisesRegex(ValueError, '原文件未修改'):
                web.save_api('https://fixture.invalid/?num={num}')
            with open(path, 'rb') as handle:
                self.assertEqual(original, handle.read())

    def test_valid_secrets_save_preserves_fields_and_uses_private_mode(self):
        with tempfile.TemporaryDirectory() as directory, \
             patch.object(web, 'HERE', directory):
            path = os.path.join(directory, 'secrets.json')
            with open(path, 'w', encoding='utf-8') as handle:
                json.dump({'keep': 'value'}, handle)
            web.save_api('https://fixture.invalid/?num={num}')
            with open(path, encoding='utf-8') as handle:
                saved = json.load(handle)
            self.assertEqual('value', saved['keep'])
            self.assertEqual('https://fixture.invalid/?num={num}', saved['proxy_api'])
            self.assertEqual(0o600, stat.S_IMODE(os.stat(path).st_mode))

    def test_proxy_api_is_redacted_from_command_log(self):
        secret = 'https://proxy.invalid/list?token=fixture-secret&num={num}'
        logged = web.command_for_log(['python', 'run_mp.py', '--api', secret,
                                      '--threads', '100'])
        self.assertNotIn('fixture-secret', logged)
        self.assertNotIn(secret, logged)
        self.assertIn('--api', logged)
        self.assertIn('<proxy-api-redacted>', logged)
        self.assertEqual('socks5://user:***@proxy.invalid:9000/?token=***',
                         web.mask_api('socks5://user:secret@proxy.invalid:9000/?token=abc'))

    def test_invalid_secrets_json_error_reaches_client(self):
        handler = make_handler('/api/set-api', {'api': 'https://fixture.invalid/?num=1'},
                               cookie=self.cookie())
        with patch.object(web, 'validate_proxy_api', return_value=True), \
             patch.object(web, 'save_api', side_effect=ValueError('原文件未修改')):
            response = handler._do_post()
        self.assertIn('原文件未修改', response['error'])

    def test_login_can_set_cookie_without_existing_session(self):
        handler = make_handler('/api/login', {'password': 'fixture-password'})
        with patch.object(web, 'PASSWORD', 'fixture-password'):
            handler._do_post()
        self.assertEqual({'ok': True}, json.loads(handler.wfile.getvalue()))
        self.assertTrue(any(call.args[0] == 'Set-Cookie'
                            for call in handler.send_header.call_args_list))

    def test_non_object_json_is_reported_as_input_error(self):
        for payload in (None, [], 'text', 123, True):
            with self.subTest(payload=payload):
                handler = make_handler('/api/set-api', payload, cookie=self.cookie())
                with patch.object(web, 'save_api') as save:
                    response = handler._do_post()
                self.assertIn('error', response)
                save.assert_not_called()

    def test_invalid_content_length_is_rejected_before_reading(self):
        for length in ('invalid', -1):
            with self.subTest(length=length):
                handler = make_handler('/api/login', {}, length=length)
                handler.rfile = Mock()
                response = handler._do_post()
                self.assertIn('error', response)
                handler.rfile.read.assert_not_called()
                self.assertTrue(handler.close_connection)

    def test_oversize_body_closes_connection_without_reading(self):
        handler = make_handler('/api/upload?name=batch.txt', cookie=self.cookie(),
                               raw=b'', length=web.MAX_UPLOAD_BYTES + 1)
        handler.headers.replace_header('Content-Type', 'application/octet-stream')
        handler.rfile = Mock()
        response = handler._do_post()
        self.assertIn('40GB', response['error'])
        handler.rfile.read.assert_not_called()
        self.assertTrue(handler.close_connection)

    def test_compressed_upload_requires_page_refresh(self):
        handler = make_handler('/api/upload?name=batch.txt', cookie=self.cookie(), raw=b'gzip')
        handler.headers.replace_header('Content-Type', 'application/octet-stream')
        handler.headers['Content-Encoding'] = 'gzip'
        handler.rfile = Mock()
        response = handler._do_post()
        self.assertIn('不再压缩', response['error'])
        handler.rfile.read.assert_not_called()
        self.assertTrue(handler.close_connection)

    def test_empty_stop_request_is_still_valid(self):
        handler = make_handler('/api/stop', cookie=self.cookie(), raw=b'')
        with patch.object(web, 'stop_job', return_value={'ok': True}) as stop:
            response = handler._do_post()
        self.assertEqual({'ok': True}, response)
        stop.assert_called_once_with()

    def test_clear_devices_endpoint_calls_idle_pool_cleanup(self):
        handler = make_handler('/api/clear-devices', {}, cookie=self.cookie())
        with patch.object(web, 'clear_devices', return_value={'ok': True, 'cleared': 3}) as clear:
            response = handler._do_post()
        self.assertEqual({'ok': True, 'cleared': 3}, response)
        clear.assert_called_once_with()

    def test_clear_devices_removes_only_project_device_root(self):
        with tempfile.TemporaryDirectory() as directory:
            data = os.path.join(directory, 'data')
            root = os.path.join(data, 'devices-simple')
            os.makedirs(os.path.join(root, 'fixture'))
            with open(os.path.join(root, 'fixture', 'state.json'), 'w', encoding='utf-8') as handle:
                handle.write('{}')
            keep = os.path.join(data, 'accounts.txt')
            with open(keep, 'w', encoding='utf-8') as handle:
                handle.write('fixture')
            with patch.object(web, 'HERE', directory), \
                 patch.object(web, 'DEVICE_ROOT', root), \
                 patch.object(web, 'is_running', return_value=False):
                response = web.clear_devices()
            self.assertTrue(response['ok'])
            self.assertFalse(os.path.exists(root))
            self.assertTrue(os.path.exists(keep))

    def test_clear_devices_works_without_worker_dependencies_and_resets_live_count(self):
        with tempfile.TemporaryDirectory() as directory:
            data = os.path.join(directory, 'data')
            root = os.path.join(data, 'devices-simple')
            live = os.path.join(data, 'live.json')
            key = hashlib.sha256(web.DEVICE_ORIGIN.encode()).hexdigest()[:24]
            for slot in ('01', '02', '03'):
                os.makedirs(os.path.join(root, key, 'devices', slot))
            with open(live, 'w', encoding='utf-8') as handle:
                json.dump({'finished': True, 'device_registered': 3000,
                           'device_ready': 3000}, handle)
            with patch.object(web, 'HERE', directory), \
                 patch.object(web, 'LIVE', live), \
                 patch.object(web, 'DEVICE_ROOT', root), \
                 patch.object(web, 'is_running', return_value=False):
                response = web.clear_devices()
            self.assertEqual(3, response['cleared'])
            self.assertFalse(os.path.exists(root))
            with open(live, encoding='utf-8') as handle:
                state = json.load(handle)
            self.assertEqual(0, state['device_registered'])
            self.assertEqual(0, state['device_ready'])

    def test_clear_devices_refuses_while_task_is_running(self):
        with tempfile.TemporaryDirectory() as directory, \
             patch.object(web, 'HERE', directory), \
             patch.object(web, 'DEVICE_ROOT', os.path.join(directory, 'data', 'devices-simple')), \
             patch.object(web, 'is_running', return_value=True):
            response = web.clear_devices()
        self.assertIn('任务运行中', response['error'])

    def test_idle_state_reports_persistent_device_count(self):
        with tempfile.TemporaryDirectory() as directory:
            root = os.path.join(directory, 'devices-simple')
            key = hashlib.sha256(web.DEVICE_ORIGIN.encode()).hexdigest()[:24]
            devices = os.path.join(root, key, 'devices')
            for slot in ('01', '02', '03'):
                os.makedirs(os.path.join(devices, slot))
            live = os.path.join(directory, 'live.json')
            with open(live, 'w', encoding='utf-8') as handle:
                json.dump({'finished': True, 'device_registered': 999}, handle)
            with patch.object(web, 'LIVE', live), \
                 patch.object(web, 'DEVICE_ROOT', root), \
                 patch.object(web, '_active_task_record', return_value=None):
                state = web._live_state_uncached()
            self.assertEqual(3, state['device_registered'])
            self.assertEqual(3, state['device_ready'])
            self.assertEqual(3, state['device_total'])
        self.assertEqual('2026.11.30.2', state['version'])

    def test_linux_process_group_cpu_sums_parent_and_children(self):
        parent = '1 (parent) S 0 77 0 0 0 0 0 0 0 0 200 100 0 0 0 0 0 0 0 0\n'
        child = '2 (child) S 1 77 0 0 0 0 0 0 0 0 50 25 0 0 0 0 0 0 0 0\n'
        other = '3 (other) S 1 88 0 0 0 0 0 0 0 0 900 900 0 0 0 0 0 0 0 0\n'
        with patch.object(web.os.path, 'isdir', return_value=True), \
             patch.object(web.os, 'listdir', return_value=['1', '2', '3']), \
             patch.object(web.os, 'sysconf', return_value=100), \
             patch('builtins.open', side_effect=[io.StringIO(parent),
                                                 io.StringIO(child),
                                                 io.StringIO(other)]):
            self.assertEqual(3.75, web._process_group_cpu_seconds(77))

    def test_new_multi_process_run_removes_stale_result_files(self):
        with tempfile.TemporaryDirectory() as directory, \
             patch.object(web, 'HERE', directory), \
             patch.object(web, 'LIVE', os.path.join(directory, 'data', 'live.json')):
            data = os.path.join(directory, 'data')
            os.makedirs(data)
            stale = [os.path.join(data, 'live.json'),
                     os.path.join(data, 'live-p0.json'),
                     os.path.join(data, 'mp-p0.jsonl')]
            for path in stale:
                with open(path, 'w', encoding='utf-8') as handle:
                    handle.write('stale')
            keep = os.path.join(data, 'accounts.txt')
            with open(keep, 'w', encoding='utf-8') as handle:
                handle.write('fixture')
            web._LIVE_CACHE.update(at=123.0, data={'recent': ['stale']})
            web._reset_run_artifacts(2)
            self.assertTrue(all(not os.path.exists(path) for path in stale))
            self.assertTrue(os.path.exists(keep))
            self.assertEqual({'at': 0.0, 'data': None}, web._LIVE_CACHE)

    def test_unauthenticated_raw_upload_does_not_write_files(self):
        handler = make_handler('/api/upload', raw=b'fixture')
        handler.headers.replace_header('Content-Type', 'application/octet-stream')
        handler._upload_stream = Mock()
        response = handler._do_post()
        self.assertTrue(response.get('need_login'))
        handler._upload_stream.assert_not_called()
        self.assertTrue(handler.close_connection)

    def test_resumable_upload_init_calls_dedicated_store(self):
        handler = make_handler('/api/upload/init',
                               {'name': 'large.zip', 'size': 30 * 1024**3,
                                'resume_id': 'abc'}, cookie=self.cookie())
        expected = {'id': 'f' * 32, 'phase': 'uploading', 'received': 0}
        with patch.object(web, 'create_session', return_value=expected) as create:
            result = handler._do_post()
        self.assertEqual(expected, result)
        create.assert_called_once_with(web.UPLOAD_DIR, 'large.zip', 30 * 1024**3, 'abc')

    def test_resumable_chunk_streams_request_body_to_store(self):
        upload_id = 'f' * 32
        raw = b'chunk'
        handler = make_handler(f'/api/upload/chunk?id={upload_id}&offset=64',
                               cookie=self.cookie(), raw=raw)
        handler.headers.replace_header('Content-Type', 'application/octet-stream')
        expected = {'id': upload_id, 'received': 69, 'phase': 'uploading'}
        with patch.object(web, 'append_session', return_value=expected) as append:
            result = handler._do_post()
        self.assertEqual(expected, result)
        append.assert_called_once_with(handler.rfile, web.UPLOAD_DIR, upload_id,
                                       64, len(raw))

    def test_upload_finish_starts_one_background_processor(self):
        upload_id = 'e' * 32
        handler = make_handler('/api/upload/finish', {'id': upload_id},
                               cookie=self.cookie())
        status = {'id': upload_id, 'phase': 'queued'}
        with patch.object(web, 'claim_finalize', return_value=(True, status)), \
             patch.object(web, '_ensure_upload_worker') as ensure:
            result = handler._do_post()
        self.assertEqual(status, result)
        ensure.assert_called_once_with(upload_id)

    def test_upload_status_restarts_interrupted_background_processor(self):
        upload_id = 'd' * 32
        handler = make_handler(f'/api/upload-status?id={upload_id}',
                               cookie=self.cookie())
        status = {'id': upload_id, 'phase': 'analyzing', 'processed': 100}
        with patch.object(web, 'session_status', return_value=status), \
             patch.object(web, '_ensure_upload_worker') as ensure:
            result = handler._do_get()
        self.assertEqual(status, result)
        ensure.assert_called_once_with(upload_id)

    def test_raw_upload_streams_to_disk_and_strips_utf8_bom(self):
        class TrackingBytesIO(io.BytesIO):
            def __init__(self, value):
                super().__init__(value)
                self.requested = []

            def read(self, size=-1):
                self.requested.append(size)
                return super().read(size)

        with tempfile.TemporaryDirectory() as directory:
            uploads = os.path.join(directory, 'uploads')
            state_file = os.path.join(directory, 'current-accounts.json')
            state = dict(web.STATE)
            state.update(accounts='', pending_accounts=None, take_pending=False)
            raw = '\ufefffixture@example.com----password\n'.encode('utf-8')
            handler = make_handler('/api/upload?name=batch.txt', cookie=self.cookie(), raw=raw)
            handler.headers.replace_header('Content-Type', 'application/octet-stream')
            handler.rfile = TrackingBytesIO(raw)
            with patch.object(web, 'UPLOAD_DIR', uploads), \
                 patch.object(web, 'DEFAULT_ACCOUNTS', os.path.join(directory, 'accounts.txt')), \
                 patch.object(web, 'ACCOUNT_STATE', state_file), \
                 patch.object(web, 'STATE', state), \
                 patch.object(web, 'is_running', return_value=False), \
                 patch.object(web, 'UPLOAD_CHUNK_BYTES', 7), \
                 patch.object(upload_store.time, 'time_ns', return_value=1790000200000000000):
                result = handler._do_post()
            self.assertTrue(result['uploaded'])
            self.assertEqual(1, result['total'])
            with open(state['accounts'], 'rb') as handle:
                self.assertEqual(b'fixture@example.com----password\n', handle.read())
            self.assertGreater(len(handler.rfile.requested), 1)
            self.assertLessEqual(max(handler.rfile.requested), 7)

    def test_interrupted_stream_upload_removes_partial_file(self):
        with tempfile.TemporaryDirectory() as directory:
            uploads = os.path.join(directory, 'uploads')
            raw = b'partial'
            handler = make_handler('/api/upload?name=batch.txt', cookie=self.cookie(),
                                   raw=raw, length=len(raw) + 20)
            handler.headers.replace_header('Content-Type', 'application/octet-stream')
            with patch.object(web, 'UPLOAD_DIR', uploads), \
                 patch.object(upload_store.time, 'time_ns', return_value=1790000200000000000):
                result = handler._do_post()
            self.assertIn('上传中断', result['error'])
            residual = [os.path.join(root, name)
                        for root, _, names in os.walk(uploads) for name in names]
            self.assertEqual([], residual)

    def test_cached_account_history_uses_opaque_ids_and_selects_persistently(self):
        with tempfile.TemporaryDirectory() as directory:
            uploads = os.path.join(directory, 'uploads')
            os.makedirs(uploads)
            old = os.path.join(uploads, '1790000000-old.txt')
            new = os.path.join(uploads, '1790000100-new.txt')
            for path, account in ((old, 'old@example.com'), (new, 'new@example.com')):
                with open(path, 'w', encoding='utf-8') as handle:
                    handle.write(f'{account}----password\n')
            state_file = os.path.join(directory, 'current-accounts.json')
            state = dict(web.STATE)
            state.update(accounts=old, pending_accounts=None, take_pending=False)
            with patch.object(web, 'UPLOAD_DIR', uploads), \
                 patch.object(web, 'DEFAULT_ACCOUNTS', os.path.join(directory, 'accounts.txt')), \
                 patch.object(web, 'ACCOUNT_STATE', state_file), \
                 patch.object(web, 'STATE', state), \
                 patch.object(web, 'is_running', return_value=False):
                history = web.account_file_history()
                self.assertEqual({'1790000000-old.txt', '1790000100-new.txt'},
                                 {row['id'] for row in history['files']})
                self.assertTrue(all('path' not in row for row in history['files']))
                selected = web.select_account_file('1790000100-new.txt')
                self.assertTrue(selected['selected'])
                self.assertEqual(os.path.realpath(new), state['accounts'])
                with open(state_file, encoding='utf-8') as handle:
                    self.assertEqual(os.path.realpath(new), json.load(handle)['accounts'])

    def test_cached_account_selection_rejects_traversal_and_running_switch(self):
        with tempfile.TemporaryDirectory() as directory:
            uploads = os.path.join(directory, 'uploads')
            os.makedirs(uploads)
            path = os.path.join(uploads, 'fixture.txt')
            with open(path, 'w', encoding='utf-8') as handle:
                handle.write('fixture@example.com----password\n')
            with patch.object(web, 'UPLOAD_DIR', uploads), \
                 patch.object(web, 'DEFAULT_ACCOUNTS', os.path.join(directory, 'accounts.txt')):
                self.assertIsNone(web._resolve_account_file_id('../fixture.txt'))
                with patch.object(web, 'is_running', return_value=True):
                    self.assertIn('任务运行中', web.select_account_file('fixture.txt')['error'])

    def test_local_mode_selects_external_txt_without_copying(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, 'large.txt')
            with open(path, 'w', encoding='utf-8') as handle:
                handle.write('fixture@example.com----password\n')
            state_file = os.path.join(directory, 'current-accounts.json')
            state = dict(web.STATE)
            state.update(accounts=web.DEFAULT_ACCOUNTS, pending_accounts=None,
                         take_pending=False)
            with patch.object(web, 'LOCAL_FILE_ACCESS', True), \
                 patch.object(web, 'ACCOUNT_STATE', state_file), \
                 patch.object(web, 'STATE', state), \
                 patch.object(web, 'is_running', return_value=False), \
                 patch.object(web, 'analyse_accounts', return_value={
                     'path': path, 'name': 'large.txt', 'total': 1}):
                result = web.select_local_account_path(path)
                history = web.account_file_history()
            self.assertTrue(result['local_path'])
            self.assertEqual(os.path.realpath(path), state['accounts'])
            self.assertEqual('__local__', history['selected'])
            self.assertFalse(next(row for row in history['files']
                                  if row['id'] == '__local__')['deletable'])
            self.assertTrue(os.path.isfile(path))

    def test_local_path_endpoint_requires_loopback_host_and_client(self):
        handler = make_handler('/api/select-local-file', {'path': 'C:\\data\\x.txt'},
                               cookie=self.cookie())
        handler.client_address = ('127.0.0.1', 12345)
        handler.headers['Host'] = '127.0.0.1:8777'
        with patch.object(web, 'LOCAL_FILE_ACCESS', True), \
             patch.object(web, 'select_local_account_path',
                          return_value={'ok': True}) as select:
            self.assertEqual({'ok': True}, handler._do_post())
        select.assert_called_once_with('C:\\data\\x.txt')

        remote = make_handler('/api/select-local-file', {'path': 'C:\\data\\x.txt'},
                              cookie=self.cookie())
        remote.client_address = ('203.0.113.10', 12345)
        remote.headers['Host'] = 'server.example:8777'
        with patch.object(web, 'LOCAL_FILE_ACCESS', True), \
             patch.object(web, 'select_local_account_path') as select:
            response = remote._do_post()
        self.assertIn('127.0.0.1', response['error'])
        select.assert_not_called()

    def test_cached_account_delete_removes_selected_and_picks_newest_fallback(self):
        with tempfile.TemporaryDirectory() as directory:
            uploads = os.path.join(directory, 'uploads')
            os.makedirs(uploads)
            old = os.path.join(uploads, '1790000000-old.txt')
            selected = os.path.join(uploads, '1790000100-selected.txt')
            for path, account in ((old, 'old@example.com'),
                                  (selected, 'selected@example.com')):
                with open(path, 'w', encoding='utf-8') as handle:
                    handle.write(f'{account}----password\n')
            os.utime(old, (1790000000, 1790000000))
            os.utime(selected, (1790000100, 1790000100))
            state_file = os.path.join(directory, 'current-accounts.json')
            state = dict(web.STATE)
            state.update(accounts=selected, pending_accounts=None,
                         take_pending=False)
            with patch.object(web, 'UPLOAD_DIR', uploads), \
                 patch.object(web, 'DEFAULT_ACCOUNTS',
                              os.path.join(directory, 'accounts.txt')), \
                 patch.object(web, 'ACCOUNT_STATE', state_file), \
                 patch.object(web, 'STATE', state), \
                 patch.object(web, 'is_running', return_value=False):
                result = web.delete_account_file(os.path.basename(selected))
            self.assertTrue(result['ok'])
            self.assertFalse(os.path.exists(selected))
            self.assertEqual(os.path.realpath(old), state['accounts'])
            self.assertEqual('1790000000-old.txt', result['selected'])
            with open(state_file, encoding='utf-8') as handle:
                self.assertEqual(os.path.realpath(old), json.load(handle)['accounts'])

    def test_cached_account_delete_rejects_default_traversal_and_running(self):
        with tempfile.TemporaryDirectory() as directory:
            uploads = os.path.join(directory, 'uploads')
            os.makedirs(uploads)
            default = os.path.join(directory, 'accounts.txt')
            cached = os.path.join(uploads, 'fixture.txt')
            for path in (default, cached):
                with open(path, 'w', encoding='utf-8') as handle:
                    handle.write('fixture@example.com----password\n')
            with patch.object(web, 'UPLOAD_DIR', uploads), \
                 patch.object(web, 'DEFAULT_ACCOUNTS', default):
                with patch.object(web, 'is_running', return_value=False):
                    self.assertIn('不能删除',
                                  web.delete_account_file('__default__')['error'])
                    self.assertIn('不存在',
                                  web.delete_account_file('../fixture.txt')['error'])
                with patch.object(web, 'is_running', return_value=True):
                    self.assertIn('任务运行中',
                                  web.delete_account_file('fixture.txt')['error'])
            self.assertTrue(os.path.exists(default))
            self.assertTrue(os.path.exists(cached))

    def test_cached_account_batch_delete_validates_all_then_deletes_selected(self):
        with tempfile.TemporaryDirectory() as directory:
            uploads = os.path.join(directory, 'uploads')
            os.makedirs(uploads)
            first = os.path.join(uploads, '1790000000-first.txt')
            second = os.path.join(uploads, '1790000100-second.txt')
            keep = os.path.join(uploads, '1790000200-keep.txt')
            for path in (first, second, keep):
                with open(path, 'w', encoding='utf-8') as handle:
                    handle.write('fixture@example.com----password\n')
            state_file = os.path.join(directory, 'current-accounts.json')
            state = dict(web.STATE)
            state.update(accounts=first, pending_accounts=None, take_pending=False)
            patches = (patch.object(web, 'UPLOAD_DIR', uploads),
                       patch.object(web, 'DEFAULT_ACCOUNTS', os.path.join(directory, 'accounts.txt')),
                       patch.object(web, 'ACCOUNT_STATE', state_file),
                       patch.object(web, 'STATE', state),
                       patch.object(web, 'is_running', return_value=False))
            with patches[0], patches[1], patches[2], patches[3], patches[4]:
                rejected = web.delete_account_files([os.path.basename(first), '../bad.txt'])
                self.assertIn('不存在', rejected['error'])
                self.assertTrue(os.path.exists(first))
                result = web.delete_account_files(
                    [os.path.basename(first), os.path.basename(second), os.path.basename(first)])
            self.assertTrue(result['ok'])
            self.assertEqual(2, result['deleted_count'])
            self.assertFalse(os.path.exists(first))
            self.assertFalse(os.path.exists(second))
            self.assertTrue(os.path.exists(keep))
            self.assertEqual(os.path.realpath(keep), state['accounts'])

    def test_idle_upload_is_cached_and_selected_immediately(self):
        with tempfile.TemporaryDirectory() as directory:
            uploads = os.path.join(directory, 'uploads')
            state_file = os.path.join(directory, 'current-accounts.json')
            state = dict(web.STATE)
            state.update(accounts='', pending_accounts=None, take_pending=False)
            handler = make_handler('/api/upload')
            with patch.object(web, 'UPLOAD_DIR', uploads), \
                 patch.object(web, 'DEFAULT_ACCOUNTS', os.path.join(directory, 'accounts.txt')), \
                 patch.object(web, 'ACCOUNT_STATE', state_file), \
                 patch.object(web, 'STATE', state), \
                 patch.object(web, 'is_running', return_value=False), \
                 patch.object(upload_store.time, 'time', return_value=1790000200):
                result = handler._upload({'name': 'batch.txt',
                                          'content': 'fixture@example.com----password\n'})
            self.assertTrue(result['uploaded'])
            self.assertTrue(state['accounts'].endswith('1790000200-batch.txt'))
            self.assertFalse(state['take_pending'])

    def test_export_filename_does_not_accept_header_control_characters(self):
        for status in ('all\r\nX-Fixture: marker', '\u96ea', 'x' * 500):
            with self.subTest(status=status):
                handler = make_handler('/api/export')
                with patch('glob.glob', return_value=[]), \
                     patch('builtins.open', side_effect=FileNotFoundError):
                    handler._export(status, 'txt')
                values = [call.args[1] for call in handler.send_header.call_args_list
                          if call.args[0] == 'Content-Disposition']
                self.assertEqual(1, len(values))
                self.assertNotIn('\r', values[0])
                self.assertNotIn('\n', values[0])
                self.assertTrue(values[0].isascii())
                self.assertLess(len(values[0]), 150)

    def test_export_filename_contains_type_status_and_beijing_timestamp(self):
        cases = (
            ('txt', r'attachment; filename="export-accounts-timeout-\d{8}-\d{6}\.txt"'),
            ('csv', r'attachment; filename="export-details-timeout-\d{8}-\d{6}\.csv"'),
        )
        for fmt, expected in cases:
            with self.subTest(fmt=fmt):
                handler = make_handler('/api/export')
                with patch('glob.glob', return_value=[]), \
                     patch('builtins.open', side_effect=FileNotFoundError):
                    handler._export('timeout', fmt)
                values = [call.args[1] for call in handler.send_header.call_args_list
                          if call.args[0] == 'Content-Disposition']
                self.assertEqual(1, len(values))
                self.assertRegex(values[0], expected)

    def test_rejected_body_response_advertises_connection_close(self):
        handler = make_handler('/api/login')
        handler.close_connection = True
        handler._send(b'{}')
        handler.send_header.assert_any_call('Connection', 'close')


class ParsedHTML(HTMLParser):
    def __init__(self, source):
        super().__init__(convert_charrefs=True)
        self.tags = []
        self.text = []
        self.titles = []
        self.feed(source)

    def handle_starttag(self, tag, attrs):
        self.tags.append(tag)
        self.titles.extend(value for key, value in attrs if key == 'title')

    def handle_data(self, data):
        self.text.append(data)


@unittest.skipUnless(shutil.which('node'), 'Node.js is required for inline JavaScript tests')
class ConsoleRenderingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fixture = '<b>fixture</b> & "quoted"'
        row = {key: cls.fixture for key in
               ('email', 'status', 'detail', 'cpu', 'thread_cpu_ms', 'slot', 'http', 'ec')}
        row.update(ms=1250, attempts=2, proxy_entries=['gate:1000', 'gate:1001'],
                   proxy_changed=True, proxy_change_count=1, retry_ip_ms=[12.4])
        # Run the actual inline page script. Browser APIs are inert stubs, and
        # initial fetch calls never resolve; no network or worker is involved.
        script = r'''
const fs = require('node:fs');
const vm = require('node:vm');
const input = JSON.parse(fs.readFileSync(0, 'utf8'));
const elements = new Map();
function element(id) {
  if (!elements.has(id)) elements.set(id, {
    value: '1', style: {}, classList: {add(){}, remove(){}},
    addEventListener(){}, focus(){}, innerHTML: '', textContent: ''
  });
  return elements.get(id);
}
const context = vm.createContext({
  document: {getElementById: element}, window: {},
  fetch: () => new Promise(() => {}), setInterval(){}, setTimeout(){},
  clearTimeout(){}, AbortController, console, fixtureRow: input.row,
  fixtureText: input.fixture
});
new vm.Script(input.source, {filename: 'web-inline.js'}).runInContext(context);
(async () => {
  const row = vm.runInContext('rowHtml(fixtureRow, fixtureText)', context);
  context.fetch = async () => ({json: async () => ({error: input.fixture})});
  await vm.runInContext('TICK_RUNNING = false; tick()', context);
  const error = element('stateTag').innerHTML;
  vm.runInContext("HIST={rows:[fixtureRow],total:1}; LAST={done:1,recent:[fixtureRow]}; $('filter').value='timeout'; renderRows();", context);
  context.fetch = async () => ({ok: true, status: 200,
    text: async () => JSON.stringify({ok:true,total:2})});
  await vm.runInContext('start()', context);
  const reset = vm.runInContext("({filter:$('filter').value,hist:HIST,last:LAST,rows:$('rows').innerHTML,hint:$('tblHint').textContent})", context);
  const timeoutChanged = vm.runInContext("timeoutDetailText({status:'timeout',attempts:3,proxy_entries:['gate:1000','gate:1001'],proxy_changed:true,proxy_change_count:1,retry_ip_ms:[12.4]},false)", context);
  const timeoutSame = vm.runInContext("timeoutDetailText({status:'timeout',attempts:2,proxy_entries:['gate:1000','gate:1000'],proxy_changed:false,proxy_change_count:0,retry_ip_ms:[8]},false)", context);
  const nonTimeout = vm.runInContext("timeoutDetailText({status:'locked'},false)", context);
  const timeoutPayload = vm.runInContext('timeoutDetailPayload(fixtureRow)', context);
  const timeoutRow = vm.runInContext("rowHtml({email:'wait@example.invalid',status:'timeout',http:503,attempts:5,retry_reason:'http=503',proxy_entries:['gate:1000','gate:1001'],proxy_changed:true,proxy_change_count:1,retry_ip_ms:[12.4],detail:'fixture'},1)", context);
  console.log(JSON.stringify({row, error, reset, timeoutChanged, timeoutSame,
    nonTimeout, timeoutPayload, timeoutRow}));
})().catch(error => { console.error(error); process.exitCode = 1; });
'''
        source = web.PAGE.split('<script>', 1)[1].split('</script>', 1)[0]
        result = subprocess.run(
            [shutil.which('node'), '-e', script],
            input=json.dumps({'source': source, 'row': row, 'fixture': cls.fixture}),
            capture_output=True, text=True, timeout=10, check=True)
        cls.rendered = json.loads(result.stdout)

    def test_result_text_is_not_interpreted_as_markup(self):
        for name in ('row',):
            with self.subTest(renderer=name):
                parsed = ParsedHTML(self.rendered[name])
                self.assertNotIn('b', parsed.tags)
                self.assertIn(self.fixture, ''.join(parsed.text))

    def test_detail_tooltip_preserves_literal_text(self):
        for name in ('row',):
            with self.subTest(renderer=name):
                self.assertEqual([self.fixture], ParsedHTML(self.rendered[name]).titles)

    def test_duration_keeps_seconds_format(self):
        for name in ('row',):
            with self.subTest(renderer=name):
                self.assertIn('1.25', ParsedHTML(self.rendered[name]).text)

    def test_timeout_detail_records_only_real_entry_changes(self):
        self.assertIn('超时详情', web.PAGE)
        self.assertIn('colspan="14"', web.PAGE)
        self.assertIn('已换入口 1 次', self.rendered['timeoutChanged'])
        self.assertIn('重试 2 次', self.rendered['timeoutChanged'])
        self.assertIn('入口未变', self.rendered['timeoutSame'])
        self.assertEqual('', self.rendered['nonTimeout'])

    def test_timeout_detail_button_exposes_modal_payload(self):
        parsed = ParsedHTML(self.rendered['timeoutRow'])
        self.assertIn('button', parsed.tags)
        self.assertIn('详情', parsed.text)
        self.assertIn('id="timeoutModal"', web.PAGE)
        self.assertIn('id="timeoutRoute"', web.PAGE)
        self.assertIn('openTimeoutDetail(JSON.parse', web.PAGE)
        self.assertEqual(self.fixture, self.rendered['timeoutPayload']['email'])

    def test_error_text_is_not_interpreted_as_markup(self):
        parsed = ParsedHTML(self.rendered['error'])
        self.assertNotIn('b', parsed.tags)
        self.assertIn(self.fixture, ''.join(parsed.text))

    def test_successful_start_clears_old_rows_and_filter(self):
        reset = self.rendered['reset']
        self.assertEqual('all', reset['filter'])
        self.assertIsNone(reset['hist'])
        self.assertEqual(0, reset['last']['done'])
        self.assertEqual(2, reset['last']['total'])
        self.assertEqual([], reset['last']['recent'])
        self.assertIn('还没有结果', reset['rows'])
        self.assertEqual('实时刷新', reset['hint'])

    def test_page_exposes_clear_devices_control(self):
        self.assertIn('id="clearDevices"', web.PAGE)

    def test_page_exposes_device_usage_limit(self):
        self.assertIn('id="deviceMaxUses"', web.PAGE)
        self.assertIn('device_max_uses:settings.deviceMaxUses', web.PAGE)
        self.assertIn("const DEVICE_MAX_USES_KEY = 'gsa.device_max_uses'", web.PAGE)
        self.assertIn("const TASK_SETTINGS_KEY = 'gsa.task_settings.v1'", web.PAGE)
        self.assertIn('const settings = saveTaskSettings();', web.PAGE)
        self.assertIn('localStorage.getItem(TASK_SETTINGS_KEY)', web.PAGE)
        self.assertIn('TASK_CHECK_FIELDS', web.PAGE)
        self.assertIn('restoreTaskSettings(); loadAccounts()', web.PAGE)
        self.assertIn('class="device-maintenance"', web.PAGE)
        self.assertIn('class="btn danger-outline"', web.PAGE)
        self.assertIn('class="task-actions"', web.PAGE)
        self.assertIn("post('/api/clear-devices')", web.PAGE)
        self.assertIn('确定清空所有已注册设备', web.PAGE)

    def test_total_concurrency_is_split_across_processes(self):
        self.assertIn('type="hidden" id="processes" value="8"', web.PAGE)
        self.assertIn('id="totalConcurrency" value="800"', web.PAGE)
        self.assertIn('id="coreCount" value="8"', web.PAGE)
        self.assertIn('id="threads" value="100"', web.PAGE)
        self.assertIn("const t=Math.max(1, Math.ceil(requested/p));", web.PAGE)
        self.assertIn("$('processes').value=String(p);", web.PAGE)
        self.assertIn("$('threads').value=String(t);", web.PAGE)
        self.assertIn('total_concurrency:settings.totalConcurrency', web.PAGE)
        self.assertIn("$('totalConcurrency').addEventListener('input', syncConcurrency)", web.PAGE)
        self.assertIn("$('coreCount').addEventListener('input', syncConcurrency)", web.PAGE)
        self.assertIn('id="concurrencySplit"', web.PAGE)
        self.assertNotIn('id="rechint"', web.PAGE)

    def test_result_rows_show_device_identity_and_usage(self):
        self.assertIn('>设备ID</th>', web.PAGE)
        self.assertIn('>使用</th>', web.PAGE)
        self.assertIn("r.device_id || '--'", web.PAGE)
        self.assertIn('deviceUses > deviceLimit', web.PAGE)
        self.assertIn("deviceOver?'⚠ '", web.PAGE)

    def test_valid_results_have_summary_counter_and_filter(self):
        self.assertIn('id="sValid"', web.PAGE)
        self.assertIn('<option value="valid">密码正确</option>', web.PAGE)
        self.assertIn("setStat('sValid', by.valid)", web.PAGE)
        self.assertIn("valid:'密码正确'", web.PAGE)
        self.assertNotIn('id="sMac"', web.PAGE)
        self.assertNotIn('<option value="need_mac">需要真机</option>', web.PAGE)
        self.assertIn('need_mac', web._OTHER_RESULT_STATUSES)
        self.assertNotIn('duplicate_skipped', web._OTHER_RESULT_STATUSES)
        self.assertIn('OTHER_RESULT_STATUSES.reduce(', web.PAGE)
        self.assertNotIn('__OTHER_RESULT_STATUSES__', web.PAGE)

    def test_not_active_results_have_summary_filter_and_label(self):
        self.assertIn('id="sInactive"', web.PAGE)
        self.assertIn('<option value="not_active">未激活</option>', web.PAGE)
        self.assertIn("setStat('sInactive', by.not_active)", web.PAGE)
        self.assertIn("not_active:'未激活'", web.PAGE)

    def test_web_review_result_has_visible_column_and_labels(self):
        self.assertIn('>Web复核</th>', web.PAGE)
        self.assertIn('function webReviewHtml(r)', web.PAGE)
        self.assertIn("web_timeout:'复核超时'", web.PAGE)
        self.assertIn("repair_unspecified:'仍无法细分'", web.PAGE)
        self.assertIn('authType=${r.web_auth_type}', web.PAGE)
        self.assertIn('`\u6362IP ${r.web_proxy_rotations}`', web.PAGE)
        self.assertIn("need_2fa:'双重验证'", web.PAGE)
        self.assertIn('仅 au=repair 需要 Web 复核', web.PAGE)


if __name__ == '__main__':
    unittest.main()
