from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from gsanode.preparation import (INDEX_FORMAT_VERSION, IndexedLocalFileSource,
                                 PreparationService, SourceChangedError)


class Task2PreparationTest(unittest.TestCase):
    def test_windows_skips_unsupported_directory_fsync(self):
        fixture = Path("fixture-directory")
        with mock.patch("gsanode.preparation.os.name", "nt"), \
             mock.patch("gsanode.preparation.os.open") as open_directory:
            PreparationService._fsync_directory(fixture)
        open_directory.assert_not_called()

    def make_service(self, root, **overrides):
        options = dict(checkpoint_every=3, checkpoint_bytes=64,
                       max_record_bytes=128, lock_timeout=5)
        options.update(overrides)
        return PreparationService(Path(root) / "indexes", **options)

    def test_parser_boundaries_and_source_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "accounts.txt"
            path.write_bytes(
                b"\xef\xbb\xbfalpha@example.test----one\r\n"
                b"\r\n"
                b"bad line\r"
                b"beta@example.test----two\n"
                b"beta@example.test----two\r\n"
                b"gamma@example.test----\n"
                b"tail@example.test----last")
            prepared = self.make_service(tmp).prepare(path)
            meta = prepared.metadata
            self.assertEqual(INDEX_FORMAT_VERSION, meta["index_format_version"])
            self.assertEqual(5, meta["total_valid"])
            self.assertEqual(1, meta["format_errors"])
            self.assertEqual(1, meta["empty_lines"])
            rows = list(IndexedLocalFileSource(prepared).iter_range(0, 20))
            self.assertEqual(list(range(5)), [row.row_id for row in rows])
            self.assertEqual(
                ["alpha@example.test", "beta@example.test", "beta@example.test",
                 "gamma@example.test", "tail@example.test"],
                [row.account for row in rows])
            self.assertEqual("", rows[3].password)

    def test_random_ranges_match_source_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "accounts.txt"
            expected = [(f"user{i}@example.test", f"pw{i}") for i in range(101)]
            path.write_text("".join(f"{a}----{p}\n" for a, p in expected),
                            encoding="utf-8")
            source = IndexedLocalFileSource(self.make_service(tmp).prepare(path))
            for start, count in ((0, 1), (0, 101), (1, 7), (49, 31), (100, 5),
                                 (101, 1), (500, 10)):
                actual = [(row.account, row.password)
                          for row in source.iter_range(start, count)]
                self.assertEqual(expected[start:start + count], actual)

    def test_concurrent_prepare_scans_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "accounts.txt"
            path.write_text("".join(
                f"u{i}@example.test----p{i}\n" for i in range(2000)),
                encoding="utf-8")
            service = self.make_service(tmp)
            with ThreadPoolExecutor(max_workers=6) as pool:
                prepared = list(pool.map(lambda _: service.prepare(path), range(6)))
            self.assertEqual(1, service.scan_count)
            self.assertEqual(1, len({item.index_path for item in prepared}))
            self.assertEqual(1, len({item.metadata["source_sha256"] for item in prepared}))

    def test_middle_edit_same_size_invalidates_locator(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "accounts.txt"
            path.write_text("a@example.test----one\nb@example.test----two\n",
                            encoding="utf-8")
            service = self.make_service(tmp)
            first = service.prepare(path)
            old_times = (path.stat().st_atime_ns, path.stat().st_mtime_ns)
            raw = path.read_bytes().replace(b"b@example", b"c@example")
            path.write_bytes(raw)
            os.utime(path, ns=old_times)
            second = service.prepare(path)
            self.assertEqual(2, service.scan_count)
            self.assertNotEqual(first.metadata["source_sha256"],
                                second.metadata["source_sha256"])

    def test_oversized_record_is_drained_and_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "accounts.txt"
            path.write_bytes(
                b"x" * 1000 + b"----pw\n" + b"ok@example.test----pw\n")
            prepared = self.make_service(tmp, max_record_bytes=128).prepare(path)
            self.assertEqual(1, prepared.metadata["oversized_lines"])
            self.assertEqual(1, prepared.metadata["format_errors"])
            rows = list(IndexedLocalFileSource(prepared).iter_range(0, 2))
            self.assertEqual(["ok@example.test"], [row.account for row in rows])

    def test_prepared_reader_rejects_changed_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "accounts.txt"
            path.write_text("a@example.test----one\n", encoding="utf-8")
            prepared = self.make_service(tmp).prepare(path)
            path.write_text("b@example.test----two\n", encoding="utf-8")
            with self.assertRaises(SourceChangedError):
                IndexedLocalFileSource(prepared)

    def test_publication_leaves_no_temporary_index(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "accounts.txt"
            path.write_text("a@example.test----one\n", encoding="utf-8")
            service = self.make_service(tmp)
            prepared = service.prepare(path)
            self.assertTrue(Path(prepared.index_path).is_file())
            leftovers = [p for p in (Path(tmp) / "indexes").iterdir()
                         if p.name.endswith(".tmp")]
            self.assertEqual([], leftovers)

    def test_progress_is_durable_and_metadata_has_no_accounts(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "accounts.txt"
            path.write_text("secret@example.test----unique-secret-4917\n",
                            encoding="utf-8")
            service = self.make_service(tmp)
            prepared = service.prepare(path)
            progress_path = service._progress_path(path.resolve())
            progress = json.loads(progress_path.read_text(encoding="utf-8"))
            self.assertEqual("ready", progress["state"])
            self.assertEqual(path.stat().st_size, progress["bytes_done"])
            serialized = json.dumps(prepared.metadata, ensure_ascii=False)
            self.assertNotIn("secret@example.test", serialized)
            self.assertNotIn("unique-secret-4917", serialized)


if __name__ == "__main__":
    unittest.main()
