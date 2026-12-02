#!/usr/bin/env python3
"""One-time email-index builder for finished legacy ledgers. Stop tasks first."""
import argparse,sqlite3
from pathlib import Path
def main():
 ap=argparse.ArgumentParser();ap.add_argument('--data-dir',default='data');ap.add_argument('--confirm',action='store_true');a=ap.parse_args()
 if not a.confirm:raise SystemExit('先停止验证任务，再加 --confirm 执行')
 files=sorted(Path(a.data_dir).resolve().glob('*.sqlite3'))
 done=0
 for n,p in enumerate(files,1):
  db=sqlite3.connect(p,timeout=60)
  try:
   tables={x[0] for x in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
   if 'byte_terminal' in tables:
    print(f'[{n}/{len(files)}] 建字节账本邮箱索引 {p.name}',flush=True)
    db.execute('CREATE INDEX IF NOT EXISTS byte_terminal_email ON byte_terminal(email COLLATE NOCASE,kind,line_start DESC)')
   elif 'results' in tables:
    print(f'[{n}/{len(files)}] 建普通账本邮箱索引 {p.name}',flush=True)
    db.execute('CREATE INDEX IF NOT EXISTS results_email_nocase ON results(email COLLATE NOCASE)')
   else:continue
   db.commit();done+=1
  finally:db.close()
 print(f'完成：{done} 个数据库。之后完整邮箱查询走索引。')
if __name__=='__main__':main()
