import unittest
from fastcheck.protocols.gsa_status import classify_gsa_status
from fastcheck.status import result_bucket
from simple import refine_status,finalize_retry_exhausted,retry_kind
class AULockFieldRule(unittest.TestCase):
 def test_exact_au_without_english_reason(self):
  for ec in (-20209,-22025,0,None):
   self.assertEqual('locked',classify_gsa_status({'au':'iForgotAppleIdLocked','ec':ec,'em':''})[0])
 def test_ec_and_unknown_au_not_guessed(self):
  for status in ({'ec':-20209,'em':''},{'ec':-20209,'hsc':409,'au':'unknownFlow','em':''}):
   self.assertEqual('error',classify_gsa_status(status)[0])
 def test_spd_precedes_au(self):
  r={'status':'locked','gsa_au':'iForgotAppleIdLocked','gsa_au_state':'present','password_verified':True,'gsa_spd_decided':True,'spd_facts':{'status':'ok'},'spd_rule':{'resolved':True,'override_status':'valid'}}
  self.assertEqual('valid',result_bucket(r))
 def test_au_precedes_reason_ec_and_retry_exhaustion(self):
  r={'status':'locked','gsa_au':'iForgotAppleIdLocked','gsa_au_state':'present','apple_ec':-23782,'apple_message':'Your account information was entered incorrectly'}
  self.assertEqual('locked',refine_status(r,result_bucket(r)));finalize_retry_exhausted(r);self.assertEqual('locked',r['status']);self.assertIsNone(retry_kind(r,'locked')[0])
