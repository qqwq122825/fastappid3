import json
import unittest
import simple

class MinimalPayloadTests(unittest.TestCase):
    @staticmethod
    def full_row():
        return {
          'source_row_id':17,'email':'alice@example.com','password':'secret',
          'status':'valid','raw_status':'need_2fa','final':'valid','ec':-20101,
          'http':200,'ms':842,'device_id':'abc','apple_message':'full Apple',
          'proxy_entries':['private proxy'],'attempt_ms':[100,742],
          'detail':'au=secondaryAuth full Apple response'}

    def test_normal_durable_shape_is_exactly_core_fields(self):
        row=simple.compact_result_payload(self.full_row(),False)
        self.assertEqual(set(row),{'source_row_id','email','password','status','detail'})
        self.assertEqual(row['detail'],'apple_ec=-20101')
        self.assertEqual(row['email']+'----'+row['password'],
                         'alice@example.com----secret')

    def test_short_secondary_auth_reason_without_ec(self):
        full=self.full_row(); full.pop('ec')
        row=simple.compact_result_payload(full,False)
        self.assertEqual(row['detail'],'au=secondaryAuth')

    def test_live_row_stays_rich_but_database_and_jsonl_are_minimal(self):
        full=self.full_row()
        event=simple.compact_result_event(
          {'row':full,'ledger_row':dict(full)},debug=False)
        self.assertIn('apple_message',event['row'])
        self.assertNotIn('apple_message',event['ledger_row'])
        self.assertEqual(set(event['ledger_row']),
          {'source_row_id','email','password','status','detail'})
        self.assertEqual(set(json.loads(event['line'])),
          {'source_row_id','email','password','status','detail'})

    def test_debug_persists_full_payload(self):
        full=self.full_row()
        event=simple.compact_result_event(
          {'row':full,'ledger_row':dict(full)},debug=True)
        self.assertEqual(event['ledger_row'],full)
        self.assertIn('proxy_entries',json.loads(event['line']))

if __name__=='__main__':
    unittest.main()
