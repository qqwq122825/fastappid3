from pathlib import Path
import json, sys
s=Path(sys.argv[1]).read_text(encoding='utf-8')
cases=json.loads(Path(sys.argv[2]).read_text(encoding='utf-8'))
new='localProgress = localDurableBytes / N' in s
fail=0
for case in cases:
    num=sum(b-a for a,b in zip(case['aligned'],case['safe']))
    den=case['size'] if new else sum(b-a for a,b in zip(case['aligned'],case['ends']))
    value=num/den if den else None
    ok=value==1
    print(case['name']+': '+('PASS' if ok else 'FAIL')+' progress='+('DIVISION_BY_ZERO' if value is None else format(value,'.8f')))
    fail+=not ok
checks={
 'R1_two_level_durability':all(x in s for x in ['LocalCommitted','ClusterAccepted','replicatedSafeOffset','ReplicationOutbox']),
 'R2_fencing':all(x in s for x in ['leaseEpoch','attemptId','同一串行化边界','旧 epoch']),
 'R4_service_separation':'GUI 关闭即结束 GUI 进程，不向 Host 发送取消命令' in s,
 'R5_bounded_export':'commitBatchSequence <= capturedUpperBound' in s and '短读事务' in s,
 'R6_range_protocol':all(x in s for x in ['Content-Range','versionId','继续按同一版本追加 Range']),
 'R7_numeric_budget':all(x in s for x in ['Private Bytes 峰值 <= 4 GiB','10 MiB/h','DiskPressure']),
 'supervision_gates':all(x in s for x in ['P1：架构与Google功能验证','P2：业务与完整能力','P1_ACCEPTED','P2_ACCEPTED']),
 'markdown_fences_balanced':sum(line.startswith('```') for line in s.splitlines())%2==0,
 'sections_1_to_15':all(('## '+str(i)+'. ') in s for i in range(1,16)),
}
for name,ok in checks.items():
    print(name+': '+('PASS' if ok else 'FAIL')); fail+=not ok
print('SUMMARY failures='+str(fail))
sys.exit(1 if fail else 0)
