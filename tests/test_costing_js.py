"""Run the editor suites, including new ones added alongside the existing files."""
from pathlib import Path
import unittest

from tests.node_test_helper import run_node_test


PROJECT_ROOT = Path(__file__).resolve().parents[1]


class CostingJavaScriptTest(unittest.TestCase):
    def test_costing_editor_state_helpers(self) -> None:
        folder = PROJECT_ROOT / "tests/js"
        # These suites are run by their feature tests. The gate checks the
        # union of the successful files so no delegated suite can be missed.
        delegated = {"costing_bushing_conversion.test.mjs", "costing_weight_boundaries.test.mjs"}
        # Keep the editor, picker, suppliers and pricing entry points required
        # even when a whole file is accidentally removed from the checkout.
        core = {"costing.test.mjs", "costing_part_picker.test.mjs",
                "costing_part_suppliers.test.mjs", "costing_line_pricing.test.mjs"}
        suites = core | ({file.name for file in folder.glob("costing*.test.mjs")} - delegated)
        for name in sorted(suites):
            with self.subTest(file=name):
                run_node_test(self, folder / name, project_root=PROJECT_ROOT, verify_cases=True)
