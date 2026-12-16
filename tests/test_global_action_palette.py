from __future__ import annotations

import re
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


class GlobalActionPaletteTests(unittest.TestCase):
    def test_toolbar_openers_share_neutral_role_and_do_not_promote_mutations(self):
        openers = {
            "products.html": "data-open-product-modal",
            "customers.html": "data-open-customer-create-modal",
            "materials.html": "data-open-material-modal",
            "costing_parts.html": "data-part-new",
            "result.html": "data-open-download-modal",
        }
        for file, marker in openers.items():
            with self.subTest(template=file):
                html = (ROOT / "templates" / file).read_text()
                buttons = [tag for tag in re.findall(r"<button\b[^>]+>", html) if marker in tag]
                self.assertTrue(buttons)
                self.assertTrue(all("linear-button subtle" in tag and 'type="button"' in tag for tag in buttons))

    def test_palette_and_confirmation_preserve_primary_and_danger_roles(self):
        css = (ROOT / "static/components/command_controls.css").read_text()
        self.assertRegex(css, r"(?s)\.toolbar-popover > summary,.*?background: var\(--linear-surface\)")
        self.assertRegex(css, r"(?s)\.toolbar-popover\[open\] > summary,.*?background: var\(--linear-subtle\)")
        self.assertRegex(css, r"(?s)\.linear-button\.primary,.*?background: var\(--linear-accent\)")
        self.assertRegex(css, r"(?s)\.linear-button\.danger \{\s+color: var\(--linear-danger\)")
        product = (ROOT / "templates/product_form.html").read_text()
        self.assertIn('class="linear-button primary" type="submit">保存产品', product)
        self.assertIn('class="linear-button danger"', product)
        script = (ROOT / "static/components/confirm-dialog.js").read_text()
        self.assertIn('classList.toggle("danger", dangerous)', script)
        self.assertIn('classList.toggle("primary", !dangerous)', script)
