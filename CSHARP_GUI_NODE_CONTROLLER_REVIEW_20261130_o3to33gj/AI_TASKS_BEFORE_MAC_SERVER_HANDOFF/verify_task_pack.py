from pathlib import Path
import json,sys,zipfile
p=Path(__file__).resolve().parent;m=json.loads((p/'tasks.json').read_text());t=m['tasks']
assert len(t)==2 and [x['id'] for x in t]==['P1','P2']
assert t[0]['depends_on']==[] and t[1]['depends_on']==['P1']
assert all(x['status']=='NOT_STARTED' for x in t)
assert t[0]['acceptance_concurrency']==[1,10,20]
assert t[0]['requests_per_batch']==[1,10,20] and t[0]['google_requests_per_standard_session']==31
assert t[0]['worker_processes']==1 and t[0]['automatic_retries']==0 and not t[0]['apple_requests_in_scope']
assert t[0]['observed_peak_required']==[10,20]
for x in t:
 s=(p/x['file']).read_text();assert '必选验收' in s or '必选验收矩阵' in s
 assert '交付' in s and 'NOT_STARTED' in s
 assert sum(l.startswith('```') for l in s.splitlines())%2==0
assert not list(p.glob('T[0-9][0-9]_*.md'))
json.loads((p/'EVIDENCE_TEMPLATE.json').read_text())
s=Path(m['design_path']).read_text()
assert 'P1：架构与Google功能验证' in s and 'P2：业务与完整能力' in s
assert '不再单独派发16个任务' in s
assert Path(m['archived_tasks_path']).is_dir()
print('PASS active_phases=2; dependencies=P1->P2; all_states=NOT_STARTED')
print('PASS single_host=1; Google_concurrency=1,10,20; requests=31; automatic_retries=0; Apple_in_P1=false')
print('PASS old_16_task_version=archived; active_T00_T15_files=0; JSON=parseable')
if len(sys.argv)>1:
 with zipfile.ZipFile(sys.argv[1]) as z:
  assert z.testzip() is None
  expected={str(f.relative_to(p.parent)) for f in p.rglob('*') if f.is_file()}
  assert set(z.namelist())==expected
  for n in expected:assert z.read(n)==(p.parent/n).read_bytes()
  print('PASS ZIP CRC/content/file_set; files='+str(len(expected)))
print('SCOPE document/pack verification only; Google/.NET/Windows NOT_RUN')
