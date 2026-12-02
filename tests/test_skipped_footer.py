import json
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest
import web
from gsanode.local_ledger import OTHER_RESULT_STATUSES


class SkippedFooterTests(unittest.TestCase):
    def test_skipped_has_independent_category_not_other(self):
        self.assertEqual(('undetermined','error','need_mac'),OTHER_RESULT_STATUSES)
        self.assertIn('<option value="duplicate_skipped">',web.PAGE)
        self.assertNotIn('同邮箱跳过',re.search(r'<option value="other">(.*?)</option>',web.PAGE).group(1))

    def test_no_added_card_and_badge_is_in_lower_right_progress_area(self):
        stats=web.PAGE.split('<div class="stats">',1)[1].split('<div class="prog">',1)[0]
        self.assertEqual(12,len(re.findall(r'class="stat"',stats)))
        self.assertNotIn('pSkipped',stats)
        self.assertRegex(web.PAGE,r'<div class="progress-right">\s*<span id="pSpeed">[\s\S]*?id="pSkipped"')
        self.assertIn('align-items:flex-end',web.PAGE)
        self.assertIn('margin-left:auto',web.PAGE)
        self.assertIn('renderSkippedCount(by.duplicate_skipped);',web.PAGE)

    @unittest.skipUnless(shutil.which('node'),'Node is optional for developer UI tests')
    def test_badge_renders_count_abbreviation_and_exact_accessibility_value(self):
        page=web.PAGE
        helpers=page[page.index('const num ='):page.index('const esc =')]
        start=page.index('function setStat(');functions=page[start:page.index('let LIVE_READ_FAILURES',start)]
        js="const el={textContent:'',setAttribute(k,v){this[k]=v}};const $=()=>el;\n"+helpers+functions
        js+="for(const [value,label,exact] of [[0,'0','0'],[530,'530','530'],[20000001,'2000万','20,000,001'],[undefined,'0','0'],[Infinity,'0','0'],[-1,'0','0']]){renderSkippedCount(value);if(el.textContent!=='已跳过：'+label+' 次'||!el.title.includes(exact)||!el['aria-label'].includes(exact))throw Error(JSON.stringify(el));}\nconsole.log('6 footer cases passed');"
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/'footer.js';p.write_text(js,encoding='utf-8')
            r=subprocess.run([shutil.which('node'),str(p)],capture_output=True,text=True)
        self.assertEqual(0,r.returncode,r.stderr)


if __name__=='__main__':unittest.main()
