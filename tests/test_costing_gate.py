"""A green remainder must not hide a missing financial check."""
import io
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import run_unittests
from tests.node_test_helper import run_node_test


class CostingGateTest(unittest.TestCase):
    def test_missing_price_case_cannot_be_replaced_by_an_unrelated_success(self):
        class Example(unittest.TestCase):
            def test_other(self):
                pass

        with patch.object(run_unittests, "PRICING_MODULES", {__name__: ("test_price",)}):
            suite = unittest.defaultTestLoader.loadTestsFromTestCase(Example)
            runner = unittest.TextTestRunner(stream=io.StringIO(), resultclass=run_unittests.PricingResult)
            result = runner.run(suite)
            assert isinstance(result, run_unittests.PricingResult)
            self.assertTrue(result.wasSuccessful())
            self.assertIn(f"{__name__}.test_price", result.omissions())

    @unittest.skipUnless(shutil.which("node"), "Node.js is unavailable.")
    def test_empty_js_file_is_not_a_passing_test(self):
        with tempfile.TemporaryDirectory() as folder:
            blank = Path(folder) / "empty.test.mjs"
            blank.touch()
            with self.assertRaises(AssertionError):
                run_node_test(self, blank, project_root=Path(folder), minimum_tests=1)
