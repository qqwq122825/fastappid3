import io
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import simple
import upload_store
import web


ROOT = Path(__file__).resolve().parents[1]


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


class IndexedSourcePreparationTests(unittest.TestCase):
    def test_upload_accepts_ten_gigabytes_contract(self):
        self.assertEqual(10 * 1024**3, upload_store.MAX_UPLOAD_BYTES)
        self.assertIn(
            'const MAX_UPLOAD_BYTES = 10 * 1024 * 1024 * 1024;', web.PAGE)

    def test_upload_writes_first_and_rejects_bad_utf8_during_finalize(self):
        with tempfile.TemporaryDirectory() as td:
            session = upload_store.create_session(td, 'bad.txt', 1)
            state = upload_store.append_session(
                io.BytesIO(b'\xff'), td, session['id'], 0, 1, chunk_size=1)
            self.assertEqual(1, state['received'])
            self.assertNotIn('line_counts', state)
            upload_store.claim_finalize(td, session['id'])
            with self.assertRaises(upload_store.UploadError):
                upload_store.finalize_session(td, session['id'])

    def test_completed_upload_is_scanned_once_and_gets_exact_total(self):
        raw = (b'a@example.com----one\n'
               b'bad-line\n'
               b'b@example.com----two\n')
        with tempfile.TemporaryDirectory() as td:
            session = upload_store.create_session(td, 'ok.txt', len(raw))
            upload_store.append_session(
                io.BytesIO(raw), td, session['id'], 0, len(raw), chunk_size=3)
            upload_store.claim_finalize(td, session['id'])
            path = upload_store.finalize_session(td, session['id'])
            service = web.PreparationService(Path(td) / 'indexes')
            with patch.object(web, '_SOURCE_PREPARATION', service), \
                    patch.object(web, 'ACCOUNT_STATE', str(Path(td) / 'current.json')), \
                    patch.object(web, 'UPLOAD_DIR', td), \
                    patch.object(web, 'STATE', dict(web.STATE, proc=None)), \
                    patch.object(web, 'is_running', return_value=False):
                result = web._finish_uploaded_path(path)
                self.assertTrue(result['uploaded'])
                wait_for_preparation(path)
                result = web.analyse_accounts(path, wait=False)
            self.assertEqual(3, result['total'])
            self.assertEqual(2, result['valid_total'])
            self.assertEqual(1, result['format_error'])
            self.assertEqual(1, service.scan_count)
            self.assertTrue(Path(service.lookup(path).index_path).is_file())

    def test_normal_txt_starts_streaming_then_reuses_completed_index(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / 'accounts.txt'
            path.write_text('a----p\n', encoding='utf-8')
            service = web.PreparationService(Path(td) / 'indexes')
            with patch.object(web, '_SOURCE_PREPARATION', service):
                self.assertTrue(web._use_byte_stream(str(path)))
                service.prepare(path)
                self.assertFalse(web._use_byte_stream(str(path)))

    def test_preparation_progress_exposes_growing_partial_totals(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / 'large.txt'
            path.write_text(''.join(f'u{i}----p\n' for i in range(120_000)),
                            encoding='utf-8')
            service = web.PreparationService(Path(td) / 'indexes')
            seen = []
            service.prepare(path, progress=lambda done, total:
                            seen.append(dict(service.progress(path) or {})))
            partials = [int(item.get('valid_total') or 0) for item in seen]
            self.assertTrue(partials)
            self.assertGreater(max(partials), 0)
            self.assertEqual(120_000, service.lookup(path).total)

    def test_preload_count_is_rendered_only_in_dashboard_total(self):
        self.assertNotIn('`已解析 ${num(a.total)} 条', web.PAGE)
        self.assertIn("setStat('sTotal', accountParsedTotal)", web.PAGE)
        self.assertIn('Number(a.valid_total ?? a.total)', web.PAGE)
        self.assertIn("$('accInfo').textContent = '';", web.PAGE)
        self.assertNotIn("const label = counts.complete ? '账号总数' : '已解析账号'", web.PAGE)

    def test_ten_thousand_prefetch_has_record_and_byte_budgets(self):
        self.assertEqual(10_000, simple.STREAM_READ_AHEAD_RECORDS)
        self.assertEqual(10_000, simple.STREAM_MAX_QUEUED_RECORDS)
        self.assertEqual(32 * 1024 * 1024, simple.STREAM_MAX_QUEUED_BYTES)
        source = (ROOT / 'simple.py').read_text('utf-8')
        self.assertIn('ready_max=STREAM_READ_AHEAD_RECORDS', source)
        self.assertIn('max_records=STREAM_MAX_QUEUED_RECORDS', source)
        self.assertIn('max_bytes=STREAM_MAX_QUEUED_BYTES', source)


if __name__ == '__main__':
    unittest.main()
