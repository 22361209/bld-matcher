"""Explicit part selection on paired sheets with pre-directory expense labels."""
from pathlib import Path
import shutil
import unittest
from uuid import uuid4

from tests.node_test_helper import run_node_test
from tests.web_app_test_base import WebAppTestBase


class SharedPartPickerTest(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "Node.js is unavailable.")
    def test_editor_selection(self):
        root = Path(__file__).resolve().parents[1]
        run_node_test(self, root / "tests/js/costing_shared_part_categories.test.mjs", project_root=root, minimum_tests=3)


class SharedPartCategoriesTest(WebAppTestBase):
    def setUp(self):
        assert self.web is not None
        self.client = self.web.app.test_client()
        self.login()
        self.service = self.web.app.extensions["costing_service"]
        self.code = "SEAT-" + uuid4().hex[:8]
        self.assertEqual(self.post("/costs/parts", {"name": "球座", "code": self.code}).status_code, 201)

    def post(self, path, data):
        return self.client.post(path, json=data, headers={"Accept": "application/json"})

    def pair(self, lines):
        return self.service.create({
            "code": self.code + "-7100LA", "create_pair": True,
            "items": [{"category": category, "name": name, "amount": "1"} for category, name in lines],
        }, source="excel", actor="导入")

    def replace(self, left, **fields):
        items = [{"id": row["id"], "pair_kind": "shared", "name": "球座", "product_code": self.code,
                  "selected_part_code": self.code, "mode": "unit", "quantity": "2", "unit_price": "2.3", **fields}
                 for row in left["items"]]
        return self.post("/costs/" + left["id"], {"version": left["version"], "peer_version": left["peer_version"],
                                                 "items": items})

    def test_both_sides_drop_legacy_fees_without_changing_an_independent_component(self):
        from app.modules.costing.category_service import CategoryService

        group = CategoryService(self.service.db_path).change(
            "create", {"name": "专用球座" + uuid4().hex[:8], "group_key": "球头组件"}, actor="管理员")
        left = self.pair([("内包", "PE袋"), ("球头", "内袋"), ("外包", "大箱"), ("其他", "配送费"),
                          ("衬套组件", "专用支架")])
        peer_id = left["pair"]["peer_id"]
        res = self.replace(left, category=group["name"], category_key=group["id"], category_version=group["version"])
        self.assertEqual(res.status_code, 200, res.get_json())
        saved, peer = self.service.get(left["id"]), self.service.get(peer_id)
        for row in saved["items"] + peer["items"][:-1]:
            self.assertEqual(row["category"], group["name"])
            self.assertEqual((row["category_id"], row["category_group"]), (group["id"], "球头组件"))
            self.assertNotIn("quote_role", row)
        self.assertEqual(peer["items"][-1]["category"], "衬套组件")
        self.assertNotIn("category_id", peer["items"][-1])
        for row in saved["items"] + peer["items"]:
            self.assertEqual((row["name"], row["product_code"], row["unit_price"]), ("球座", self.code, "2.3"))
        self.assertEqual((saved["net_cost"], peer["net_cost"]), ("23", "11.5"))

    def test_omitting_the_replacement_category_cannot_save_unrecognized_shared_fees(self):
        left = self.pair([("外包", "大箱")])
        right = self.service.get(left["pair"]["peer_id"])
        for fields in ({}, {"category": "外包"}):
            res = self.replace(left, **fields)
            self.assertEqual(res.status_code, 422, res.get_json())
            self.assertEqual(self.service.get(left["id"]), left)
            self.assertEqual(self.service.get(right["id"]), right)

    def test_builtin_replacement_removes_old_fee_identity_but_keeps_custom_peer_component_and_usage(self):
        from app.modules.costing.category_service import CategoryService

        directory = CategoryService(self.service.db_path)
        packing, component = [
            directory.change("create", {"name": name + uuid4().hex[:8], "group_key": key}, actor="管理员")
            for name, key in (("箱材", "外包装"), ("专用胶芯", "衬套组件"))
        ]
        left = self.service.create({"code": self.code + "-8100LA", "create_pair": True, "items": [
            {"category": packing["name"], "name": "纸箱", "amount": "2"},
            {"category": component["name"], "name": "内管", "mode": "unit", "quantity": "3", "unit_price": "1"},
        ]}, actor="建单")
        res = self.replace(left, category="球头组件", category_key="球头组件", category_version=1)
        self.assertEqual(res.status_code, 200, res.get_json())
        fee, kept = self.service.get(left["pair"]["peer_id"])["items"]
        self.assertEqual((fee["category"], fee["quantity"]), ("球头组件", "1"))
        self.assertNotIn("category_id", fee)
        self.assertNotIn("category_group", fee)
        self.assertEqual((kept["category_id"], kept["category_group"]), (component["id"], "衬套组件"))
        self.assertEqual((kept["name"], kept["quantity"], kept["line_total"]), ("球座", "3", "6.9"))
