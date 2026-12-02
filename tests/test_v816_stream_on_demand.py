import io
import tempfile
import unittest
from pathlib import Path

import simple
import upload_store
import web

ROOT = Path(__file__).resolve().parents[1]

class StreamOnDemandTests(unittest.TestCase):
    def test_server_selected_file_has_no_startup_precount(self):
        text=(ROOT/'start-windows-server.bat').read_text('utf-8')
        self.assertNotIn('count_text_source', text)
        self.assertIn('no startup pre-count', text)

    def test_upload_writes_first_and_rejects_bad_utf8_after_upload(self):
        with tempfile.TemporaryDirectory() as td:
            session=upload_store.create_session(td,'bad.txt',1)
            state=upload_store.append_session(io.BytesIO(b'\xff'),td,session['id'],0,1,chunk_size=1)
            self.assertEqual(1,state['received'])
            self.assertNotIn('line_counts',state)
            upload_store.claim_finalize(td,session['id'])
            with self.assertRaises(upload_store.UploadError):
                upload_store.finalize_session(td,session['id'])

    def test_valid_upload_publishes_without_count_sidecar(self):
        raw=b'a@example.com----one\nb@example.com----two\n'
        with tempfile.TemporaryDirectory() as td:
            session=upload_store.create_session(td,'ok.txt',len(raw))
            upload_store.append_session(io.BytesIO(raw),td,session['id'],0,len(raw),chunk_size=3)
            upload_store.claim_finalize(td,session['id'])
            path=upload_store.finalize_session(td,session['id'])
            self.assertIsNone(upload_store.source_counts(path))
            info=web._byte_stream_info(path)
            self.assertEqual(0,info['total'])
            self.assertEqual(0,info['valid_total'])

    def test_old_sidecar_is_ignored_by_byte_stream_ui_and_controller(self):
        with tempfile.TemporaryDirectory() as td:
            path=Path(td)/'old.txt'; path.write_text('a----p\n','utf-8')
            counter=upload_store.UploadLineCounter(); counter.feed(path.read_bytes(),final=True)
            upload_store.store_source_counts(path,counter.public())
            info=web._byte_stream_info(path)
            self.assertEqual(0,info['total'])
            self.assertNotIn('upload_counts',info)
        run=(ROOT/'run_mp.py').read_text('utf-8')
        self.assertNotIn('known_stream_total(args.accounts)',run)
        self.assertIn('total = int(args.limit or 0)',run)

    def test_ready_window_is_about_ten_thousand(self):
        self.assertEqual(10_000,simple.STREAM_READ_AHEAD_RECORDS)
        source=(ROOT/'simple.py').read_text('utf-8')
        self.assertIn('ready_max=STREAM_READ_AHEAD_RECORDS',source)
        self.assertIn('max_records=16384',source)

if __name__=='__main__': unittest.main()
