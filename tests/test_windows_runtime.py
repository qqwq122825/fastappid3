import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import platform_runtime
import web


class WindowsRuntimeTests(unittest.TestCase):
    def test_windows_virtualenv_interpreter(self):
        with tempfile.TemporaryDirectory() as directory:
            python = Path(directory) / '.venv' / 'Scripts' / 'python.exe'
            python.parent.mkdir(parents=True)
            python.write_bytes(b'fixture')
            self.assertEqual(
                str(python),
                platform_runtime.venv_python(
                    directory, windows=True, fallback='fallback-python'))

    def test_windows_task_uses_new_process_group(self):
        self.assertEqual(
            {'creationflags': platform_runtime.CREATE_NEW_PROCESS_GROUP},
            platform_runtime.task_popen_kwargs(windows=True))
        self.assertEqual(
            {'start_new_session': True},
            platform_runtime.task_popen_kwargs(windows=False))

    def test_child_environment_is_utf8_without_overwriting_operator_values(self):
        self.assertEqual('1', platform_runtime.utf8_child_environment({})['PYTHONUTF8'])
        self.assertEqual(
            'custom',
            platform_runtime.utf8_child_environment(
                {'PYTHONIOENCODING': 'custom'})['PYTHONIOENCODING'])

    def test_windows_stop_dispatch_clears_persisted_task(self):
        record = {'pid': 321, 'pgid': 321, 'pid_start': 'token'}
        state = dict(web.STATE, proc=None)
        with mock.patch.object(web, 'STATE', state), \
             mock.patch.object(web, 'IS_WINDOWS', True), \
             mock.patch.object(web, '_active_task_record', return_value=record), \
             mock.patch.object(web, 'stop_windows_process_tree',
                               return_value=(True, True)) as stop, \
             mock.patch.object(web, '_clear_task_record') as clear:
            result = web.stop_job()
        self.assertTrue(result['ok'])
        self.assertTrue(result['forced'])
        stop.assert_called_once_with(321, timeout=2.0)
        clear.assert_called_once_with()

    def test_windows_cpu_and_pid_helpers_are_selected(self):
        with mock.patch.object(web, 'IS_WINDOWS', True), \
             mock.patch.object(web, 'windows_pid_start_token',
                               return_value='123.5') as token, \
             mock.patch.object(web, 'windows_process_tree_cpu_seconds',
                               return_value=9.75) as cpu:
            self.assertEqual('123.5', web._pid_start_token(77))
            self.assertEqual(9.75, web._process_group_cpu_seconds(77))
        token.assert_called_once_with(77)
        cpu.assert_called_once_with(77)

    def test_windows_launcher_files_exist(self):
        root = Path(__file__).resolve().parents[1]
        self.assertTrue((root / 'setup-windows.bat').is_file())
        self.assertTrue((root / 'start-windows.bat').is_file())
        self.assertTrue((root / 'start-windows-server.bat').is_file())
        self.assertTrue((root / 'open-firewall-8777.bat').is_file())
        server = (root / 'start-windows-server.bat').read_text('utf-8')
        setup = (root / 'setup-windows.bat').read_text('utf-8')
        self.assertIn('--host 0.0.0.0 --port 8777', server)
        self.assertIn('set /p "GSA_PASSWORD=', server)
        self.assertIn('if not exist ".venv\\Scripts\\python.exe"', setup)
        self.assertIn('verification\\verify_release.py', setup)
        self.assertNotIn('pip install', setup)
        self.assertNotIn('where py', setup)
        self.assertIn('CPython 3.13.17', (root / 'WINDOWS.md').read_text('utf-8'))


if __name__ == '__main__':
    unittest.main()
