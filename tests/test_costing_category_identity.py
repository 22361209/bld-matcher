"""Editable names must never substitute another category for an existing selection."""
from __future__ import annotations

from html import unescape
import json
import re
from uuid import uuid4

from tests.web_app_test_base import WebAppTestBase


class CostCategoryIdentityTest(WebAppTestBase):
    def setUp(self):
        from app.modules.costing.category_service import CategoryService

        assert self.web is not None
        self.client = self.web.app.test_client()
        self.login()
        self.service = self.web.app.extensions["costing_service"]
        self.admin = CategoryService(self.service.db_path)
        self.code = uuid4().hex[:10].upper()

    def category(self, name, group):
        return self.admin.change("create", {"name": name, "group_key": group}, actor="test")

    def post(self, path, **fields):
        return self.client.post(path, json={"code": self.code, **fields}, headers={"Accept": "application/json"})

    def editor(self, url):
        page = self.client.get(url).get_data(as_text=True)
        return tuple(json.loads(unescape(re.findall(fr'data-{key}="([^"]+)"', page)[0]))
                     for key in ("record", "references"))

    def test_reused_name_selects_new_identity_after_reload_and_changes_actual_quote(self):
        from app.modules.costing.quote_scenarios import Scope

        entry = self.category("支架工费", "衬套组件")
        saved = self.service.create({"code": self.code, "items": [
            {"category": "焊", "name": "主板", "amount": "10"},
            {"category": "支架工费", "name": "工费", "amount": "3"},
            {"category": "衬", "name": "胶套", "amount": "2"},
        ]}, actor="test")
        url = "/costs/" + saved["id"]
        self.admin.change("update", {**entry, "name": "衬套支架工费", "keywords": ""}, actor="test")
        replacement = self.category("支架工费", "焊接组件")
        record, refs = self.editor(url)
        self.assertEqual(record["items"][1]["category"], "衬套支架工费")
        items = record["items"]
        items[1].update(category="支架工费", category_key=replacement["id"], category_version=replacement["version"])
        response = self.post(url, items=items, version=1)
        self.assertEqual(response.status_code, 200)
        reopened, _ = self.editor(url)
        row = reopened["items"][1]
        self.assertEqual((row["category_id"], row["category_group"], row["category"]),
                         (replacement["id"], "焊接组件", "支架工费"))
        self.assertEqual(refs["category_keys"]["支架工费"], replacement["id"])
        self.assertEqual(refs["category_versions"][replacement["id"]], replacement["version"])
        quote = self.service.list(q=self.code, quote_scope=Scope("without_bushing", False, False, False, False))
        price = quote["quotes"][self.code]
        self.assertEqual((price["net_cost"], price["minimum_tax_price"]), ("13", "17.88"))
        self.assertEqual([item["index"] for item in price["included_lines"]], [1, 2])
        self.assertEqual(self.service.revisions(saved["id"])[0]["before"]["items"][1]["category_id"], entry["id"])
        self.assertNotIn("category_key", row)
        self.assertNotIn("category_version", row)

    def test_ambiguous_old_name_cannot_silently_change_or_ignore_the_selected_group(self):
        entry = self.category("原工序", "衬套组件")
        old = self.service.create({"code": self.code, "items": [
            {"name": "冲压件", "category": "原工序", "amount": "4"}]}, actor="test")
        self.admin.change("update", {**entry, "name": "衬套冲压工序", "keywords": ""}, actor="test")
        self.category("原工序", "焊接组件")
        url = "/costs/" + old["id"]
        row = {"id": old["items"][0]["id"], "name": "冲压件", "amount": "5"}
        stale = dict(row, category="原工序", category_key=entry["id"], category_version=entry["version"])
        for ambiguous in [stale, dict(row, category="原工序")]:
            for path in ["/costs/preview", url]:
                result = self.post(path, id=old["id"], items=[ambiguous], version=1)
                self.assertEqual(result.status_code, 409)
        self.assertEqual(self.service.get(old["id"]), old)
        self.assertEqual(len(self.service.revisions(old["id"])), 1)
        for path, fields in [("/costs/preview", {}), ("/costs/preview", {"items": [row]}), (url, {"items": [row]})]:
            saved = self.post(path, id=old["id"], version=1, **fields).get_json()["record"]
            self.assertEqual(saved["items"][0]["category_id"], entry["id"])
            self.assertEqual(saved["net_cost"], "5" if fields else "4")

    def test_stale_selection_or_wrong_version_cannot_mutate_either_side(self):
        entry = self.category("压装支架", "球头组件")
        row = {"name": "支架", "amount": "4", "category": entry["name"],
               "category_key": entry["id"], "category_version": entry["version"]}
        self.admin.change("update", {**entry, "name": "球头压装支架", "keywords": ""}, actor="test")
        self.category("压装支架", "焊接组件")
        for case in [row, {**row, "category": "球头压装支架"}, {**row, "category_key": "焊接组件"}]:
            self.assertEqual(self.post("/costs/new", items=[case], create_pair=True, code="K8123LA").status_code, 409)
        for code in ("K8123LA", "K8123RA"):
            self.assertEqual(self.service.list(q=code)["total"], 0)

    def test_disabled_exact_name_and_keyword_do_not_fall_through_to_a_different_group(self):
        old = self.admin.change("create", {"name": "圆芯", "group_key": "球头组件", "keywords": "老芯"}, actor="test")
        self.category("圆芯装配", "衬套组件")
        self.category("老芯加工", "焊接组件")
        sheet = self.service.create({"code": self.code, "items": [
            {"category": "圆芯", "name": "衬管", "amount": "4"}]}, actor="test")
        self.admin.change("disable", old, actor="test")
        catalog = self.service.category_catalog()
        for word in ("圆芯", " 圆　芯", "老芯"):
            self.assertEqual(catalog.match(word), "")
            bad = self.post("/costs/new", code=self.code + "X", items=[{"name": "支架", "amount": "5", "category": word}])
            self.assertEqual(bad.status_code, 422)
        url = "/costs/" + sheet["id"]
        reopened, refs = self.editor(url)
        self.assertIn("圆芯", refs["category_disabled_terms"])
        self.assertNotIn("圆芯", refs["category_keys"])
        self.assertEqual(reopened["items"][0]["category"], "圆芯")
        row = {"id": sheet["items"][0]["id"], "name": "衬管", "amount": "5"}
        saved = self.post(url, version=1, items=[row]).get_json()["record"]
        self.assertEqual((saved["items"][0]["category_id"], saved["net_cost"]), (old["id"], "5"))
        self.assertEqual(catalog.match("圆芯装配"), "圆芯装配")
