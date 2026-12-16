"""Feed rendered editor state through the real JS serializer and back to the authenticated routes."""
from __future__ import annotations

from html import unescape
import json
import re
import subprocess
from uuid import uuid4

from app.modules.costing.line_categories import group_of
from tests.web_app_test_base import PROJECT_ROOT, WebAppTestBase


_EDITOR = """
import fs from "node:fs";
import {createLineCategories} from "./static/pages/costing_line_category.js";
import {editableCostPayload,applyCostReference,blankCostItem} from "./static/pages/costing_edit.js";
const [record,refs]=JSON.parse(fs.readFileSync(0,"utf8"));
const items=record.items, choices=createLineCategories(refs,items,()=>record.kind);
const enter=(index,value)=>{
  choices.input(items[index],value);
  if (!choices.commit({dataset:{itemIndex:String(index)},value,removeAttribute(){},setAttribute(){}}))
    throw Error("Unresolved category "+value);
};
"""


class _EditorCase(WebAppTestBase):
    def setUp(self):
        from app.modules.costing.category_service import CategoryService

        assert self.web is not None
        self.client = self.web.app.test_client()
        self.login()
        self.service = self.web.app.extensions["costing_service"]
        self.admin = CategoryService(self.service.db_path)
        self.code = "QA-" + uuid4().hex[:10].upper()

    def create(self, row):
        record = self.service.create({"code": self.code, "items": [
            {"category": "焊接组件", "name": "主板", "amount": "10"}, row,
            {"category": "外包装", "name": "外箱", "amount": "1"},
        ]}, actor="qa")
        return "/costs/" + record["id"]

    def editor(self, url, actions=""):
        page = self.client.get(url)
        self.assertEqual(page.status_code, 200)
        states = [json.loads(unescape(re.findall(fr'data-{name}="([^"]+)"', page.get_data(as_text=True))[0]))
                  for name in ("record", "references")]
        script = _EDITOR + actions + "\nconsole.log(JSON.stringify(editableCostPayload(record,{},choices)));"
        result = subprocess.run(["node", "--input-type=module", "-e", script], cwd=PROJECT_ROOT, timeout=15,
                                text=True, capture_output=True, input=json.dumps(states))
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def post(self, url, body, expected=200):
        result = self.client.post(url, json=body, headers={"Accept": "application/json"})
        self.assertEqual(result.status_code, expected, result.get_json())
        return result.get_json()

    def save(self, url, body):
        prior = self.service.get(body["id"])
        preview = self.post("/costs/preview", body)["record"]
        self.assertEqual(self.service.get(body["id"]), prior)
        saved = self.post(url, body)["record"]
        reopened = self.service.get(body["id"])
        self.assertEqual(saved, reopened)
        for field in ("net_cost", "minimum_tax_price"):
            self.assertEqual(preview[field], reopened[field])
        for draft, row in zip(preview["items"], reopened["items"], strict=True):
            for field in ("category", "category_id", "category_group", "spec", "product_code",
                          "units_per_box", "quantity", "line_total"):
                self.assertEqual(draft.get(field), row.get(field), field)
        self.assertEqual(self.service.revisions(body["id"])[0]["before"]["items"], prior["items"])
        return reopened

    def check_price(self, net, minimum, manufacturing, *, code=None, service=None):
        from app.modules.costing.cost_basis import manufacturing_cost

        code = code or self.code
        service = service or self.service

        def listed(summary_only):
            records = service.list(q=code, summary_only=summary_only)["records"]
            record, = [entry for entry in records if entry["code"] == code]
            self.assertEqual((record["net_cost"], record["minimum_tax_price"]), (net, minimum))
            return record

        detail = listed(False)
        summary = listed(True)
        self.assertEqual(summary["status"], detail["status"])
        self.assertNotIn("items", summary)
        self.assertEqual(manufacturing_cost(detail), manufacturing)
        return detail


