"""Regression cases for changing one saved cost sheet to a standalone bushing."""
from pathlib import Path
import shutil
import unittest
from uuid import uuid4

from app.modules.costing.category_service import CategoryService
from app.modules.costing.historical_categories import BUSHING_EXCLUDED_TERMS, bushing_convert_ids
from tests.node_test_helper import run_node_test
from tests.web_app_test_base import WebAppTestBase


class BushingConversionBrowserStateTest(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "Node.js is unavailable.")
    def test_category_switches(self):
        root = Path(__file__).resolve().parents[1]
        run_node_test(self, root / "tests/js/costing_bushing_conversion.test.mjs", project_root=root, minimum_tests=1)


class BushingConversionTest(WebAppTestBase):
    def setUp(self):
        assert self.web is not None
        self.client = self.web.app.test_client()
        self.login()
        self.service = self.web.app.extensions["costing_service"]

    def legacy(self, rows):
        return self.service.create({
            "code": "OLD-" + uuid4().hex[:10],
            "items": [{"category": category, "name": name, "amount": "1.2345678"} for category, name in rows],
        }, actor="导入", source="excel")

    def preview_and_save(self, old, **changes):
        payload = {"id": old["id"], "code": old["code"], "version": old["version"], "kind": "bushing", **changes}

        def post(path):
            response = self.client.post(path, json=payload, headers={"Accept": "application/json"})
            self.assertEqual(response.status_code, 200, response.get_json())
            return response.get_json()["record"]

        preview = post("/costs/preview")
        self.assertEqual(self.service.get(old["id"]), old)
        saved = post("/costs/" + old["id"])
        self.assertEqual(preview["items"], saved["items"])
        self.assertEqual(saved["net_cost"], old["net_cost"])
        self.assertEqual([item["line_total"] for item in saved["items"]], [item["line_total"] for item in old["items"]])
        self.assertEqual(self.service.revisions(old["id"])[0]["before"]["items"], old["items"])
        return saved["items"]

    def test_kind_only_converts_known_work_and_preserves_packaging_freight_and_unknown_lines(self):
        manufacture = [("其他", "管件"), ("其他", "冲压件"), ("安装", "安装制造费"), ("衬套", "球座"),
                       ("衬套", "内管"), ("焊接组件", "焊接工费"), ("表面处理", "电泳"), ("其他", "硫化")]
        protected = [("内包", "PE袋"), ("外包", "大箱"), ("球头", "木箱"), ("焊接组件", "气泡袋"),
                     ("衬套", "内袋"), ("内包", "衬套防护"), ("外包", "冲压件分摊"), ("球头", "客户配送费"),
                     ("成品运费", "发货"), ("未知", "另行核对"), ("其他", "补差")]
        old = self.legacy(manufacture + protected)
        self.assertEqual(bushing_convert_ids(old), [item["id"] for item in old["items"][:len(manufacture)]])
        saved = self.preview_and_save(old)
        self.assertTrue(all(item["category"] == "衬套组件" for item in saved[:len(manufacture)]))
        self.assertEqual(saved[len(manufacture):], old["items"][len(manufacture):])
        for name in ("PE袋", "大箱", "木箱", "气泡袋", "内袋"):
            self.assertTrue(any(term in name for term in BUSHING_EXCLUDED_TERMS), name)

    def test_explicit_category_choices_win_over_automatic_conversion_in_preview_and_save(self):
        directory = CategoryService(self.service.db_path)
        custom = directory.change("create", {"name": "专用安装" + uuid4().hex[:8], "group_key": "成品总装"}, actor="管理员")
        names = ("焊接工费", "主板", "副板", "加强板", "管件", "支架", "焊接管")
        old = self.legacy([("焊接组件", name) for name in names])
        items = [dict(row) for row in old["items"]]
        items[0].update(category="成品总装", category_key="成品总装", category_version=1)
        items[1].update(category=custom["name"], category_key=custom["id"], category_version=custom["version"])
        # User deliberately selected the old category again after the automatic conversion.
        items[2].update(category="焊接组件", category_key="焊接组件", category_version=1)
        items[3].update(category="球头组件")  # An older editor sends only the changed label.
        items[4].update(name="气 泡 袋")
        items[5].pop("category")  # New editors omit the unchanged label. Older ones send it on item 6.
        saved = self.preview_and_save(old, items=items)
        self.assertEqual([row["category"] for row in saved],
                         ["成品总装", custom["name"], "焊接组件", "球头组件", "焊接组件", "衬套组件", "衬套组件"])
        self.assertEqual((saved[1]["category_id"], saved[1]["category_group"]), (custom["id"], "成品总装"))
        self.assertTrue(all("category_key" not in row and "category_version" not in row for row in saved))

    def test_omitted_categories_keep_legacy_quote_roles_except_on_rows_actually_converted(self):
        old = self.service.create({"code": "ROLES-" + uuid4().hex[:8], "items": [
            {"name": name, "category": "焊接组件", "amount": "0.98", "quote_role": role}
            for name, role in (("老代号A", "inner"), ("老代号B", "outer"), ("老代号C", "freight"),
                               ("管件", "weld"), ("支架", "ecoat"), ("加强板", "ecoat"))
        ]}, actor="导入", source="excel")
        items = [{key: row[key] for key in ("id", "name", "amount")} for row in old["items"]]
        items[4].update(category="焊接组件", category_key="焊接组件", category_version=1)
        items[5].update(category="焊接组件", category_key="焊接组件", category_version=1, quote_role="ecoat")
        saved = self.preview_and_save(old, items=items)
        self.assertEqual(saved[:3], old["items"][:3])
        self.assertEqual(saved[3]["category"], "衬套组件")
        self.assertNotIn("quote_role", saved[3])
        self.assertEqual(saved[4]["category"], "焊接组件")
        self.assertNotIn("quote_role", saved[4])
        self.assertEqual(saved[5], old["items"][5])
