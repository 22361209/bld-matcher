import base64
import io
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

from PIL import Image


ROOT = Path(__file__).resolve().parents[1]


class NavigationIdentityTest(unittest.TestCase):
    def test_login_and_navigation_share_the_wordmark(self):
        for filename in ("_nav.html", "_costing_nav.html", "login.html"):
            with self.subTest(filename=filename):
                template = (ROOT / "templates" / filename).read_text()
                self.assertIn("filename='bld-wordmark.svg'", template)
                self.assertIn('alt="BLD"', template)
        for asset in ("bld-wordmark.svg", "favicon.svg"):
            svg = ET.parse(ROOT / "static" / asset).getroot()
            self.assertEqual(svg.tag, "{http://www.w3.org/2000/svg}svg")
            self.assertIn("viewBox", svg.attrib)

    def test_login_artwork_embeds_the_product_photo_without_external_requests(self):
        login = (ROOT / "templates/login.html").read_text()
        self.assertIn("filename='login-control-arm.svg'", login)
        svg = ET.parse(ROOT / "static/login-control-arm.svg").getroot()
        photo = svg.find("{http://www.w3.org/2000/svg}image")
        self.assertIsNotNone(photo)
        source = photo.attrib["{http://www.w3.org/1999/xlink}href"]
        media, payload = source.split(",", 1)
        self.assertEqual(media, "data:image/webp;base64")
        with Image.open(io.BytesIO(base64.b64decode(payload, validate=True))) as image:
            image.load()
            self.assertIn("A", image.getbands())
            self.assertEqual(image.size, (int(photo.attrib["width"]), int(photo.attrib["height"])))

    def test_navigation_prefers_display_name_and_keeps_login_and_role(self):
        template = (ROOT / "templates/_nav.html").read_text()

        expected = (
            "{{ g.user.display_name or g.user.username }}</strong>"
            "<small>{{ g.user.username }} · {{ g.user.role_name or ROLE_LABELS.get(g.user.role, g.user.role) }}</small>"
        )
        self.assertEqual(template.count(expected), 1)

    def test_user_menu_exposes_change_password_and_gates_admin_links(self):
        template = (ROOT / "templates/_nav.html").read_text()

        self.assertIn('<details class="admin-menu" data-admin-menu>', template)
        self.assertNotIn(
            '{% if can("manage_users") or can("view_logs") or can("sync_product_data") %}',
            template,
        )
        self.assertIn("url_for('change_password')", template)
        self.assertIn("账号设置", template)
        self.assertIn('{% if can("manage_users") %}', template)
        self.assertIn('{% if can("view_logs") %}', template)
        self.assertIn('{% if can("sync_product_data") %}', template)

    def test_mobile_navigation_marks_only_existing_core_entries_and_keeps_permission_guards(self):
        template = (ROOT / "templates/_nav.html").read_text()
        precision_css = (ROOT / "static/components/precision.css").read_text()
        nav_js = (ROOT / "static/nav.js").read_text()

        self.assertIn('class="mobile-workspace-trigger" type="button" aria-expanded="false"', template)
        self.assertIn('aria-controls="mobile-workspace-nav" data-mobile-workspace-trigger', template)
        self.assertIn('class="nav-links" id="mobile-workspace-nav" data-mobile-workspace-menu', template)
        self.assertIn('{% if active_page == \'match\' %}', template)
        self.assertIn('{% if active_page == \'products\' %}', template)
        self.assertIn('{% if can("view_products") %}\n    <a class="nav-mobile-core', template)
        self.assertIn('{% if can("view_customers") %}\n      <a class="nav-mobile-secondary', template)
        self.assertIn('{% if can("view_customer_prices") %}\n      <a class="nav-mobile-secondary', template)
        self.assertIn('{% if can("view_contracts") %}\n      <div class="nav-menu contract-nav-menu nav-mobile-secondary"', template)
        self.assertIn('{% if can("view_material_drawings") %}\n      <a class="nav-mobile-secondary', template)
        self.assertIn("grid-template-columns: 58px minmax(0, 1fr) auto;", precision_css)
        self.assertIn(".app-nav.is-mobile-menu-open .nav-links {\n    display: grid;", precision_css)
        self.assertIn('nav.querySelector("[data-mobile-workspace-trigger]")', nav_js)
        self.assertIn('mobileWorkspaceMenu.addEventListener("click"', nav_js)
        self.assertIn('event.key === "Escape" && nav.classList.contains("is-mobile-menu-open")', nav_js)
