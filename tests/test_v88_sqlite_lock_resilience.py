import sqlite3,tempfile,threading,time,unittest
from pathlib import Path
from successful_accounts import SuccessfulAccountRegistry

class SqliteLockResilienceTests(unittest.TestCase):
    def test_twelve_process_style_initializers_share_one_registry(self):
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/'success.sqlite3';barrier=threading.Barrier(12)
            errors=[];registries=[]
            def worker(i):
                try:
                    barrier.wait()
                    r=SuccessfulAccountRegistry(path)
                    r.mark_success(f'u{i}@example.com',i,'pw')
                    registries.append(r)
                except BaseException as exc:errors.append(exc)
            threads=[threading.Thread(target=worker,args=(i,)) for i in range(12)]
            for t in threads:t.start()
            for t in threads:t.join(10)
            self.assertFalse(errors)
            check=SuccessfulAccountRegistry(path)
            self.assertEqual(12,len(check.winners()))
            check._connection.close()
            for r in registries:r._connection.close()

    def test_mark_success_waits_for_short_external_writer(self):
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/'success.sqlite3';r=SuccessfulAccountRegistry(path)
            blocker=sqlite3.connect(path,timeout=1)
            blocker.execute('BEGIN IMMEDIATE')
            result=[];errors=[]
            t=threading.Thread(target=lambda: (
                result.append(r.mark_success('a@b.com',1,'pw'))))
            t.start();time.sleep(.15);blocker.rollback();blocker.close();t.join(5)
            self.assertEqual([True],result);self.assertFalse(errors)
            r._connection.close()

    def test_byte_ledger_source_uses_sixty_second_busy_timeout(self):
        source=(Path(__file__).parents[1]/'gsanode'/'local_ledger.py').read_text('utf-8')
        self.assertIn("sqlite3.connect(self.path, timeout=60",source)
        self.assertIn("PRAGMA busy_timeout=60000",source)

if __name__=='__main__':unittest.main()
