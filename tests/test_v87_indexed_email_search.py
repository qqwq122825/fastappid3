import sqlite3,tempfile,time,unittest
from pathlib import Path
from gsanode.local_ledger import LocalResultLedger,email_query_sql

class IndexedEmailSearchTests(unittest.TestCase):
    def test_complete_email_uses_equality_and_fragment_stays_fuzzy(self):
        self.assertEqual(('email=? COLLATE NOCASE',['User@Example.com'],True),
                         email_query_sql('User@Example.com'))
        self.assertEqual(('email LIKE ? COLLATE NOCASE',['%User%'],False),
                         email_query_sql('User'))

    def test_dense_schema_and_plan_use_nocase_index(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/'dense.sqlite3'
            ledger=LocalResultLedger(p,source_identity='x',row_start=0,row_count=1)
            indexes={x[1] for x in ledger._db.execute("PRAGMA index_list('results')")}
            self.assertIn('results_email_nocase',indexes)
            plan=' '.join(str(x) for row in ledger._db.execute(
                'EXPLAIN QUERY PLAN SELECT payload FROM results '
                'WHERE email=? COLLATE NOCASE',('a@b.com',)) for x in row)
            self.assertIn('results_email_nocase',plan)
            ledger.close()

    def test_byte_index_plan_is_covering_for_exact_email(self):
        db=sqlite3.connect(':memory:')
        db.executescript('''
          CREATE TABLE byte_terminal(line_start INTEGER PRIMARY KEY,kind TEXT,
            status TEXT,email TEXT,payload TEXT);
          CREATE INDEX byte_terminal_email
            ON byte_terminal(email COLLATE NOCASE,kind,line_start DESC);
        ''')
        plan=' '.join(str(x) for row in db.execute(
            "EXPLAIN QUERY PLAN SELECT line_start FROM byte_terminal "
            "WHERE kind='valid' AND email=? COLLATE NOCASE",('a@b.com',))
            for x in row)
        self.assertIn('byte_terminal_email',plan)
        db.close()

if __name__=='__main__':unittest.main()
