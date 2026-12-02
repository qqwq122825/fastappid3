import io
import json
import os
from pathlib import Path
import re
import tempfile
import unittest
from unittest.mock import patch
import zipfile

import upload_store as u


def expected(raw):
    text=raw.decode('utf-8-sig')
    lines=re.split(r'\r\n|\r|\n',text)
    if not text or text.endswith(('\r','\n')):lines.pop()
    values=dict(physical_lines=len(lines),accounts=0,empty_lines=0,format_errors=0,oversized_lines=0)
    for text in lines:
        value=text.strip();account,sep,password=value.partition('----')
        if len(text.encode('utf-8'))>u.MAX_COUNT_LINE_BYTES:
            values['oversized_lines']+=1;values['format_errors']+=1
        elif not value:values['empty_lines']+=1
        elif sep and account.strip() and password.strip():values['accounts']+=1
        else:values['format_errors']+=1
    return values


class UploadCountTests(unittest.TestCase):
    def count(self,raw,parts):
        c=u.UploadLineCounter()
        start=0
        for stop in parts:
            c.feed(raw[start:stop]);c=u.UploadLineCounter(json.loads(json.dumps(c.snapshot())));start=stop
        c.feed(raw[start:],final=True)
        return c

    def test_every_byte_split_bom_utf8_delimiter_crlf_and_final_line(self):
        raw=('\ufeff user@example.test ---- 密码\r\n\r\ninvalid\r'
             'second@example.test----two\n ----missing\nno-password----\n'
             'last@example.test----三').encode('utf-8')
        for i in range(len(raw)+1):
            with self.subTest(offset=i):
                c=self.count(raw,[i])
                for key,value in expected(raw).items():self.assertEqual(value,c.public()[key],key)
        c=self.count(raw,range(1,len(raw)))
        self.assertTrue(c.public()['complete'])
        self.assertEqual(len(raw),c.public()['bytes_counted'])

    def test_empty_newline_only_and_no_extra_trailing_line(self):
        for raw in [b'',b'\xef\xbb\xbf',b'\n',b'\r\n',b'\r\r\n',b'a----b\n',b'a----b',b'   ']:
            with self.subTest(raw=raw):
                c=self.count(raw,range(1,len(raw)))
                for k,v in expected(raw).items():self.assertEqual(v,c.public()[k])

    def test_large_unterminated_line_has_constant_size_private_state(self):
        c=u.UploadLineCounter()
        block=b'account----'+b'x'*100000
        for _ in range(40):c.feed(block)
        snapshot=json.dumps(c.snapshot())
        self.assertLess(len(snapshot),1024)
        self.assertNotIn('account----',snapshot)
        c.feed(b'\n',final=True)
        self.assertEqual(1,c.public()['oversized_lines'])
        self.assertEqual(1,c.public()['physical_lines'])

    def test_committed_retries_and_resume_do_not_double_count(self):
        raw=b'a----b\r\nc----d\ne----f'
        with tempfile.TemporaryDirectory() as d:
            s=u.create_session(d,'a.txt',len(raw));id=s['id'];cut=7
            first=u.append_session(io.BytesIO(raw[:cut]),d,id,0,cut,chunk_size=1)
            retry=u.append_session(io.BytesIO(raw[:cut]),d,id,0,cut,chunk_size=1)
            self.assertEqual(first['line_counts'],retry['line_counts'])
            resumed=u.create_session(d,'a.txt',len(raw),resume_id=id)
            self.assertEqual(first['line_counts'],resumed['line_counts'])
            last=u.append_session(io.BytesIO(raw[cut:]),d,id,cut,len(raw)-cut,chunk_size=1)
            self.assertEqual(3,last['line_counts']['accounts'])
            self.assertTrue(last['line_counts']['complete'])
            self.assertNotIn('line_counter',last)

    def test_interrupted_part_does_not_commit_partial_counts(self):
        raw=b'a----b\nc----d\n'
        with tempfile.TemporaryDirectory() as d:
            s=u.create_session(d,'a.txt',len(raw))
            with self.assertRaises(u.UploadError):u.append_session(io.BytesIO(raw[:8]),d,s['id'],0,len(raw),chunk_size=2)
            state=u.session_status(d,s['id'])
            self.assertEqual(0,state['received']);self.assertEqual(0,state['line_counts']['accounts'])
            state=u.append_session(io.BytesIO(raw),d,s['id'],0,len(raw),chunk_size=2)
            self.assertEqual(2,state['line_counts']['accounts'])

    def test_invalid_utf8_part_is_rolled_back(self):
        with tempfile.TemporaryDirectory() as d:
            s=u.create_session(d,'a.txt',2)
            with self.assertRaisesRegex(u.UploadError,'UTF-8'):u.append_session(io.BytesIO(b'\xff\n'),d,s['id'],0,2)
            self.assertEqual(0,u.session_status(d,s['id'])['received'])
            self.assertEqual(0,Path(u._payload_path(d,s['id'])).stat().st_size)

    def test_finalize_no_rescan_and_original_bom_bytes_preserved(self):
        raw='\ufeffa@example.test----密\r\nlast----b'.encode('utf-8')
        with tempfile.TemporaryDirectory() as d:
            s=u.create_session(d,'a.txt',len(raw))
            u.append_session(io.BytesIO(raw),d,s['id'],0,len(raw),chunk_size=2)
            u.claim_finalize(d,s['id'])
            with patch.object(u,'_validate_text_file',side_effect=AssertionError('extra scan')),patch.object(u,'stream_text',side_effect=AssertionError('copy')):
                path=u.finalize_session(d,s['id'])
            self.assertEqual(raw,Path(path).read_bytes())
            self.assertEqual(2,u.source_counts(path)['accounts'])
            self.assertEqual(0,u.session_record(d,s['id'])['stage_reads']['verification'])
            self.assertFalse(u.source_counts(path+'.missing'))

    def test_modified_source_invalidates_cached_count(self):
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/'a.txt';path.write_bytes(b'a----b\n')
            c=u.UploadLineCounter();c.feed(path.read_bytes(),final=True);u.store_source_counts(path,c.public())
            self.assertEqual(1,u.source_counts(path)['accounts'])
            path.write_bytes(b'new----text\n')
            self.assertIsNone(u.source_counts(path))

    def test_zip_is_counted_during_extraction_not_as_compressed_lines(self):
        data=io.BytesIO()
        with zipfile.ZipFile(data,'w',zipfile.ZIP_STORED) as z:z.writestr('a.txt',b'a----b\r\nc----d')
        raw=data.getvalue()
        with tempfile.TemporaryDirectory() as d:
            s=u.create_session(d,'a.zip',len(raw));s=u.append_session(io.BytesIO(raw),d,s['id'],0,len(raw))
            self.assertNotIn('line_counts',s)
            u.claim_finalize(d,s['id']);path=u.finalize_session(d,s['id'])
            self.assertEqual(2,u.source_counts(path)['accounts'])
            self.assertTrue(u.session_status(d,s['id'])['line_counts']['complete'])

    def test_old_resumed_sessions_count_during_existing_validation_pass(self):
        raw=b'a----b\nc----d'
        with tempfile.TemporaryDirectory() as d:
            s=u.create_session(d,'a.txt',len(raw))
            u.append_session(io.BytesIO(raw[:7]),d,s['id'],0,7)
            meta=u._read_metadata(d,s['id']);meta.pop('line_counter');meta.pop('line_counts');u._write_metadata(d,meta)
            u.append_session(io.BytesIO(raw[7:]),d,s['id'],7,len(raw)-7)
            u.claim_finalize(d,s['id']);path=u.finalize_session(d,s['id'])
            self.assertEqual(2,u.source_counts(path)['accounts'])

    def test_web_reuses_count_sidecar_without_preparation(self):
        import web
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/'a.txt';path.write_bytes(b'a----b\n')
            c=u.UploadLineCounter();c.feed(path.read_bytes(),final=True);u.store_source_counts(path,c.public())
            with patch.object(web,'analyse_accounts',side_effect=AssertionError('rescan')):
                info=web._byte_stream_info(str(path))
            self.assertEqual(1,info['upload_counts']['accounts'])
            self.assertIn('id="uploadCounts"',web.PAGE)
            self.assertIn('white-space:pre-line',web.PAGE)
            self.assertIn('renderUploadCounts(sent.line_counts',web.PAGE)


if __name__=='__main__':unittest.main()
