import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "query_duplicate_accounts.py"


class StandaloneDuplicateQueryTests(unittest.TestCase):
    def run_query(self, text):
        temp = tempfile.TemporaryDirectory()
        root = Path(temp.name)
        source = root / "accounts.txt"
        output = root / "output"
        source.write_text(text, encoding="utf-8")
        result = subprocess.run(
            [sys.executable, str(SCRIPT), str(source), "--output-dir", str(output)],
            cwd=ROOT,
            text=True,
            capture_output=True,
        )
        return temp, output, result

    def test_user_example_exports_repeated_account_once(self):
        temp, output, result = self.run_query(
            "yuliang1990@icloud.com----Yuliang521\n"
            "xiaolin555@icloud.com----Xiaolin521\n"
            "zyzy1314520@icloud.com----ZYzy1314\n"
            "yuliang1990@icloud.com----Yuliang521\n"
            "yuliang1990@icloud.com----Yuliang521\n"
        )
        try:
            self.assertEqual(10, result.returncode, result.stdout + result.stderr)
            self.assertIn("Scanning account file [", result.stdout)
            self.assertIn("Exporting repeated credentials [", result.stdout)
            self.assertIn("100.00%", result.stdout)
            reports = list(output.glob("重复账号密码-*.txt"))
            self.assertEqual(1, len(reports))
            self.assertEqual(
                ["yuliang1990@icloud.com----Yuliang521 *3"],
                reports[0].read_text(encoding="utf-8-sig").splitlines(),
            )
        finally:
            temp.cleanup()

    def test_same_account_with_different_passwords_is_not_exact_duplicate(self):
        temp, output, result = self.run_query(
            "same@example.test----First1!\n"
            "same@example.test----Second2!\n"
        )
        try:
            self.assertEqual(0, result.returncode, result.stdout + result.stderr)
            self.assertFalse(list(output.glob("重复账号密码-*.txt")))
        finally:
            temp.cleanup()

    def test_same_password_on_different_accounts_is_not_account_duplicate(self):
        temp, output, result = self.run_query(
            "a@example.test----SamePassword1!\n"
            "b@example.test----SamePassword1!\n"
        )
        try:
            self.assertEqual(0, result.returncode, result.stdout + result.stderr)
            self.assertIn("[未发现重复账号密码组合]", result.stdout)
            self.assertFalse(list(output.glob("重复账号密码-*.txt")))
        finally:
            temp.cleanup()

    def test_account_comparison_is_case_insensitive(self):
        temp, output, result = self.run_query(
            "CaseUser@Example.Test----First1!\n"
            "caseuser@example.test----First1!\n"
        )
        try:
            self.assertEqual(10, result.returncode, result.stdout + result.stderr)
            report = next(output.glob("重复账号密码-*.txt"))
            self.assertEqual(
                ["caseuser@example.test----First1! *2"],
                report.read_text(encoding="utf-8-sig").splitlines(),
            )
        finally:
            temp.cleanup()

    def test_batch_accepts_argument_or_prompted_path(self):
        text = (ROOT / "query-duplicate-accounts.bat").read_text(encoding="ascii")
        self.assertIn('set "ACCOUNT_FILE=%~f1"', text)
        self.assertIn('set /p "ACCOUNT_FILE=', text)
        self.assertIn('query_duplicate_accounts.py "%ACCOUNT_FILE%"', text)
        self.assertIn("package_not_extracted", text)
        wrapper = (ROOT / "运行账号文件重复查询.bat").read_text(encoding="ascii")
        self.assertIn("query-duplicate-accounts.bat", wrapper)

    def test_server_startup_does_not_run_duplicate_password_query(self):
        text = (ROOT / "start-windows-server.bat").read_text(encoding="utf-8")
        self.assertNotIn("check_duplicate_passwords.py", text)
        self.assertNotIn("DUPLICATE_CHECK_RC", text)
        self.assertNotIn("count_text_source", text)


if __name__ == "__main__":
    unittest.main()
