import hashlib
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch
import web


class IdleDeviceDisplayTests(unittest.TestCase):
    def test_refresh_button_and_binding_removed_but_polling_kept(self):
        self.assertNotIn('id="refresh"', web.PAGE)
        self.assertNotIn("$('refresh').onclick", web.PAGE)
        self.assertIn('tick(); setInterval(tick, 1000);', web.PAGE)
        self.assertIn('id="devicePoolCount" aria-live="polite"', web.PAGE)

    def test_first_open_reads_existing_pool_without_live_file(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            key = hashlib.sha256(web.DEVICE_ORIGIN.encode()).hexdigest()[:24]
            for slot in ('01', '02', '03'):
                (root / 'pool' / key / 'devices' / slot).mkdir(parents=True)
            with patch.object(web, 'LIVE', str(root / 'missing.json')), \
                 patch.object(web, 'DEVICE_ROOT', str(root / 'pool')), \
                 patch.object(web, '_active_task_record', return_value=None), \
                 patch.object(web, '_finalize_success_cleanup', return_value=None):
                state = web._live_state_uncached()
            self.assertEqual(3, state['device_total'])
            self.assertFalse(state['running'])
            self.assertIn('error', state)  # This hint must not hide the count.

    def test_renderer_handles_empty_idle_running_login_and_error(self):
        page = web.PAGE
        start = page.index('function renderDevicePool(')
        helper = page[start:page.index('let LIVE_READ_FAILURES', start)]
        js = "const elements={};const $=id=>(elements[id]??={textContent:'KEEP'});const num=n=>(n??0).toLocaleString('en-US');\n" + helper
        cases = [
            ({'running': False, 'device_total': 0}, '当前设备：0 台'),
            ({'running': False, 'device_total': 3, 'error': 'not started'}, '当前设备：3 台'),
            ({'running': False, 'device_total': 2, 'device_registered': 999}, '当前设备：2 台'),
            ({'running': True, 'device_registered': 4, 'device_in_use': 2, 'device_registering': 1}, '已注册设备：4 台'),
            ({'running': False, 'device_ready': 5}, '当前设备：5 台'),
        ]
        js += 'const cases=' + json.dumps(cases, ensure_ascii=False) + ';\n'
        js += "for(const [data,text] of cases){renderDevicePool(data);if(!$('devicePoolCount').textContent.startsWith(text))throw Error(JSON.stringify(data));}\n"
        js += "for(const data of [{error:'backend failed'},{need_login:true,device_total:999}]){const old=$('devicePoolCount').textContent;renderDevicePool(data);if($('devicePoolCount').textContent!==old)throw Error('must keep last count');}\nconsole.log('7 renderer cases passed');"
        result = subprocess.run(['node', '-e', js], text=True, capture_output=True)
        self.assertEqual(0, result.returncode, result.stderr)

    def test_count_render_occurs_before_empty_page_error_return(self):
        tick = web.PAGE.split('async function tick(){', 1)[1]
        self.assertLess(tick.index('renderDevicePool(d);'), tick.index('if(d.error){'))
