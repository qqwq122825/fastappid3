from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]


class PublicDragLauncherTests(unittest.TestCase):
    def test_server_batch_accepts_dragged_txt_without_remote_path_access(self):
        text = (ROOT / 'start-windows-server.bat').read_text(
            encoding='utf-8').replace('\r\n', '\n')
        self.assertIn('if "%~1"=="" goto password_prompt', text)
        self.assertIn('set "ACCOUNT_FILE=%~f1"', text)
        self.assertIn('if /I not "%~x1"==".txt"', text)
        self.assertIn('--accounts "%ACCOUNT_FILE%"', text)
        self.assertIn('--host 0.0.0.0 --port 8777', text)
        self.assertIn('set GSA_LOCAL_FILE_ACCESS=0', text)

    def test_double_click_path_remains_available(self):
        text = (ROOT / 'start-windows-server.bat').read_text(encoding='utf-8')
        self.assertIn('if defined ACCOUNT_FILE goto launch_with_file', text)
        self.assertIn('web.py --host 0.0.0.0 --port 8777 --browser-select >>', text)


if __name__ == '__main__':
    unittest.main()
