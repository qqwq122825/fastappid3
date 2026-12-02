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

    def test_committed_retries_and_resume_track_bytes_without_counting(self):
        raw=b'a----b\r\nc----d\ne----f'
        with tempfile.TemporaryDirectory() as d:
            s=u.create_session(d,'a.txt',len(raw));id=s['id'];cut=7
            first=u.append_session(io.BytesIO(raw[:cut]),d,id,0,cut,chunk_size=1)
            retry=u.append_session(io.BytesIO(raw[:cut]),d,id,0,cut,chunk_size=1)
            self.assertEqual(first['received'],retry['received'])
            self.assertNotIn('line_counts',first)
            self.assertNotIn('line_counts',retry)
            resumed=u.create_session(d,'a.txt',len(raw),resume_id=id)
            self.assertEqual(first['received'],resumed['received'])
            self.assertNotIn('line_counts',resumed)
            last=u.append_session(io.BytesIO(raw[cut:]),d,id,cut,len(raw)-cut,chunk_size=1)
            self.assertEqual(len(raw),last['received'])
            self.assertNotIn('line_counts',last)
            self.assertNotIn('line_counter',last)

    def test_interrupted_part_does_not_commit_partial_bytes(self):
        raw=b'a----b\nc----d\n'
        with tempfile.TemporaryDirectory() as d:
            s=u.create_session(d,'a.txt',len(raw))
            with self.assertRaises(u.UploadError):u.append_session(io.BytesIO(raw[:8]),d,s['id'],0,len(raw),chunk_size=2)
            state=u.session_status(d,s['id'])
            self.assertEqual(0,state['received']);self.assertNotIn('line_counts',state)
            state=u.append_session(io.BytesIO(raw),d,s['id'],0,len(raw),chunk_size=2)
            self.assertEqual(len(raw),state['received']);self.assertNotIn('line_counts',state)

    def test_invalid_utf8_is_rejected_by_basic_finalize_validation(self):
        with tempfile.TemporaryDirectory() as d:
            s=u.create_session(d,'a.txt',2)
            state=u.append_session(io.BytesIO(b'\xff\n'),d,s['id'],0,2)
            self.assertEqual(2,state['received'])
            self.assertNotIn('line_counts',state)
            u.claim_finalize(d,s['id'])
            with self.assertRaisesRegex(u.UploadError,'UTF-8'):u.finalize_session(d,s['id'])

    def test_finalize_performs_only_validation_and_publishes_no_count_sidecar(self):
        raw='\ufeffa@example.test----密\r\nlast----b'.encode('utf-8')
        with tempfile.TemporaryDirectory() as d:
            s=u.create_session(d,'a.txt',len(raw))
            u.append_session(io.BytesIO(raw),d,s['id'],0,len(raw),chunk_size=2)
            u.claim_finalize(d,s['id'])
            path=u.finalize_session(d,s['id'])
            self.assertEqual('a@example.test----密\nlast----b',Path(path).read_text('utf-8'))
            self.assertIsNone(u.source_counts(path))
            self.assertEqual(len(raw),u.session_record(d,s['id'])['stage_reads']['verification'])
            self.assertFalse(u.source_counts(path+'.missing'))

    def test_modified_source_invalidates_cached_count(self):
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/'a.txt';path.write_bytes(b'a----b\n')
            c=u.UploadLineCounter();c.feed(path.read_bytes(),final=True);u.store_source_counts(path,c.public())
            self.assertEqual(1,u.source_counts(path)['accounts'])
            path.write_bytes(b'new----text\n')
            self.assertIsNone(u.source_counts(path))

    def test_zip_is_validated_during_extraction_without_counting(self):
        data=io.BytesIO()
        with zipfile.ZipFile(data,'w',zipfile.ZIP_STORED) as z:z.writestr('a.txt',b'a----b\r\nc----d')
        raw=data.getvalue()
        with tempfile.TemporaryDirectory() as d:
            s=u.create_session(d,'a.zip',len(raw));s=u.append_session(io.BytesIO(raw),d,s['id'],0,len(raw))
            self.assertNotIn('line_counts',s)
            u.claim_finalize(d,s['id']);path=u.finalize_session(d,s['id'])
            self.assertIsNone(u.source_counts(path))
            self.assertNotIn('line_counts',u.session_status(d,s['id']))

    def test_old_resumed_sessions_drop_obsolete_upload_count_state(self):
        raw=b'a----b\nc----d'
        with tempfile.TemporaryDirectory() as d:
            s=u.create_session(d,'a.txt',len(raw))
            u.append_session(io.BytesIO(raw[:7]),d,s['id'],0,7)
            meta=u._read_metadata(d,s['id']);meta.pop('line_counter',None);meta.pop('line_counts',None);u._write_metadata(d,meta)
            u.append_session(io.BytesIO(raw[7:]),d,s['id'],7,len(raw)-7)
            u.claim_finalize(d,s['id']);path=u.finalize_session(d,s['id'])
            self.assertIsNone(u.source_counts(path))
            self.assertNotIn('line_counts',u.session_status(d,s['id']))

    def test_web_ignores_old_count_sidecar_for_streaming(self):
        import web
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/'a.txt';path.write_bytes(b'a----b\n')
            c=u.UploadLineCounter();c.feed(path.read_bytes(),final=True);u.store_source_counts(path,c.public())
            with patch.object(web,'analyse_accounts',side_effect=AssertionError('rescan')):
                info=web._byte_stream_info(str(path))
            self.assertEqual(0,info['total'])
            self.assertEqual(0,info['valid_total'])
            self.assertNotIn('upload_counts',info)
            self.assertIn('id="uploadCounts"',web.PAGE)
            self.assertIn('white-space:pre-line',web.PAGE)


if __name__=='__main__':unittest.main()
