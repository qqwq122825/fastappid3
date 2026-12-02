import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


class DashboardCompactTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source=(Path(__file__).resolve().parents[1]/'web.py').read_text('utf-8')

    def test_exact_formatter_and_other_data_paths_are_unchanged(self):
        self.assertIn('const num = n => (n ?? 0).toLocaleString();',self.source)
        self.assertIn("notation: 'compact', maximumFractionDigits: 1",self.source)
        self.assertIn('el.title = `精确值：${num(value)}`',self.source)
        self.assertIn('renderUploadCounts(sent.line_counts',self.source)

    @unittest.skipUnless(shutil.which('node'),'Node is optional for developer UI tests')
    def test_screenshot_values_boundaries_and_exact_tooltips(self):
        helpers=self.source[self.source.index('const num ='):self.source.index('const esc =')]
        start=self.source.index('function setStat(');end=self.source.index('let LIVE_READ_FAILURES',start)
        cases=[(0,'0'),(9999,'9,999'),(10000,'1万'),(12345,'1.2万'),
               (4080676,'408.1万'),(3981148,'398.1万'),(2276936,'227.7万'),
               (20000001,'2000万'),(99999999,'1亿'),(100000000,'1亿'),
               (250000000,'2.5亿'),(1000000000000,'1万亿'),(-4080676,'-408.1万')]
        js="const el={textContent:'',setAttribute(k,v){this[k]=v}};const $=()=>el;\n"+helpers+self.source[start:end]
        js+='\nconst cases='+json.dumps(cases)+';\n'
        js+="for(const [value,expected] of cases){setStat('sTotal',value);if(el.textContent!==expected)throw Error(value+':'+el.textContent);if(el.title!=='精确值：'+num(value)||el['aria-label']!==el.title)throw Error('precision');}\n"
        js+="for(const v of [undefined,null,NaN,Infinity]){setStat('sTotal',v);if(el.textContent!=='0')throw Error('invalid fallback');}\nconsole.log(JSON.stringify({cases:cases.length,invalid_cases:4,screenshot:'408.1万',exact_title:'精确值：4,080,676'}));"
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/'check.js';path.write_text(js,encoding='utf-8')
            p=subprocess.run([shutil.which('node'),str(path)],capture_output=True,text=True)
        self.assertEqual(0,p.returncode,p.stderr)
        self.assertEqual(13,json.loads(p.stdout)['cases'])

    @unittest.skipUnless(shutil.which('node'),'Node is optional for developer UI tests')
    def test_entire_inline_page_remains_valid_javascript(self):
        script=self.source.split('<script>',1)[1].split('</script>',1)[0]
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/'page.js';path.write_text(script,encoding='utf-8')
            p=subprocess.run([shutil.which('node'),'--check',str(path)],capture_output=True,text=True)
        self.assertEqual(0,p.returncode,p.stderr)


if __name__=='__main__':unittest.main()
