from pathlib import Path
import random, tempfile, sys
sys.path.insert(0, '/Users/xxx/Documents/并发3')
from gsanode.byte_range_source import ByteRangeAccountSource
plan=Path(sys.argv[1]).read_text(encoding='utf-8')
assert 'localProgress = localDurableBytes / N' in plan
assert 'N == 0' in plan
rng=random.Random(20261130)
cases=[b'', b'\xef\xbb\xbf', b'A----1\nB----2\n', b'x'*29+b'\n', b'\r\n\r\n', b'bad\xff----p\n']
for i in range(300):
    raw=b'\xef\xbb\xbf' if i%3==0 else b''
    for j in range(rng.randrange(1,40)):
        raw+=(b'x'*rng.randrange(0,150) if j%4==0 else b'a----p')+rng.choice([b'\n',b'\r',b'\r\n'])
    if i%2: raw=raw.rstrip(b'\r\n')
    cases.append(raw)
with tempfile.TemporaryDirectory() as td:
    file=Path(td)/'fixture.txt'
    for raw in cases:
        file.write_bytes(raw)
        starts=sorted({0,len(raw),*(rng.randrange(len(raw)+1) for _ in range(15))})
        rows_all=[]; contributions=[]
        for start,end in zip(starts,starts[1:]):
            source=ByteRangeAccountSource(file,start,end,max_line_bytes=64,scan_buffer_bytes=1024)
            rows=list(source.iter_lines()); rows_all.extend(rows)
            aligned=source.aligned_start
            safe=rows[-1].next_line_start if rows else aligned
            contributions.append(safe-aligned)
        assert len({r.line_start_offset for r in rows_all})==len(rows_all)
        assert sum(contributions)==len(raw), (len(raw),starts,contributions)
        assert all(n>=0 for n in contributions)
        if raw: assert sum(contributions)/len(raw)==1
print('PASS cases='+str(len(cases))+' seed=20261130')
print('PASS completed physical-byte coverage equals source size; no negative shard contributions or duplicate line starts')
print('PASS empty source uses explicit N == 0 branch in revised document')
print('SCOPE: Python reader/property fixtures and documented formula only; not C# runtime certification')
