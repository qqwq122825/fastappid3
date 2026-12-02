import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from gsanode.preparation import PreparationService
import run_mp
import web


def wait_for_preparation(path):
    """Wait for worker cleanup before removing its temporary source/index."""
    deadline = time.monotonic() + 5
    real = str(Path(path).resolve())
    while True:
        with web._SOURCE_PREP_WORKERS_LOCK:
            active = real in web._SOURCE_PREP_WORKERS
        if not active:
            return
        if time.monotonic() >= deadline:
            raise AssertionError('background preparation did not finish')
        time.sleep(0.01)


class Task3PreparationIntegrationTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.service = PreparationService(self.root / "indexes",
                                          checkpoint_every=4,
                                          checkpoint_bytes=128)
        self.old_service = web._SOURCE_PREPARATION
        self.old_cache = web._ACCOUNT_CACHE
        web._SOURCE_PREPARATION = self.service
        web._ACCOUNT_CACHE = {}

    def tearDown(self):
        web._SOURCE_PREPARATION = self.old_service
        web._ACCOUNT_CACHE = self.old_cache
        self.temp.cleanup()

    def make_source(self, count=12):
        path = self.root / "accounts.txt"
        path.write_text("".join(
            f"user{i}@example.test----pw{i}\n" for i in range(count)) +
            "bad-line\n\n", encoding="utf-8")
        return path

    def test_page_analysis_reuses_one_preparation_without_samples(self):
        path = self.make_source()
        first = web.analyse_accounts(str(path), wait=True)
        second = web.analyse_accounts(str(path), wait=True)
        self.assertEqual(1, self.service.scan_count)
        self.assertEqual(12, first["valid_total"])
        self.assertEqual(13, first["total"])
        self.assertEqual(1, first["format_error"])
        self.assertEqual(first, second)
        self.assertNotIn("samples", first)
        self.assertNotIn("user0@example.test", json.dumps(first))

    def test_large_unprepared_source_returns_immediately_as_preparing(self):
        path = self.make_source(50)
        with patch.object(web, "INLINE_PREPARATION_BYTES", 1), \
             patch.object(web, "_ensure_source_preparation", return_value=True) as start:
            info = web.analyse_accounts(str(path), wait=False)
        self.assertTrue(info["preparing"])
        self.assertEqual("preparing", info["source_state"])
        self.assertEqual(0, self.service.scan_count)
        start.assert_called_once_with(str(path.resolve()))

    def test_uploaded_source_and_page_share_the_same_index(self):
        path = self.make_source(20)
        state = dict(web.STATE, proc=None, take_pending=False)
        with patch.object(web, "STATE", state), \
             patch.object(web, "is_running", return_value=False), \
             patch.object(web, "_remember_accounts"):
            uploaded = web._finish_uploaded_path(str(path))
            wait_for_preparation(path)
            selected = web.analyse_accounts(str(path), wait=False)
        self.assertTrue(uploaded["uploaded"])
        self.assertEqual(20, selected["valid_total"])
        self.assertEqual(1, self.service.scan_count)

    def test_run_mp_count_uses_published_metadata_not_source_scan(self):
        path = self.make_source(17)
        prepared = self.service.prepare(path)
        self.assertEqual(17, run_mp.count_accounts(
            str(path), prepared.index_path))
        fake = Mock(total=91)
        with patch.object(run_mp.PreparationService, "load_index",
                          return_value=fake) as load, \
             patch("builtins.open", side_effect=AssertionError("source rescanned")):
            self.assertEqual(91, run_mp.count_accounts("source.txt", "source.fidx"))
        load.assert_called_once_with("source.fidx", "source.txt")

    def test_upload_status_uses_preparing_phase(self):
        path = self.make_source(2)
        updates = []

        def update(_directory, _upload_id, **changes):
            updates.append(changes)
            return changes

        def finish(_path, progress=None):
            if progress:
                progress(path.stat().st_size, path.stat().st_size)
            return {"total": 2, "valid_total": 2}

        with patch.object(web, "session_record",
                          return_value={"final_path": str(path)}), \
             patch.object(web, "update_session", side_effect=update), \
             patch.object(web, "_finish_uploaded_path", side_effect=finish):
            web._process_upload_session("a" * 32)
        self.assertEqual("preparing", updates[0]["phase"])
        self.assertEqual(2, updates[-1]["result"]["valid_total"])
        self.assertEqual(path.stat().st_size,
                         updates[-1]["stage_reads"]["preparation"])
        self.assertEqual("done", updates[-1]["phase"])

    def test_ready_index_nonfirst_start_uses_physical_byte_route(self):
        path = self.make_source(20)
        prepared = self.service.prepare(path)
        data = self.root / "data"
        data.mkdir()
        state = dict(web.STATE, proc=None, take_pending=False,
                     log=str(data / "run.log"))
        process = Mock(pid=__import__("os").getpid())
        with patch.object(web, "STATE", state), \
             patch.object(web, "HERE", str(self.root)), \
             patch.object(web, "LIVE", str(data / "live.json")), \
             patch.object(web, "TASK_STATE", str(data / "task-process.json")), \
             patch.object(web, "is_running", return_value=False), \
             patch.object(web, "proxy_api", return_value="http://proxy/{num}"), \
             patch.object(web, "_write_task_history_record"), \
             patch.object(web.subprocess, "Popen", return_value=process) as launch:
            result = web.start_job(str(path), 5, 0, processes=2, start_line=7)
        self.assertTrue(result["ok"])
        command = launch.call_args.args[0]
        launch.call_args.kwargs["stdout"].close()
        self.assertEqual("7", command[command.index("--start-line") + 1])
        self.assertIn("--byte-stream", command)
        self.assertNotIn("--source-index", command)
        self.assertNotIn("--offset", command)
        self.assertEqual(20, self.service.lookup(path).total)


if __name__ == "__main__":
    unittest.main()
