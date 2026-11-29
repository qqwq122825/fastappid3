import io
import os
import tempfile
import unittest
import zipfile
from unittest.mock import patch

import upload_store


class UploadStoreTests(unittest.TestCase):
    def test_stream_text_is_bounded_atomic_and_strips_bom(self):
        class TrackingReader(io.BytesIO):
            def __init__(self, value):
                super().__init__(value)
                self.read_sizes = []

            def read(self, size=-1):
                self.read_sizes.append(size)
                return super().read(size)

        raw = '\ufeffa@example.com----password\n'.encode()
        reader = TrackingReader(raw)
        with tempfile.TemporaryDirectory() as directory, \
             patch.object(upload_store.time, 'time_ns', return_value=123):
            path = upload_store.stream_text(reader, directory, '../batch.txt',
                                            len(raw), chunk_size=5)
            self.assertEqual(os.path.join(directory, '123-batch.txt'), path)
            with open(path, 'rb') as handle:
                self.assertEqual(b'a@example.com----password\n', handle.read())
            self.assertLessEqual(max(reader.read_sizes), 5)
            self.assertEqual([], os.listdir(os.path.join(directory, '.partial')))

    def test_invalid_utf8_never_publishes_partial_file(self):
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaisesRegex(upload_store.UploadError, 'UTF-8'):
                upload_store.stream_text(io.BytesIO(b'\xff'), directory,
                                         'bad.txt', 1, chunk_size=1)
            files = [os.path.join(root, name)
                     for root, _, names in os.walk(directory) for name in names]
            self.assertEqual([], files)

    def test_interrupted_upload_never_publishes_partial_file(self):
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaisesRegex(upload_store.UploadError, '上传中断'):
                upload_store.stream_text(io.BytesIO(b'abc'), directory,
                                         'short.txt', 9, chunk_size=2)
            files = [os.path.join(root, name)
                     for root, _, names in os.walk(directory) for name in names]
            self.assertEqual([], files)

    def test_resumable_txt_session_appends_parts_and_finalizes(self):
        raw = b'a@example.com----password\nsecond@example.com----pw\n'
        with tempfile.TemporaryDirectory() as directory:
            session = upload_store.create_session(directory, 'accounts.txt', len(raw))
            first = raw[:17]
            state = upload_store.append_session(
                io.BytesIO(first), directory, session['id'], 0, len(first), chunk_size=3)
            resumed = upload_store.create_session(
                directory, 'accounts.txt', len(raw), resume_id=session['id'])
            self.assertEqual(len(first), state['received'])
            self.assertEqual(len(first), resumed['received'])
            upload_store.append_session(io.BytesIO(raw[17:]), directory, session['id'],
                                        17, len(raw) - 17, chunk_size=4)
            claimed, _ = upload_store.claim_finalize(directory, session['id'])
            self.assertTrue(claimed)
            path = upload_store.finalize_session(directory, session['id'])
            with open(path, 'rb') as handle:
                self.assertEqual(raw, handle.read())
            self.assertNotIn('final_path', upload_store.session_status(
                directory, session['id']))
            self.assertEqual(path, upload_store.session_record(
                directory, session['id'])['final_path'])
            self.assertFalse(os.path.exists(os.path.join(
                directory, '.upload-sessions', session['id'] + '.upload')))

    def test_zip_session_streams_single_txt_member(self):
        raw = b'zip@example.com----password\n'
        archive_bytes = io.BytesIO()
        with zipfile.ZipFile(archive_bytes, 'w', zipfile.ZIP_DEFLATED) as archive:
            archive.writestr('folder/accounts.txt', raw)
        payload = archive_bytes.getvalue()
        with tempfile.TemporaryDirectory() as directory:
            session = upload_store.create_session(directory, 'accounts.zip', len(payload))
            upload_store.append_session(io.BytesIO(payload), directory, session['id'],
                                        0, len(payload))
            upload_store.claim_finalize(directory, session['id'])
            path = upload_store.finalize_session(directory, session['id'])
            self.assertTrue(path.endswith('-accounts.txt'))
            with open(path, 'rb') as handle:
                self.assertEqual(raw, handle.read())

    def test_zip_rejects_multiple_files(self):
        archive_bytes = io.BytesIO()
        with zipfile.ZipFile(archive_bytes, 'w') as archive:
            archive.writestr('a.txt', 'a----b\n')
            archive.writestr('b.txt', 'c----d\n')
        payload = archive_bytes.getvalue()
        with tempfile.TemporaryDirectory() as directory:
            session = upload_store.create_session(directory, 'accounts.zip', len(payload))
            upload_store.append_session(io.BytesIO(payload), directory, session['id'],
                                        0, len(payload))
            upload_store.claim_finalize(directory, session['id'])
            with self.assertRaisesRegex(upload_store.UploadError, '只能包含一个'):
                upload_store.finalize_session(directory, session['id'])

    def test_zip_rejects_unsafe_path_and_excessive_compression_ratio(self):
        for member, content, expected in (
                ('../accounts.txt', b'a----b\n', '路径不安全'),
                ('accounts.txt', b'x' * 20000, '压缩比')):
            with self.subTest(member=member), tempfile.TemporaryDirectory() as directory:
                archive_bytes = io.BytesIO()
                with zipfile.ZipFile(archive_bytes, 'w', zipfile.ZIP_DEFLATED) as archive:
                    archive.writestr(member, content)
                payload = archive_bytes.getvalue()
                session = upload_store.create_session(
                    directory, 'accounts.zip', len(payload))
                upload_store.append_session(io.BytesIO(payload), directory,
                                            session['id'], 0, len(payload))
                upload_store.claim_finalize(directory, session['id'])
                with self.assertRaisesRegex(upload_store.UploadError, expected):
                    upload_store.finalize_session(directory, session['id'])

    def test_part_offset_must_match_persisted_received_bytes(self):
        with tempfile.TemporaryDirectory() as directory:
            session = upload_store.create_session(directory, 'accounts.txt', 4)
            with self.assertRaisesRegex(upload_store.UploadError, '偏移不匹配'):
                upload_store.append_session(io.BytesIO(b'ab'), directory,
                                            session['id'], 1, 2)

    def test_retried_committed_part_is_idempotent(self):
        with tempfile.TemporaryDirectory() as directory:
            session = upload_store.create_session(directory, 'accounts.txt', 4)
            upload_store.append_session(io.BytesIO(b'ab'), directory,
                                        session['id'], 0, 2)
            state = upload_store.append_session(io.BytesIO(b'ab'), directory,
                                                session['id'], 0, 2)
            self.assertEqual(2, state['received'])
            with open(os.path.join(directory, '.upload-sessions',
                                   session['id'] + '.upload'), 'rb') as handle:
                self.assertEqual(b'ab', handle.read())


if __name__ == '__main__':
    unittest.main()
