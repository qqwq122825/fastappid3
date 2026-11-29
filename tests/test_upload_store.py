import io
import os
import tempfile
import unittest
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


if __name__ == '__main__':
    unittest.main()
