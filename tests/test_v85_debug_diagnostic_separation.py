import os,tempfile,unittest
import simple,web

class DebugDiagnosticSeparationTests(unittest.TestCase):
    def test_flags_are_different_files(self):
        self.assertNotEqual(os.path.realpath(simple.DEBUG_FLAG),
                            os.path.realpath(web.DIAGNOSTIC_FLAG))
        self.assertTrue(simple.DEBUG_FLAG.endswith('debug.enabled'))
        self.assertTrue(web.DIAGNOSTIC_FLAG.endswith('diagnostic.enabled'))

    def test_debug_mode_alone_controls_full_result_storage(self):
        full={'source_row_id':1,'email':'a@b','password':'p','status':'valid',
              'detail':'au=secondaryAuth full','apple_message':'FULL',
              'proxy_entries':['private']}
        minimal=simple.compact_result_event(
            {'row':full,'ledger_row':dict(full)},debug=False)
        debug=simple.compact_result_event(
            {'row':full,'ledger_row':dict(full)},debug=True)
        self.assertNotIn('apple_message',minimal['ledger_row'])
        self.assertIn('apple_message',debug['ledger_row'])

    def test_web_exposes_separate_controls_and_descriptions(self):
        self.assertIn('id="debugMode"',web.PAGE)
        self.assertIn('完整业务明细落库，正常任务不要勾',web.PAGE)
        self.assertIn('id="diagnosticToggle"',web.PAGE)
        self.assertIn('CPU、线程、扫描、验证、队列和I/O状态',web.PAGE)
        self.assertIn("debug_mode:$('debugMode').checked",web.PAGE)

    def test_debug_setter_does_not_touch_diagnostic_flag(self):
        with tempfile.TemporaryDirectory() as d:
            old=web.DEBUG_FLAG; web.DEBUG_FLAG=os.path.join(d,'debug.enabled')
            diagnostic=os.path.join(d,'diagnostic.enabled')
            open(diagnostic,'w').close()
            try:
                self.assertTrue(web.set_debug_mode(True)['debug_mode'])
                self.assertTrue(os.path.isfile(web.DEBUG_FLAG))
                self.assertTrue(os.path.isfile(diagnostic))
                self.assertFalse(web.set_debug_mode(False)['debug_mode'])
                self.assertTrue(os.path.isfile(diagnostic))
            finally:
                web.DEBUG_FLAG=old

if __name__=='__main__': unittest.main()
