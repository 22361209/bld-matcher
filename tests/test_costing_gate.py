"""A missing scenario, skipped suite or empty editor file must not pass."""
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts import run_unittests
from tests.node_test_helper import run_node_test


class CostingGateTest(unittest.TestCase):
    def omissions(self, case, *, additional=()):
        runner = unittest.TextTestRunner(stream=io.StringIO(), resultclass=run_unittests.PricingResult)
        modules = {__name__, *additional}
        with patch.object(run_unittests.PricingResult, "modules", modules):
            result = runner.run(unittest.defaultTestLoader.loadTestsFromTestCase(case))
            self.assertTrue(result.wasSuccessful())
            return result.omissions({"制造", "运费"}, {"editor.test.mjs"})

    def test_renaming_and_merging_methods_preserves_evidence(self):
        class Merged(unittest.TestCase):
            def test_any_name(self):
                self.verified_samples = {"运费", "制造"}
                self.verified_node_suites = {"editor.test.mjs"}

        self.assertEqual(self.omissions(Merged), [])
        self.assertEqual(self.omissions(Merged, additional={"tests.test_costing_new"}), ["tests.test_costing_new"])

    def test_unrelated_success_cannot_replace_a_sample_or_a_disabled_js_suite(self):
        class Missing(unittest.TestCase):
            def test_only_one_case(self):
                self.verified_samples = {"制造"}

            def test_unrelated(self):
                self.verified_samples = {"其他"}

        self.assertEqual(set(self.omissions(Missing)), {"样单 运费", "editor.test.mjs"})

    def test_skipped_or_expected_failure_cannot_satisfy_price_gate(self):
        class Example(unittest.TestCase):
            def test_all_examples(self):
                self.verified_samples = {"制造", "运费"}
                self.verified_node_suites = {"editor.test.mjs"}

            @unittest.skip("disabled")
            def test_skipped(self):
                pass

            @unittest.expectedFailure
            def test_expected_failure(self):
                self.fail("wrong price")

        self.assertEqual({s.split(" (")[0] for s in self.omissions(Example)},
                         {Example(name).id() for name in ("test_skipped", "test_expected_failure")})

    def test_new_suites_enter_the_gate_without_a_registration_step(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "test_costing_new.py").touch()
            self.assertIn("tests.test_costing_new", run_unittests.costing_modules(root))

    def test_disabled_or_incomplete_node_runs_produce_no_evidence(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            file = root / "example.test.mjs"
            for body in ("", 'test.skip("skip", () => {});', 'test.todo("todo");',
                         'test("cancel", {timeout:5}, () => new Promise(r => setTimeout(r, 50)));', 'test("fail", () => {throw Error()});'):
                with self.subTest(body=body):
                    file.write_text('import test from "node:test";\n' + body)
                    with self.assertRaises(AssertionError):
                        run_node_test(self, file, project_root=root, verify_cases=True)
            with patch("tests.node_test_helper.shutil.which", return_value=None), self.assertRaises(AssertionError):
                run_node_test(self, file, project_root=root, verify_cases=True)
            self.assertNotIn("verified_node_suites", vars(self))
