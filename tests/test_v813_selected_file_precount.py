import unittest
from pathlib import Path
ROOT=Path(__file__).resolve().parents[1]
class SelectedFilePrecountRetiredTests(unittest.TestCase):
    def test_v813_precount_is_retired(self):
        bat=(ROOT/'start-windows-server.bat').read_text('utf-8')
        run=(ROOT/'run_mp.py').read_text('utf-8')
        self.assertNotIn('count_text_source',bat)
        self.assertNotIn('known_stream_total(args.accounts)',run)
if __name__=='__main__': unittest.main()
