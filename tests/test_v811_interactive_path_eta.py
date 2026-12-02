from pathlib import Path
import unittest

ROOT=Path(__file__).resolve().parents[1]

class InteractivePathEtaTests(unittest.TestCase):
    def test_server_prompt_accepts_typed_or_cmd_dragged_path(self):
        text=(ROOT/'start-windows-server.bat').read_text(encoding='utf-8')
        password=text.index('Enter a strong console password')
        account=text.index('Account .txt path (drag here, then Enter; blank = choose in browser)')
        self.assertLess(password,account)
        self.assertIn('set "ACCOUNT_INPUT=%ACCOUNT_INPUT:"=%"',text)
        self.assertIn('for %%I in ("%ACCOUNT_INPUT%") do set "ACCOUNT_FILE=%%~fI"',text)
        self.assertIn('--accounts "%ACCOUNT_FILE%"',text)
        self.assertIn('set GSA_LOCAL_FILE_ACCESS=0',text)
        self.assertIn('--host 0.0.0.0 --port 8777',text)

    def test_eta_uses_hours_minutes_and_seconds(self):
        text=(ROOT/'web.py').read_text(encoding='utf-8')
        self.assertIn('function formatRemainingSeconds(value)',text)
        self.assertIn('if(seconds >= 3600)',text)
        self.assertIn("hours+'小时'+minutes+'分'+(seconds%60)+'秒'",text)
        self.assertEqual(3,text.count('formatRemainingSeconds('))
        self.assertNotIn("Math.floor(s/60)+'分'",text)

if __name__=='__main__':
    unittest.main()
