import tempfile
import unittest
from pathlib import Path

from gsanode.preparation import IndexedLocalFileSource, PreparationService
from tools.generate_large_accounts import generate_file


class LargeAccountGeneratorTests(unittest.TestCase):
    def test_exact_size_and_every_line_remains_valid(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "two.txt"
            output = root / "large.txt"
            source.write_text(
                "first@example.test----one\nsecond@example.test----two\n",
                encoding="utf-8")
            written = generate_file(source, output, 1024 * 1024,
                                    block_bytes=64 * 1024)
            self.assertEqual(1024 * 1024, written)
            self.assertEqual(1024 * 1024, output.stat().st_size)
            with output.open(encoding="utf-8") as handle:
                rows = handle.readlines()
            self.assertGreater(len(rows), 10_000)
            self.assertTrue(all("----" in row for row in rows))
            self.assertEqual("first@example.test", rows[0].split("----", 1)[0])
            self.assertIn(rows[-1].split("----", 1)[0],
                          {"first@example.test", "second@example.test"})
            companion = Path(str(output) + ".idcheck-index.json")
            self.assertTrue(companion.is_file())
            service = PreparationService(root / "indexes")
            prepared = service.prepare(output)
            self.assertEqual(0, service.scan_count)
            self.assertEqual(len(rows), prepared.total)
            tail = list(IndexedLocalFileSource(prepared).iter_range(
                prepared.total - 2, 2))
            self.assertEqual(2, len(tail))


if __name__ == "__main__":
    unittest.main()
