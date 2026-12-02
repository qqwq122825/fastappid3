import json
import os
import tempfile
import unittest
from unittest import mock
from pathlib import Path

import web

ROOT=Path(__file__).resolve().parents[1]

class BrowserSelectBlankTests(unittest.TestCase):
    def test_blank_batch_path_uses_browser_select(self):
        text=(ROOT/'start-windows-server.bat').read_text(encoding='utf-8')
        self.assertIn('blank = choose in browser',text)
        self.assertIn('web.py --host 0.0.0.0 --port 8777 --browser-select',text)
        self.assertIn('none selected; choose or upload in browser',text)

    def test_cli_flag_and_empty_api_contract_exist(self):
        text=(ROOT/'web.py').read_text(encoding='utf-8')
        self.assertIn("ap.add_argument('--browser-select', action='store_true'",text)
        self.assertIn("STATE['accounts'] = ('' if args.browser_select",text)
        self.assertIn("'empty_selection': True",text)
        self.assertIn("if(a.empty_selection)",text)

    def test_empty_accounts_api_returns_selectable_empty_state(self):
        handler=object.__new__(web.Handler)
        handler.path='/api/accounts'
        handler.client_address=('127.0.0.1',12345)
        captured={}
        handler._json=lambda value,status=200: captured.update(value=value,status=status) or value
        handler._authorized=lambda: True
        with mock.patch.dict(web.STATE,accounts=''):
            result=handler._do_get()
        self.assertTrue(result['empty_selection'])
        self.assertEqual('',result['name'])
        self.assertEqual(0,result['total'])
        self.assertNotIn('error',result)

if __name__=='__main__':
    unittest.main()
