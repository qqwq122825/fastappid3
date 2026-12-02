import builtins
import csv
import hashlib
import io
import json
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

import web
from gsanode import ByteResultLedger, LocalResultLedger
from gsanode.local_ledger import OTHER_RESULT_STATUSES


class OtherResultsTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(prefix='other-results-fixtures-')
        self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name);(self.root/'data').mkdir()
        self.rows=[dict(source_row_id=i,email=f'skip{i:03}@example.test',password='',
                        status='duplicate_skipped',detail='同邮箱已有成功标记，已跳过') for i in range(455)]
        self.rows += [dict(source_row_id=455+i,email=f'{status}@example.test',password='synthetic',status=status)
                      for i,status in enumerate(('undetermined','error','need_mac','valid','locked'))]
        self.expected=3
        self.dense_result=self.root/'run-455.jsonl';self.dense_result.touch()
        self.dense_path=Path(str(self.dense_result)+'.ledger.sqlite3')
        self.dense=LocalResultLedger(self.dense_path,source_identity='fixture',row_start=0,row_count=len(self.rows))
        self.dense.commit_batch(self.rows);self.addCleanup(self.dense.close)
        self.byte_result=self.root/'run-456-p0.jsonl'
        self.byte_path=Path(str(self.byte_result)+'.byte-ledger.sqlite3')
        manifest=dict(task_id='run-456',source_generation_id='fixture',fixed_plan_id='fixture',logical_shard_id=0,range_start=0,range_end=len(self.rows)*10,aligned_start=0,route='full',limit=0,durability='process',parser_version=1,max_line_bytes=65536)
        self.byte=ByteResultLedger(self.byte_path,jsonl_path=self.byte_result,manifest=manifest)
        self.byte.commit_batch([dict(line_start_offset=i*10,next_line_start=(i+1)*10,kind='valid',result=row) for i,row in enumerate(self.rows)])
        self.addCleanup(self.byte.close)

    def handler(self):
        h=object.__new__(web.Handler);h.wfile=io.BytesIO();h.send_response=Mock();h.send_header=Mock();h.end_headers=Mock()
        h._json=Mock(side_effect=lambda value:value);return h

    def test_shared_group_matches_frontend_counter_and_filter_option(self):
        self.assertEqual(('undetermined','error','need_mac'),OTHER_RESULT_STATUSES)
        self.assertEqual(set(OTHER_RESULT_STATUSES),web._OTHER_RESULT_STATUSES)
        values=json.loads(re.search(r'const OTHER_RESULT_STATUSES = (\[.*?\]);',web.PAGE).group(1))
        self.assertEqual(list(OTHER_RESULT_STATUSES),values)
        self.assertIn('<option value="duplicate_skipped">',web.PAGE)

    def test_dense_owned_page_and_iterator(self):
        self.assertEqual(self.expected,self.dense.page('other',limit=100)['total'])
        self.assertEqual(self.expected,len(list(self.dense.iter_rows('other'))))
        page=self.dense.page('other',query='skip',limit=100,skip=400)
        self.assertEqual(0,page['total']);self.assertEqual(0,len(page['rows']))

    def test_byte_owned_page_and_public_iterator(self):
        self.assertEqual(self.expected,self.byte.page('other',limit=100)['total'])
        rows=list(self.byte.iter_results('other'))
        self.assertEqual(self.expected,len(rows));self.assertTrue(all('password' not in r for r in rows))

    def test_byte_readonly_page_and_iterator_while_writer_active(self):
        page=ByteResultLedger.page_existing(self.byte_path,status='other',query='skip',limit=100,skip=400)
        self.assertEqual(0,page['total']);self.assertEqual(0,len(page['rows']))
        self.assertEqual(self.expected,len(list(ByteResultLedger.iter_results_existing(self.byte_path,'other'))))

    def test_dense_web_readonly_query(self):
        page=web._dense_result_page_existing(self.dense_path,'other','skip',100,400)
        self.assertEqual(0,page['total']);self.assertEqual(0,len(page['rows']))
        page=web._dense_result_page_existing(self.dense_path,'duplicate_skipped','skip',100,400)
        self.assertEqual(455,page['total']);self.assertEqual(55,len(page['rows']))
        self.assertEqual('duplicate_skipped',page['rows'][0]['status'])

    def test_web_combines_dense_and_byte_and_bounds_pages(self):
        page=web._ledger_result_page([str(self.dense_result),str(self.byte_result)],'other','',100,10)
        self.assertEqual(6,page['total']);self.assertEqual(1,page['pages']);self.assertEqual(6,len(page['rows']))
        self.assertFalse(page['has_next'])

    def test_explicit_skipped_status_still_filters_correctly(self):
        page=web._ledger_result_page([str(self.byte_result)],'duplicate_skipped','',100,5)
        self.assertEqual(455,page['total']);self.assertEqual(55,len(page['rows']))

    def test_current_and_history_api_keep_other_rows(self):
        for task in ('','run-455'):
            with self.subTest(task=task),patch.dict(web.STATE,run_out=str(self.dense_result),started_at=1),patch.object(web,'_active_task_record',return_value=None),patch.object(web,'_result_sources',return_value=[str(self.dense_result)]),patch.object(web,'_task_result_sources',return_value=[str(self.dense_result)]):
                page=self.handler()._results('other',limit=100,query='skip',page=5,task_id=task)
                self.assertEqual(0,page['total']);self.assertEqual(0,len(page['rows']))
                self.assertEqual(task,page['task_id'])

    def test_jsonl_incremental_and_search_fallback_include_skips(self):
        path=self.root/'legacy.jsonl';path.write_text(''.join(json.dumps(r)+'\n' for r in self.rows))
        page=web._indexed_result_snapshot(str(path),'other',100,skip=400)
        self.assertEqual(self.expected,page['total'])
        page=web._query_result_snapshot(str(path),'other','skip',100,skip=400)
        self.assertEqual(0,page['total']);self.assertEqual(0,len(page['rows']))
        page=web._query_result_snapshot(str(path),'duplicate_skipped','skip',100,skip=400)
        self.assertEqual(455,page['total']);self.assertEqual(55,len(page['rows']))

    def test_ledger_exports_include_other_group_without_fabricating_passwords(self):
        for kind,path in [('dense',self.dense_path),('byte',self.byte_path)]:
            with self.subTest(kind=kind):
                rows=list(web._iter_ledger_export_rows((kind,str(path)),'other'))
                self.assertEqual(self.expected,len(rows))
                skipped=[r for r in rows if r['status']=='duplicate_skipped']
                self.assertEqual(0,len(skipped));self.assertTrue(all(r.get('password')=='' for r in skipped))

    def test_csv_contains_skipped_detail_and_txt_does_not_read_source(self):
        source=self.root/'source.txt';original=b'fixture@example.test----do-not-read\n';source.write_bytes(original)
        real_open=builtins.open
        def guard(path,*args,**kwargs):
            if str(path)==str(source):raise AssertionError('account source opened')
            return real_open(path,*args,**kwargs)
        descriptor=('byte',str(self.byte_path))
        with patch.object(web,'HERE',str(self.root)),patch('builtins.open',side_effect=guard):
            h=self.handler();h._export_ledgers([],'other','csv',[descriptor])
            values=list(csv.reader(io.StringIO(h.wfile.getvalue().decode())))
            self.assertEqual(self.expected+1,len(values))
            h=self.handler();h._export_ledgers([],'duplicate_skipped','csv',[descriptor])
            values=list(csv.reader(io.StringIO(h.wfile.getvalue().decode())))
            self.assertEqual(456,len(values))
            h=self.handler();h._export_ledgers([],'duplicate_skipped','txt',[descriptor])
            self.assertEqual(b'',h.wfile.getvalue())
            headers=dict(call.args for call in h.send_header.call_args_list)
            self.assertEqual('455',headers['X-Export-Skipped'])
            self.assertEqual('0',headers['X-Export-Count'])
        self.assertEqual(original,source.read_bytes())

    def test_queries_do_not_change_ledger_connection_total_changes(self):
        dense_changes=self.dense._db.total_changes;byte_changes=self.byte._db.total_changes
        for kind,path in [('dense',self.dense_path),('byte',self.byte_path)]:
            web._result_ledger_page((kind,str(path)),'other','',100,0)
            list(web._iter_ledger_export_rows((kind,str(path)),'other'))
        self.assertEqual(dense_changes,self.dense._db.total_changes)
        self.assertEqual(byte_changes,self.byte._db.total_changes)

    @unittest.skipUnless(shutil.which('node'),'Node is optional for developer UI tests')
    def test_actual_card_reducer_uses_same_group_and_numeric_counts(self):
        definition=re.search(r'const OTHER_RESULT_STATUSES = \[.*?\];',web.PAGE).group()
        call=re.search(r"setStat\('sOther',([\s\S]*?)\);",web.PAGE).group()
        js=definition+"\nconst by={duplicate_skipped:455,error:'2',valid:999};let value;const setStat=(id,n)=>value=n;\n"+call+"\nif(value!==2)throw Error('group mismatch:'+value);console.log(value);"
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/'check.js';p.write_text(js)
            r=subprocess.run([shutil.which('node'),str(p)],capture_output=True,text=True)
        self.assertEqual(0,r.returncode,r.stderr)


if __name__=='__main__':unittest.main()
