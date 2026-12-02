import unittest
from fastcheck.status import result_bucket
from simple import compact_result_payload,result_stage,finalize_retry_exhausted
class StageSPDPriority(unittest.TestCase):
 def test_full_stage_and_retry_counts(self):
  self.assertEqual('complete',result_stage({'stage':'complete'}))
  self.assertEqual('complete',result_stage({'stage':'comp'}))
  row=compact_result_payload({'status':'valid','stage':'complete','attempts':3,'web_attempts':2},False)
  self.assertEqual(('complete',3,2),(row['stage'],row['attempts'],row['web_attempts']))
 def test_spd_overrides_reason(self):
  r={'status':'valid','password_verified':True,'gsa_spd_decided':True,'spd_facts':{'status':'ok'},'spd_rule':{'resolved':True,'override_status':'valid'},'apple_message':'Your account information was entered incorrectly'}
  self.assertEqual('valid',result_bucket(r));finalize_retry_exhausted(r);self.assertEqual('valid',r['status'])
 def test_empty_spd_uses_reason(self):
  self.assertEqual('locked',result_bucket({'status':'error','apple_message':'This Apple Account has been locked for security reasons','spd_bytes':0}))
 def test_unverified_and_legacy_unknown(self):
  self.assertEqual('',result_stage({'stage':'local'}))
  self.assertNotIn('stage',compact_result_payload({'status':'valid'},False))
  r={'status':'error','password_verified':False,'gsa_spd_decided':True,'spd_facts':{'status':'ok'},'spd_rule':{'resolved':True,'override_status':'valid'},'apple_message':'The account does not exist'}
  self.assertEqual('not_found',result_bucket(r))
