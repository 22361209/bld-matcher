from __future__ import annotations

from html import unescape
import json
import re
from unittest import TestCase
from uuid import uuid4

from app.modules.costing.editor_choices import editor_choices
from app.modules.costing.historical_categories import suggested_line_category
from app.modules.costing.line_categories import CATEGORY_ALIASES, CATEGORY_ROLES, match_category
from tests.web_app_test_base import WebAppTestBase


class CostingCategoriesTest(TestCase):
    def test_unique_names_before_aliases_and_ambiguous_input(self):
        self.assertEqual(len(CATEGORY_ROLES), 9)
        self.assertEqual(set(CATEGORY_ROLES), set(CATEGORY_ALIASES))
        for category, aliases in CATEGORY_ALIASES.items():
            for keyword in (category, *aliases):
                self.assertEqual(match_category(keyword), category, keyword)
        self.assertEqual([match_category(word) for word in
                          ("焊", " 表　面 ", "衬", "球", "总装", "内包", "外包", "公共", "运")], list(CATEGORY_ROLES))
        self.assertEqual(match_category("电泳"), "本体表面处理")
        for keyword in ("韩姐组件", "包装", "组件", "工费", "成品", "", " ", "其他"):
            self.assertEqual(match_category(keyword), "", keyword)

    def test_template_and_references_supply_only_fixed_categories(self):
        choices = editor_choices({"cartons": [{"name": "32*12*42"}], "rates": [
            {"name": "电泳"}, {"name": "焊接管", "category": "本体表面处理"}]})
        self.assertEqual(choices["category_aliases"], CATEGORY_ALIASES)
        for rows in choices["templates"].values():
            self.assertTrue(all(row["category"] in CATEGORY_ROLES for row in rows))
        arm = {row["name"]: row for row in choices["templates"]["arm"]}
        for names, mode in [(("主板", "电泳"), "weight"), (("焊接管", "衬套"), "unit"),
                            (("运费",), "freight"), (("纸箱",), "package"),
                            (("安装工费", "焊接工费", "焊接物料", "冲压工费", "包装工费"), "fixed")]:
            self.assertTrue(all(arm[name]["mode"] == mode for name in names))
        self.assertEqual(arm["纸箱"]["units_per_box"], "")
        self.assertEqual(arm["焊接管"]["material_attribute"], "")
        self.assertEqual([r["category"] for r in choices["rates"]], ["", "本体表面处理"])
        self.assertEqual(choices["cartons"][0]["category"], "外包装")

    def test_copy_uses_the_saved_group_even_if_the_name_could_suggest_another(self):
        for category, name in [("焊接组件", "球头支架"), ("衬套组件", "电泳"), ("成品总装", "安装工费")]:
            self.assertEqual(suggested_line_category({"category": category, "name": name}), category)
        self.assertEqual(suggested_line_category({"category": "", "name": "主板"}), "")


class CostingCategoriesWebTest(WebAppTestBase):
    def setUp(self):
        assert self.web is not None
        self.client = self.web.app.test_client()
        self.login()
        self.service = self.web.app.extensions["costing_service"]
        self.code = "LINE-" + uuid4().hex[:8].upper()
        page = self.client.get("/costs/new").get_data(as_text=True)
        token = re.findall(r'name="csrf_token" value="([^"]+)"', page)[0]
        self.headers = {"Accept": "application/json", "X-CSRF-Token": token}

    def post(self, path, items, **fields):
        return self.client.post(path, json={"code": self.code, "items": items, **fields}, headers=self.headers)

    def test_cannot_persist_unmatched_categories_even_when_skipping_browser_validation(self):
        item = {"amount": "12", "name": "手填项目"}
        for fields in ({}, {"category": ""}, {"category": "韩姐组件"}, {"category": "包装"}, {"category": 2}):
            response = self.post("/costs/new", [{**item, **fields}])
            self.assertEqual(response.status_code, 422, fields)
            self.assertEqual(response.get_json()["field"], "items.0.category")
        self.assertEqual(self.service.list(q=self.code)["total"], 0)
        response = self.post("/costs/new", [{**item, "category": "焊", "quote_role": "freight"}])
        self.assertEqual(response.status_code, 409)
        self.assertEqual(self.service.list(q=self.code)["total"], 0)
        response = self.post("/costs/new", [{**item, "category": "焊"}])
        self.assertEqual(response.status_code, 201)
        record = response.get_json()["record"]
        row, = record["items"]
        self.assertEqual(row["category"], "焊接组件")
        self.assertNotIn("quote_role", row)
        url = response.get_json()["url"]
        for items in [[{**row, "category": "韩姐组件"}], [row, item], [row, {**item, "id": "forged"}]]:
            self.assertEqual(self.post(url, items, version=1).status_code, 422)
        self.assertEqual(self.service.get(record["id"]), record)

    def test_combination_price_uses_fixed_categories_on_the_cost_list(self):
        lines = [{"category": term, "name": name, "amount": value} for term, name, value in (
            ("焊", "主板", "12"), ("衬", "大衬套", "3"), ("球", "球销", "5"),
        )]
        self.assertEqual(self.post("/costs/new", lines).status_code, 201)
        for stage, price in (("without_ball", "20.6300"), ("without_bushing", "23.3800")):
            page = self.client.get("/costs", query_string={"q": self.code, "stage": stage}).get_data(as_text=True)
            self.assertIn(f'<option value="{stage}" selected>', page)
            self.assertIn(f"{self.code} 组合含税价 {price}", page)

    def test_reorder_and_reclassification_preserve_line_identity_and_amounts(self):
        first = {"category": "焊接组件", "name": "主板", "amount": "12.345678"}
        second = {"category": "外包装", "name": "纸箱", "amount": "1"}
        old = self.post("/costs/new", [first, second]).get_json()["record"]
        url = "/costs/" + old["id"]
        first, second = old["items"]
        self.assertEqual(self.post(url, [first, first], version=1).status_code, 409)
        self.assertEqual(self.service.get(old["id"]), old)
        updated = self.post(url, [second, {**first, "category": "衬套组件"}], version=1).get_json()["record"]
        self.assertEqual(updated["items"][1]["category"], "衬套组件")
        self.assertEqual(updated["items"][1]["id"], first["id"])
        self.assertEqual(updated["net_cost"], old["net_cost"])
        self.assertEqual(updated["items"][1]["line_total"], first["line_total"])