class EditorRoundTripTest(_EditorCase):
    def test_carton_reference_preview_save_and_component_lookup(self):
        from unittest.mock import patch
        from tests.costing_examples import check_sample

        box = dict(name="纸箱", category="外包装", mode="package", product_code="BOX-AUDIT", spec="20×10×10",
                   length="20", width="10", height="10", unit_price="9", units_per_box="2", strap_rate="0.5")
        child = self.service.create(dict(code=self.code, kind="ball", items=[
            dict(name="本体", category="球头组件", amount="10"), box]), actor="qa")
        url = "/costs/" + child["id"]
        options = [dict(code=box["product_code"], name=spec, unit_price="10") for spec in (box["spec"], "30×15×12")]
        with patch.object(self.service, "references", return_value={"cartons": options}):
            same = self.save(url, self.editor(url, "applyCostReference(items[1],refs.cartons[0],()=>true);"))
            self.check_price("15.65", "21.52", "10")
            changed = self.save(url, self.editor(url, "applyCostReference(items[1],refs.cartons[1],()=>true);"))
        self.assertEqual([same["items"][1][k] for k in ("length", "width", "height")], ["20", "10", "10"])
        row = changed["items"][1]
        self.assertEqual([row[k] for k in ("length", "width", "height", "strap_rate")], [None, None, None, "0.5"])
        self.assertEqual(row["spec"], "30×15×12")
        self.check_price("15", "20.63", "10")
        candidate, = self.service.lookup_prices(self.code)
        self.assertEqual(candidate["unit_price"], "10")
        check_sample(self, "本体10纸箱10装2同箱保留尺寸及换箱缺尺寸", same["items"][1]["line_total"],
                     same["minimum_tax_price"], row["line_total"], changed["minimum_tax_price"])

    def test_restoring_fixed_fee_honors_an_explicit_amount_equal_to_the_estimate(self):
        url = self.create({"category": "焊接组件", "name": "焊接工费", "amount": "2"})
        mode = 'import {changeCostMode} from "./static/pages/costing_part_picker.js";'
        self.save(url, self.editor(url, mode + 'changeCostMode(items[1],"estimate");items[1].amount="8";'))
        saved = self.save(url, self.editor(url, mode + 'changeCostMode(items[1],"fixed");items[1].amount="8";'))
        self.assertEqual(saved["items"][1]["line_total"], "8")
        self.assertEqual(saved["net_cost"], "19")

    def test_names_do_not_choose_or_change_the_category(self):
        child = self.service.create({"code": self.code, "kind": "bushing", "name": "大衬套",
                                     "scrap_credit_override": "0.5", "items": [
            {"category": "衬套组件", "name": "内管", "amount": "10"},
        ]}, actor="qa")
        url = "/costs/" + child["id"]
        actions = """
items.push({...blankCostItem(),name:"装箱费",amount:"2"}, {...blankCostItem(),name:"运费",amount:"1"});
"""
        draft = self.editor(url, actions)
        self.assertEqual(draft["items"][1]["category"], "")
        self.post(url, draft, 422)
        self.assertEqual(self.service.get(child["id"]), child)
        saved = self.save(url, self.editor(url, actions + 'enter(1,"公共");enter(2,"运");items[1].name="球座";'))
        self.assertEqual([row["category"] for row in saved["items"]], ["衬套组件", "包装公共工费", "成品运费"])
        self.assertEqual(saved["net_cost"], "12.5")
        self.assertEqual(self.client.get(url, headers={"Accept": "application/json"}).get_json()["manufacturing_cost"], "9.5")

    def test_manufacturing_lookup_keeps_only_confirmed_scrap_and_parent_does_not_deduct_twice(self):
        from app.database import connect
        from app.modules.costing.cost_refresh import CostRefreshService
        from app.modules.costing.service import CostingService
        from app.modules.costing.transfer_service import CostingTransferService

        path = self.root / (self.code + "-scrap.sqlite3")
        connect(path).close()
        self.service = CostingService(path)
        old = self.service.create({"code": self.code, "kind": "bushing", "name": "衬套", "scrap_credit_override": "2",
                                   "items": [
            {"category": "衬套组件", "name": "内管", "amount": "9.76"},
            {"category": "成品运费", "name": "成品运费", "mode": "freight", "weight": "2.19", "unit_price": "1"},
        ]}, actor="qa")
        self.assertEqual((old["scrap_credit"], old["net_cost"]), ("2", "9.95"))
        candidate, = self.service.lookup_prices(self.code)
        self.assertEqual(candidate["unit_price"], "7.76")
        self.check_price("9.95", "13.69", "7.76")
        parent = self.service.create({"code": "ARM-" + self.code, "scrap_mode": "auto", "items": [
            {"name": "衬套", "category": "衬套组件", "mode": "unit", "quantity": "2", "product_code": self.code,
             "picked_price_fraction": candidate.get("unit_price_fraction"),
             "cost_source": candidate["cost_source"], "unit_price": candidate["unit_price"]},
        ]}, actor="qa")
        self.assertEqual((parent["net_cost"], parent["scrap_credit"]), ("15.52", "0"))
        refresh = CostRefreshService(self.service)
        for args in ({"record_id": parent["id"], "version": parent["version"]}, {}):
            plan = refresh.preview(**args)
            self.assertEqual((plan["blocked"], plan["updated_rows"]), ([], 0))
            refresh.confirm(plan["token"], actor="qa", **args)
        self.assertEqual(self.service.get(old["id"]), old)
        self.assertEqual(self.service.get(parent["id"]), parent)
        exported = CostingTransferService(self.service.db_path).export_snapshot()
        self.assertEqual(next(r for r in exported["records"] if r["id"] == old["id"])["scrap_credit"], "2")

    def test_packaging_and_explicit_free_freight_do_not_inflate_component_lookup(self):
        for kind, group, name in (("ball", "球头", "球销"), ("bushing", "衬套", "内管")):
            child = self.service.create({"code": self.code + "-" + kind.upper(), "kind": kind, "name": group,
                                         "scrap_credit_override": "0.5", "items": [
                {"category": group + "组件", "name": name, "amount": "10"},
                {"category": "包装公共工费", "name": "打包工费", "amount": "2"},
                {"category": "内包装", "name": "袋子", "amount": "1"},
                {"category": "成品运费", "name": group + "运费", "amount": "0"},
            ]}, actor="qa")
            self.assertEqual(child["net_cost"], "12.5")
            candidate, = self.service.lookup_prices(child["code"])
            self.assertEqual(candidate["unit_price"], "9.5")
            self.assertEqual(candidate["cost_source"]["id"], child["id"])
            copy = self.editor("/costs/new?copy=" + child["id"])
            self.assertNotIn("approved_cost", copy)
            self.assertEqual([row.get("category_key") for row in copy["items"]],
                             [group + "组件", "包装公共工费", "内包装", "成品运费"])

    def test_component_source_has_a_default_group_for_empty_rows(self):
        child = self.service.create({"code": self.code + "-B", "kind": "bushing", "name": "大衬套",
                                     "items": [{"category": "衬套组件", "name": "内管", "amount": "4"}]}, actor="qa")
        arm = self.service.create({"code": self.code, "items": [
            {"category": "焊接组件", "name": "主板", "amount": "10"},
            {"category": "衬套组件", "name": "小衬套", "amount": "2"},
            {"category": "球头组件", "name": "球头", "amount": "5"},
        ]}, actor="qa")
        url = "/costs/" + arm["id"]
        part, = self.service.lookup_prices(child["code"])
        choose = """
import {applyCostPart} from "./static/pages/costing_part_picker.js";
const item=blankCostItem();
items.splice(1,0,item);
const pick=()=>applyCostPart(item, PART, {categoryGroup:choices.itemGroup(item), matchCategory:name=>choices.match(name,item),
  defaultCategory:choices.defaultName, onPicked:choices.partSelected, confirmReplace:()=>true});
""".replace("PART", json.dumps(part))
        explicit = self.editor(url, choose + 'enter(1,"总装");pick();')
        self.assertEqual(explicit["items"][1]["category_key"], "成品总装")
        saved = self.save(url, self.editor(url, choose + "pick();"))
        self.assertEqual(saved["items"][1]["category"], "衬套组件")
        self.assertEqual(saved["items"][1]["cost_source"], part["cost_source"])
        self.check_price("21", "28.88", "21")

    def test_copy_keeps_billed_weight_and_rejects_a_fee_linked_to_a_part(self):
        from app.modules.costing.domain import CostingValidationError
        from tests.test_costing_weight_sources import stamp

        source = stamp()
        tube = {**source, "kind": "tube", "pieces": None, "net_weight": None, "scrap_weight": None}
        part = {"category": "焊接组件", "name": "主板", "mode": "weight", "weight": "2.19", "product_code": "A1000",
                "weight_source": source, "unit_price": "4"}
        fees = [
            {"category": "本体表面处理", "name": "电泳", "mode": "weight", "weight": "2.19", "unit_price": "1"},
            {"category": "成品运费", "name": "成品运费", "mode": "freight", "weight": "2.19", "unit_price": "2"},
        ]
        for fee, ref in zip(fees, (source, tube), strict=True):
            with self.assertRaises(CostingValidationError):
                self.service.create({"code": self.code, "items": [part, {**fee, "product_code": "A1000",
                                    "weight_source": ref}]}, actor="qa")
        original = self.service.create({"code": self.code, "items": [part, *fees]}, actor="qa")
        self.assertEqual((original["scrap_credit"], original["net_cost"]), ("1", "14.33"))
        body = self.editor("/costs/new?copy=" + original["id"], f'record.code="COPY-{self.code}";')
        self.assertTrue(body["items"][0]["weight_choice"])
        for row in body["items"][1:]:
            self.assertFalse(row.get("weight_choice"))
            self.assertFalse(row.get("scrap_expected"))
            self.assertNotIn("auto_grade_price", row)
        preview = self.post("/costs/preview", body)["record"]
        saved = self.post("/costs/new", body, 201)["record"]
        for record in (preview, saved):
            self.assertEqual([item["weight"] for item in record["items"]], ["2.19"] * 3)
            self.assertEqual([item["line_total"] for item in record["items"]], ["8.76", "2.19", "4.38"])
            self.assertEqual([item["weight_source"] for item in record["items"]], [source, None, None])
            self.assertEqual((record["scrap_credit"], record["net_cost"]), ("1", "14.33"))
        self.assertEqual(self.service.get(original["id"]), original)

    def test_fee_without_a_confirmed_source_never_counts_as_pending_scrap(self):
        original = self.service.create({"code": self.code, "scrap_mode": "auto", "items": [
            {"category": "焊接组件", "name": "主板", "amount": "10"},
            {"category": "本体表面处理", "name": "电泳", "mode": "weight", "weight": "2.19", "unit_price": "1",
             "scrap_expected": True, "scrap_total_weight": None},
        ]}, actor="qa")
        self.assertTrue(original["scrap_complete"])
        body = self.editor("/costs/new?copy=" + original["id"], f'record.code="COPY-{self.code}";')
        self.assertFalse(body["items"][1]["scrap_expected"])
        saved = self.post("/costs/new", body, 201)["record"]
        self.assertTrue(saved["scrap_complete"])
        self.assertEqual(saved["net_cost"], "12.19")
        self.assertEqual(self.service.get(original["id"]), original)

    def test_full_cost_and_manufacturing_keep_builtin_and_renamed_category_groups(self):
        rows = [
            ("焊接组件", "主板", "10.07"), ("衬套组件", "衬套冲压焊接件", "2.31"),
            ("衬套组件", "电泳", "0.17"), ("球头组件", "球头", "4.13"),
            ("球头组件", "装配工费", "0.19"), ("成品总装", "总装工费", "0.37"),
            ("本体表面处理", "喷塑", "0.81"), ("内包装", "内袋", "0.11"),
            ("外包装", "纸箱", "0.23"), ("成品运费", "发货", "0.48"),
            ("包装公共工费", "内外包装工费", "0.09"),
        ]
        for custom in (False, True):
            entries = {}
            if custom:
                for group in dict.fromkeys(row[0] for row in rows):
                    entries[group] = self.admin.change("create", {"name": "专项" + group, "group_key": group}, actor="qa")
            code = self.code + ("-CUSTOM" if custom else "-BUILTIN")
            original = self.service.create({"code": code, "items": [
                {"category": entries[group]["name"] if custom else group, "name": name, "amount": amount}
                for group, name, amount in rows
            ]}, actor="qa")
            for entry in entries.values():
                self.admin.change("update", {**entry, "name": "新版" + entry["name"], "keywords": ""}, actor="qa")
            url = "/costs/" + original["id"]
            saved = self.save(url, self.editor(url, 'items[0].remark="保留成本";'))
            listed = self.check_price("18.96", "26.07", "18.05", code=code)
            self.assertEqual([(group_of(row), row["name"], row["line_total"]) for row in listed["items"]], rows)
            self.assertEqual([row.get("category_id", row["category"]) for row in saved["items"]],
                             [entries[group]["id"] if custom else group for group, _, _ in rows])
            self.assertEqual(self.service.get(original["id"]), saved)

    def test_removed_quote_override_is_rejected_even_after_reselecting_the_same_category(self):
        url = self.create({"name": "支架", "category": "焊接组件", "amount": "2"})
        body = self.editor(url, 'enter(1,"总装");enter(1,"焊");')
        self.assertNotIn("quote_role", body["items"][1])
        body["items"][1]["quote_role"] = "ecoat"
        for path in ("/costs/preview", url):
            self.post(path, body, 409)
        self.assertEqual(self.service.get(body["id"])["version"], 1)
        del body["items"][1]["quote_role"]
        saved = self.save(url, body)
        self.assertNotIn("quote_role", saved["items"][1])
        self.check_price("13", "17.88", "12")

    def test_carton_reference_preserves_box_count_and_saves_its_code_and_specification(self):
        url = self.create({"name": "旧箱", "category": "外包装", "mode": "package", "units_per_box": "2",
                           "product_code": "BOX-A", "spec": "20×20×15", "unit_price": "4",
                           "length": "20", "width": "20", "height": "15", "strap_rate": "0"})
        self.check_price("13", "17.88", "10")
        body = self.editor(url, """
applyCostReference(items[1],{code:"BOX-B",category:"外包装",name:"30×20×10",unit_price:"6",
                             length:"30",width:"20",height:"10"},()=>true,false,choices);
""")
        row = body["items"][1]
        self.assertEqual((row["product_code"], row["spec"], row["units_per_box"]), ("BOX-B", "30×20×10", "2"))
        self.assertNotIn("quantity", row)
        invalid = {**body, "items": [body["items"][0], dict(row, quantity="2"), body["items"][2]]}
        for path in ("/costs/preview", url):
            self.post(path, invalid, 422)
        self.assertEqual(self.service.get(body["id"])["version"], 1)
        saved = self.save(url, body)["items"][1]
        self.assertEqual((saved["product_code"], saved["spec"], saved["units_per_box"]), ("BOX-B", "30×20×10", "2"))
        self.assertIsNone(saved.get("quantity"))
        self.assertEqual(saved["line_total"], "3")
        self.check_price("14", "19.25", "10")

    def test_disabled_standard_category_cannot_silently_discard_a_manual_selection(self):
        url = self.create({"name": "支架", "category": "成品总装", "amount": "2"})
        original = self.admin.change("disable", {"id": "成品总装", "version": 1}, actor="qa")
        try:
            body = self.editor(url)
            body["items"][1]["quote_role"] = "weld"
            for path in ("/costs/preview", url):
                self.post(path, body, 409)
            self.assertEqual(self.service.get(body["id"])["version"], 1)
            valid = self.editor(url, """
items[1].amount="3";
""")
            saved = self.save(url, valid)
            self.assertEqual(saved["items"][1]["category"], "成品总装")
            self.check_price("14", "19.25", "13")
        finally:
            self.admin.change("enable", original, actor="qa")

    def pick_parts(self, url, name, actions=""):
        code = self.code + "-PART"
        self.post("/costs/parts", {"name": name, "code": code}, 201)
        candidate, = self.service.lookup_prices(code)
        return self.editor(url, """
import {applyCostPart} from "./static/pages/costing_part_picker.js";
const part = PART;
for (const item of items) {
  applyCostPart(item, part, {categoryGroup:choices.itemGroup(item), matchCategory:name=>choices.match(name,item),
    defaultCategory:choices.defaultName, onPicked:choices.partSelected, confirmReplace:()=>true});
  item.unit_price="2.3";
}
""".replace("PART", json.dumps(candidate)) + actions)

    def test_part_selection_keeps_explicit_packaging_and_component(self):
        group = self.admin.change("create", {"name": "专用球座" + self.code, "group_key": "球头组件"}, actor="qa")
        original = self.service.create({"code": self.code, "items": [
            {"category": category, "name": name, "amount": "1"}
            for category, name in (("内包装", "PE袋"), ("内包装", "内袋"), ("外包装", "大箱"), ("成品运费", "配送费"))
        ]}, actor="qa")
        url = "/costs/" + original["id"]
        saved = self.save(url, self.pick_parts(url, "球座", f'enter(3,"{group["name"]}");'))
        for row in saved["items"]:
            self.assertEqual((row["name"], row["product_code"], row["quantity"]), ("球座", self.code + "-PART", "1"))
            self.assertEqual((row["cost_source"]["kind"], row["line_total"]), ("part", "2.3"))
            self.assertNotIn("quote_role", row)
        self.assertEqual([row["category"] for row in saved["items"]], ["内包装", "内包装", "外包装", group["name"]])
        self.assertEqual(saved["items"][-1]["category_id"], group["id"])
        self.assertEqual(saved["net_cost"], "9.2")
        self.check_price("9.2", "12.65", "2.3")

    def test_part_selection_preserves_custom_packaging_and_component_usage(self):
        packing, component = [
            self.admin.change("create", {"name": name + self.code, "group_key": key}, actor="qa")
            for name, key in (("箱材", "外包装"), ("专用胶芯", "衬套组件"))
        ]
        original = self.service.create({"code": self.code, "items": [
            {"category": packing["name"], "name": "纸箱", "amount": "2"},
            {"category": component["name"], "name": "内管", "mode": "unit", "quantity": "3", "unit_price": "1"},
        ]}, actor="qa")
        url = "/costs/" + original["id"]
        fee, kept = self.save(url, self.pick_parts(url, "球座"))["items"]
        self.assertEqual((fee["category"], fee["quantity"]), (packing["name"], "1"))
        self.assertEqual((fee["category_id"], fee["category_group"]), (packing["id"], "外包装"))
        self.assertEqual((kept["category_id"], kept["category_group"]), (component["id"], "衬套组件"))
        self.assertEqual((kept["name"], kept["quantity"], kept["line_total"]), ("球座", "3", "6.9"))

    def test_external_purchase_name_never_overrides_the_selected_category(self):
        original = self.service.create({"code": self.code, "items": [
            {"category": "外包装", "name": "大箱", "amount": "1"}
        ]}, actor="qa")
        url = "/costs/" + original["id"]
        body = self.pick_parts(url, "六角螺栓")
        saved = self.save(url, body)
        self.assertEqual(saved["items"][0]["category"], "外包装")
        changed = self.save(url, self.editor(url, 'items[0].name="球座";'))
        self.assertEqual(changed["items"][0]["category"], "外包装")
        self.assertEqual(changed["items"][0]["cost_source"], saved["items"][0]["cost_source"])
        self.assertEqual(changed["status"], "ready")
        self.assertEqual(changed["minimum_tax_price"], "3.17")
        self.check_price("2.3", "3.17", None)

    def test_new_preview_validates_the_same_category_identity_and_version_as_save(self):
        entry = self.admin.change("create", {"name": self.code, "group_key": "衬套组件"}, actor="qa")
        payload = {"code": self.code, "items": [{"category": self.code, "category_key": entry["id"],
                   "category_version": entry["version"], "name": "工费", "amount": "4"}]}
        row = self.post("/costs/preview", payload)["record"]["items"][0]
        self.assertEqual((row.get("category_id"), row.get("category_group")), (entry["id"], "衬套组件"))
        self.admin.change("disable", entry, actor="qa")
        for path in ("/costs/preview", "/costs/new"):
            self.post(path, payload, 409)
        self.assertEqual(self.service.list(q=self.code)["total"], 0)


