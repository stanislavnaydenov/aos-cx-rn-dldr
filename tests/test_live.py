"""Live checks against HPE's site. Run with: RN_LIVE=1 python -m unittest tests.test_live -v"""

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import aos_cx_rn_dldr as rn  # noqa: E402


@unittest.skipUnless(os.environ.get("RN_LIVE") == "1", "set RN_LIVE=1 to run live HPE checks")
class LiveTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        cls.client = rn.HPEClient(rn.Cache(Path(cls.temp.name) / "cache"))

    @classmethod
    def tearDownClass(cls):
        cls.temp.cleanup()

    def run_main(self, argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = rn.main(argv + ["--no-input"], client_factory=lambda args: self.client)
        return code, out.getvalue(), err.getvalue()

    def test_catalog(self):
        catalog = rn.series_catalog(self.client)
        self.assertEqual(rn.resolve_platform("6410", catalog).slug, "6300-6400")
        self.assertIn("8360", catalog)

    def test_known_fix_is_found(self):
        code, out, err = self.run_main(["-p", "6400", "--version", "10.16", "--search", "434235", "--json"])
        self.assertEqual(code, 0, err)
        builds = {(item["build"], item["section"]) for item in json.loads(out)}
        self.assertIn(("10.16.1060", "Resolved Issues"), builds)

    def test_download(self):
        folder = Path(self.temp.name) / "out"
        code, out, err = self.run_main(["-p", "6400", "--version", "10.16.1060", "--output-dir", str(folder)])
        self.assertEqual(code, 0, err)
        markup = Path(out.strip()).read_text("utf-8")
        self.assertIn("Resolved Issues", markup)
        self.assertIn('id="bug-434235"', markup)

    def test_second_download_is_revalidated(self):
        folder = Path(self.temp.name) / "again"
        argv = ["-p", "6400", "--version", "10.16.1060", "--output-dir", str(folder)]
        self.assertEqual(self.run_main(argv)[0], 0)
        self.client = rn.HPEClient(self.client.cache)  # a new run: same disk cache, empty memory
        code, _, err = self.run_main(argv)
        self.assertEqual(code, 0, err)
        self.assertIn("up to date", err)
        self.assertGreater(self.client.not_modified, 0, err)


if __name__ == "__main__":
    unittest.main()