class ComponentOwnershipTest(WebAppTestBase):
    def setUp(self):
        from app.modules.costing.category_service import CategoryService

        assert self.web is not None
        self.client = self.web.app.test_client()
        self.login()
        self.service = self.web.app.extensions["costing_service"]
        self.directory = CategoryService(self.service.db_path)
        self.headers = {"Accept": "application/json"}
        self.code = uuid4().hex[:10].upper()

    def page_data(self, url, attribute):
        page = self.client.get(url).get_data(as_text=True)
        return json.loads(unescape(re.findall(fr'data-{attribute}="([^"]+)"', page)[0]))

    def test_convert_one_existing_bushing_only_and_preserve_original_amounts_and_history(self):
        rows = [{"name": name, "category": category, "amount": "1.2345678"} for name, category in (
            ("内管-中球管", "焊接组件"), ("垫片", "球头"), ("球座", "球头"), ("防尘罩", "球头"),
            ("冲压焊接件", "焊接组件"), ("管件", "焊接组件"), ("焊接工费", "焊接组件"),
            ("电泳", "本体表面处理"), ("安装制造费", "成品总装"),
            ("内袋", "内包装"), ("纸箱", "外包装"), ("运费", "运费"), ("打包带", "外包装"),
        )]
        old = self.service.create({"code": self.code, "items": rows}, actor="test")
        other = self.service.create({"code": self.code + "-2", "items": rows}, actor="test")
        url = "/costs/" + old["id"]
        refs = self.page_data(url, "references")
        self.assertEqual(refs["bushing_convert_ids"], [row["id"] for row in old["items"][:9]])
        data = {"kind": "bushing", "version": 1, "id": old["id"], "code": old["code"]}
        preview = self.client.post("/costs/preview", json=data, headers=self.headers).get_json()["record"]
        self.assertEqual(self.service.get(old["id"]), old)
        result = self.client.post(url, json=data, headers=self.headers).get_json()["record"]
        self.assertEqual(result["items"], preview["items"])
        self.assertEqual(result["kind"], "bushing")
        self.assertTrue(all(row["category"] == "衬套组件" and "quote_role" not in row for row in result["items"][:9]))
        self.assertEqual(result["items"][9:], old["items"][9:])
        self.assertEqual(result["net_cost"], old["net_cost"])
        self.assertEqual(self.service.get(other["id"]), other)
        self.assertEqual(self.service.revisions(old["id"])[0]["before"]["items"], old["items"])
        self.assertEqual(self.service.list(kind="bushing", q=self.code)["total"], 1)

    def test_only_explicit_category_input_determines_matches(self):
        for kind in ("arm", "ball", "bushing"):
            rows = [{"name": label, "category": term, "amount": "1"} for label, term in (
                ("球座", "衬"), ("运费", "焊接工费"), ("主板", "电泳"), ("包装", "球座"), ("焊接管", "纸箱"))]
            sheet = self.service.create({"code": self.code + kind, "kind": kind, "items": rows}, actor="test")
            self.assertEqual([row["category"] for row in sheet["items"]],
                             ["衬套组件", "焊接组件", "本体表面处理", "球头组件", "外包装"])

    def test_standalone_component_costs_do_not_need_an_extra_body_coating(self):
        from app.modules.costing.quote_scenarios import Scope, scope_quote

        for kind, own in (("bushing", "衬套组件"), ("ball", "球头组件")):
            rows = [{"name": term, "category": own, "amount": "2"}
                    for term in ("焊接工费", "电泳", "管件", "冲压焊接件", "球座")]
            rows.extend({"name": term, "category": term, "amount": "2"} for term in ("内袋", "纸箱", "成品运费"))
            record = self.service.create({"code": self.code + kind, "kind": kind, "items": rows}, actor="test")
            self.assertEqual([row["category"] for row in record["items"]], [own] * 5 + ["内包装", "外包装", "成品运费"])
            for ecoat in (False, True):
                quote = scope_quote(record, Scope(ecoat=ecoat), details=True)
                self.assertEqual(quote["net_cost"], "16")
                self.assertEqual(quote["problem"], "")
                self.assertNotIn("本体表面处理", quote["label"])
                quote = scope_quote(record, Scope("finished", ecoat, False, False, False), details=True)
                self.assertEqual(quote["net_cost"], "10")
            for stage in ("weld", "without_ball", "without_bushing"):
                self.assertIn("不适用", scope_quote(record, Scope(stage), details=True)["problem"])

    def test_custom_group_survives_prices_copy_rename_deactivation_and_deletion_checks(self):
        from app.modules.costing.domain import CostingConflict, CostingValidationError
        from app.modules.costing.quote_scenarios import Scope

        entry = self.directory.change("create", {"name": "胶芯支架", "keywords": "支架组、支撑座",
                                                  "group_key": "衬套组件"}, actor="test")
        lines = [{"category": term, "name": name, "amount": str(price)} for term, name, price in (
            ("焊", "焊接工费", 10), ("表面", "电泳", 2), ("支架组", "冲压件", 6), ("支架组", "焊接工费", 3),
            ("支架组", "电泳", 1), ("支架组", "球座", 4), ("球", "球座", 5), ("总装", "装配", 2))]
        old = self.service.create({"code": self.code, "items": lines}, actor="test")
        url = "/costs/" + old["id"]
        for row in old["items"][2:6]:
            self.assertEqual(row["category_id"], entry["id"])
            self.assertEqual(row["category_group"], "衬套组件")
        edit = {"id": entry["id"], "version": 1, "name": "衬套铁支架", "keywords": "支架组"}
        with self.assertRaises(CostingValidationError):
            self.directory.change("update", {**edit, "group_key": "球头组件"}, actor="test")
        updated = self.directory.change("update", edit, actor="test")
        self.assertEqual(self.service.get(old["id"]), old)
        for page in (url, "/costs/new?copy=" + old["id"]):
            self.assertEqual([row["category"] for row in self.page_data(page, "record")["items"][2:6]],
                             ["衬套铁支架"] * 4)
        for stage, expected in (("without_bushing", "17"), ("without_ball", "26"), ("weld", "10"), ("finished", "31")):
            quote = self.service.list(q=self.code, quote_scope=Scope(stage, False, False, False, False))["quotes"][self.code]
            self.assertEqual(quote["net_cost"], expected)
            if stage in ("finished", "without_ball"):
                self.assertIn("衬套铁支架", {row["role_label"] for row in quote["included_lines"]})
        disabled = self.directory.change("disable", {"id": entry["id"], "version": updated["version"]}, actor="test")
        self.assertNotIn("衬套铁支架", self.page_data(url, "references")["category_aliases"])
        items = self.page_data(url, "record")["items"]
        items[3]["amount"] = "3.5"
        response = self.client.post(url, json={"version": 1, "items": items}, headers=self.headers)
        self.assertEqual(response.status_code, 200)
        saved = response.get_json()["record"]
        self.assertEqual(saved["items"][3]["category_id"], entry["id"])
        self.assertEqual(saved["items"][3]["line_total"], "3.5")
        with self.assertRaises(CostingValidationError):
            self.service.create({"code": self.code + "X", "items": [lines[2]]}, actor="test")
        self.service.update(old["id"], {"items": [items[0]]}, expected_version=2, actor="test")
        with self.assertRaises(CostingConflict):
            self.directory.change("delete", {"id": entry["id"], "version": disabled["version"],
                                               "confirm_name": disabled["name"]}, actor="test")
