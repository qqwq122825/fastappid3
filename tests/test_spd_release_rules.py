import unittest
from fastcheck.protocols.spd_rules import resolve_spd_rule
from simple import needs_secondary_web_verification,refine_repair_web_status
class SPDReleaseRules(unittest.TestCase):
 def test_ut1_ut2(self):
  for ut in (1,2):
   for au in ('repair','secondaryAuth','trustedDeviceSecondaryAuth',''):
    r=resolve_spd_rule(au,{'status':'ok','ut':ut,'authmode':1})
    self.assertEqual('valid',r['override_status'])
 def test_unverified_or_wrong_mode(self):
  for facts in ({'status':'decrypt_failed','ut':1,'authmode':1},{'status':'ok','ut':2,'authmode':2},{'status':'ok','ut':True,'authmode':1}):self.assertFalse(resolve_spd_rule('repair',facts)['resolved'])
 def test_checkbox_and_web_final(self):
  for au in ('secondaryAuth','repair'):
   self.assertFalse(needs_secondary_web_verification('valid',au,False,False,spd_decided=True))
   self.assertTrue(needs_secondary_web_verification('valid',au,True,False,spd_decided=True))
  self.assertEqual('need_2fa',refine_repair_web_status('valid',{'status':'need_2fa'},required=True,web_status='need_2fa'))
