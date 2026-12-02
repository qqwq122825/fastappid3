import codecs
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "split_account_file.py"


class AccountFileSplitTests(unittest.TestCase):
    def test_line_safe_parts_respect_size_and_reconstruct_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "large accounts.txt"
            lines = [f"user{i:06d}@example.test----Password{i:06d}!\r\n" for i in range(60000)]
            source.write_bytes(codecs.BOM_UTF8 + "".join(lines).encode("utf-8"))
            output = root / "parts"
            result = subprocess.run(
                [sys.executable, str(SCRIPT), str(source), "--size-mib", "1", "--output-dir", str(output)],
                cwd=ROOT, text=True, capture_output=True,
            )
            self.assertEqual(0, result.returncode, result.stdout + result.stderr)
            parts = sorted(output.glob("*.part-*.txt"))
            self.assertGreater(len(parts), 1)
            self.assertTrue(all(item.stat().st_size <= 1024 * 1024 for item in parts))
            rebuilt = b"".join(item.read_bytes()[len(codecs.BOM_UTF8):] for item in parts)
            self.assertEqual("".join(lines).encode("utf-8"), rebuilt)
            self.assertIn("100.00%", result.stdout)
            self.assertTrue((output / "切片摘要.txt").is_file())

    def test_batch_uses_512_mib_default(self):
        text = (ROOT / "split-account-file-512mb.bat").read_text(encoding="ascii")
        self.assertIn("split_account_file.py", text)
        self.assertIn('set "SLICE_MIB=512"', text)
        self.assertIn("press Enter for 512", text)
        self.assertIn('--size-mib "%SLICE_MIB%"', text)
        wrapper = (ROOT / "运行512MB切片.bat").read_text(encoding="ascii")
        self.assertIn("split-account-file-512mb.bat", wrapper)


if __name__ == "__main__":
    unittest.main()
