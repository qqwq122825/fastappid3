from pathlib import Path
import json,sys,zipfile
root=Path(__file__).resolve().parent
m=json.loads((root/'tasks.json').read_text())
ids=[t['id'] for t in m['tasks']]
assert ids==['T%02d'%i for i in range(16)]
seen=set()
for t in m['tasks']:
    assert t['status']=='NOT_STARTED'
    assert all(d in seen for d in t['depends_on'])
    s=(root/t['file']).read_text()
    assert all(x in s for x in ['目标与实施步骤','必须交付','必选验收','明确禁止','给执行 AI','独立验收'])
    assert t['id'] in s and 'BLOCKED_ENV' in s
    assert sum(x.startswith('```') for x in s.splitlines())%2==0
    seen.add(t['id'])
for n in ['README.md','PROBE_CONTRACT.md','REVIEWER_PROMPT.md','EVIDENCE_TEMPLATE.json']:
    assert (root/n).is_file()
json.loads((root/'EVIDENCE_TEMPLATE.json').read_text())
s=(root/'PROBE_CONTRACT.md').read_text()
for i in range(1,15): assert 'N%02d'%i in s
for i in range(1,4): assert 'L%02d'%i in s
assert '不得对 Google 做 2000 并发压测' in Path(m['design_path']).read_text()
print('PASS tasks=16; dependency_graph=acyclic; task_states=NOT_STARTED')
print('PASS required_sections=complete; offline_cases=14; live_cases=3; json=parseable')
if len(sys.argv)>1:
    with zipfile.ZipFile(sys.argv[1]) as z:
        assert z.testzip() is None
        expected={str(p.relative_to(root.parent)) for p in root.rglob('*') if p.is_file()}
        assert set(z.namelist())==expected
        for n in z.namelist(): assert z.read(n)==(root.parent/n).read_bytes()
        print('PASS archive_crc=valid; archived_files='+str(len(expected))+'; contents_match=true')
print('SCOPE task specifications only; Windows/.NET/SOCKS/Google implementation NOT_RUN')