class ImportedCategoryRoundTripTest(_EditorCase):
    def test_foreign_custom_category_cannot_inherit_local_homonym(self):
        from app.modules.costing.category_service import CategoryService
        from app.database import connect
        from app.modules.costing.service import CostingService
        from app.modules.costing.transfer_service import CostingTransferService

        local = self.admin.change("create", {"name": "支架工序", "group_key": "球头组件"}, actor="qa")
        path = self.root / "source.sqlite3"
        connect(path).close()
        remote = CategoryService(path).change("create", {"name": "支架工序", "group_key": "衬套组件"}, actor="qa")["id"]
        record = CostingService(path).create({"code": self.code, "items": [
            {"category": "焊接组件", "name": "主板", "amount": "10"},
            {"category": "球头组件", "name": "球头", "amount": "5"},
            {"category": "支架工序", "name": "支架", "amount": "3"},
        ]}, actor="qa")
        transfer = CostingTransferService(self.service.db_path)
        snapshot = CostingTransferService(path).export_snapshot()
        self.assertEqual(snapshot["format_version"], 8)
        transfer.apply(snapshot, actor="qa", expected_digest=snapshot["digest"])
        url = "/costs/" + record["id"]
        body = self.editor(url, """
items.push({...blankCostItem(),name:"焊接工费",amount:"2"});enter(3,"衬");
""")
        raw = {**body, "items": [*body["items"][:3], {"category": "焊接工费", "name": "焊接工费", "amount": "2"}]}
        server = self.post("/costs/preview", raw)["record"]
        self.assertEqual(server["items"][3]["category"], "焊接组件")
        self.assertNotEqual(body["items"][3].get("category_key"), local["id"])
        saved = self.save(url, body)
        self.assertEqual(saved["items"][2]["category_id"], remote)
        self.assertEqual(saved["items"][3]["category"], "衬套组件")
        self.assertEqual([group_of(row) for row in saved["items"]], ["焊接组件", "球头组件", "衬套组件", "衬套组件"])
        self.check_price("20", "27.5", "20")
