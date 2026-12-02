import unittest
from fastcheck.status import result_bucket
from simple import (needs_secondary_web_verification,
                    refine_repair_web_status)

class SecondaryAuthWebTests(unittest.TestCase):
    def test_secondaryauth_is_not_directly_valid(self):
        self.assertEqual('need_2fa', result_bucket({
            'status':'need_2fa','auth_type':'secondaryAuth',
            'detail':'au=secondaryAuth'}))

    def test_secondaryauth_web_requires_checkbox(self):
        self.assertFalse(needs_secondary_web_verification(
            'need_2fa','secondaryAuth',False,False))
        self.assertTrue(needs_secondary_web_verification(
            'need_2fa','secondaryAuth',True,False))
        self.assertFalse(needs_secondary_web_verification(
            'need_2fa','repair',False,False))
        self.assertTrue(needs_secondary_web_verification(
            'need_2fa','repair',True,False))

    def test_required_web_proof_controls_final_status(self):
        trace={'complete':{'auth_type':'sa','http':200}}
        self.assertEqual('valid',refine_repair_web_status(
            'need_2fa',{'status':'valid'},trace,required=True,
            web_status='valid'))
        self.assertEqual('wrong_password',refine_repair_web_status(
            'need_2fa',{'status':'wrong_password'},required=True,
            web_status='wrong_password'))
        self.assertEqual('security_lock',refine_repair_web_status(
            'need_2fa',{'status':'security_lock'},required=True,
            web_status='security_lock'))
        self.assertEqual('timeout',refine_repair_web_status(
            'need_2fa',{},required=True,web_status='web_timeout'))
        self.assertEqual('error',refine_repair_web_status(
            'need_2fa',{},required=True,web_status='web_error'))

if __name__=='__main__':unittest.main()
