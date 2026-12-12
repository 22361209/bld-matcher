from __future__ import annotations

import shutil
import unittest
from pathlib import Path

from tests.node_test_helper import run_node_test


PROJECT_ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(shutil.which("node"), "Node.js is unavailable")
class BrowserComponentTests(unittest.TestCase):
    def test_browser_components(self):
        for suite in ("combobox", "inline_results_navigation", "product_media_uploader", "tube_weight"):
            with self.subTest(suite=suite):
                run_node_test(self, PROJECT_ROOT / "tests/js" / f"{suite}.test.mjs", project_root=PROJECT_ROOT)
