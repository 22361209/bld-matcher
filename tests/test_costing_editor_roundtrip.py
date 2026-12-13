"""Feed rendered editor state through the real JS serializer and back to the authenticated routes."""
from __future__ import annotations

from decimal import Decimal, ROUND_CEILING
from html import unescape
from itertools import product
import json
import re
import subprocess
from uuid import uuid4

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
        ]}, actor="qa", source="excel")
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
            for field in ("category", "category_id", "category_group", "quote_role", "line_total"):
                self.assertEqual(draft.get(field), row.get(field), field)
        self.assertEqual(self.service.revisions(body["id"])[0]["before"]["items"], prior["items"])
        return reopened

    def check_price(self, stage, indices, net, minimum, outer=False):
        from app.modules.costing.quote_scenarios import Scope

        scope = Scope(stage, False, False, outer, False)
        detail = self.service.list(q=self.code, quote_scope=scope)["quotes"][self.code]
        self.assertEqual(detail["problem"], "")
        self.assertEqual([line["index"] for line in detail["included_lines"]], indices)
        self.assertEqual((detail["net_cost"], detail["minimum_tax_price"]), (net, minimum))
        summary = self.service.list(q=self.code, quote_scope=scope, summary_only=True)["quotes"][self.code]
        self.assertEqual(summary["minimum_tax_price"], minimum)
        self.assertNotIn("included_lines", summary)


class EditorRoundTripTest(_EditorCase):
    def test_all_64_scopes_for_saved_builtin_and_renamed_custom_categories(self):
        from app.modules.costing.quote_scenarios import Scope

        # Expected membership is independent of the application's keyword matching and price helpers.
        rows = [
            ("焊接组件", "主板", "10.07"), ("衬套组件", "衬套冲压焊接件", "2.31"),
            ("衬套组件", "电泳", "0.17"), ("球头组件", "球头", "4.13"),
            ("球头组件", "装配工费", "0.19"), ("成品总装", "总装工费", "0.37"),
            ("本体表面处理", "喷塑", "0.81"), ("内包装", "内袋", "0.11"),
            ("外包装", "纸箱", "0.23"), ("成品运费", "发货", "0.48"),
            ("包装公共工费", "内外包装工费", "0.09"),
        ]
        bases = {"finished": [1, 2, 3, 4, 5, 6], "weld": [1], "without_ball": [1, 2, 3, 6],
                 "without_bushing": [1, 4, 5, 6]}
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
            for stage, flags in product(bases, product((False, True), repeat=4)):
                with self.subTest(custom=custom, stage=stage, options=flags):
                    indices = bases[stage] + [i for i, flag in enumerate(flags, start=7) if flag]
                    if flags[1] or flags[2]:
                        indices.append(11)
                    lines = [(i, rows[i-1][1], Decimal(rows[i-1][2])) for i in indices]
                    net = sum((line[2] for line in lines), Decimal(0))
                    minimum = (net * Decimal("1.375")).quantize(Decimal("0.01"), rounding=ROUND_CEILING)
                    scope = Scope(stage, *flags)
                    detail = self.service.list(q=code, quote_scope=scope)["quotes"][code]
                    self.assertEqual(detail["problem"], "")
                    self.assertEqual([(r["index"], r["name"], Decimal(r["line_total"])) for r in detail["included_lines"]],
                                     lines)
                    self.assertEqual((Decimal(detail["net_cost"]), Decimal(detail["minimum_tax_price"])), (net, minimum))
                    public = self.service.list(q=code, quote_scope=scope, summary_only=True)["quotes"][code]
                    self.assertEqual(public["minimum_tax_price"], detail["minimum_tax_price"])
                    self.assertNotIn("included_lines", public)
            self.assertEqual(self.service.get(original["id"]), saved)

    def test_clear_original_override_even_after_reselecting_the_same_category(self):
        url = self.create({"name": "支架", "category": "焊接组件", "amount": "2", "quote_role": "ecoat"})
        self.check_price("finished", [1], "10", "13.75")
        untouched = self.save(url, self.editor(url, 'items[1].remark="保留手工归类";'))
        self.assertEqual(untouched["items"][1]["quote_role"], "ecoat")
        body = self.editor(url, 'enter(1,"总装");enter(1,"焊");')
        saved = self.save(url, body)
        self.assertNotIn("quote_role", saved["items"][1])
        self.check_price("finished", [1, 2], "12", "16.5")

    def test_carton_reference_clears_previous_inner_role_without_changing_outer_category(self):
        url = self.create({"name": "旧箱", "category": "外包装", "quote_role": "inner", "mode": "package",
                           "quantity": "2", "unit_price": "4", "length": "20", "width": "20", "height": "15",
                           "strap_rate": "0"})
        self.check_price("finished", [1, 3], "11", "15.13", outer=True)
        body = self.editor(url, """
applyCostReference(items[1],{category:"外包装",name:"30×20×10",unit_price:"4",length:"30",width:"20",height:"10"},
                   ()=>true,false,choices);
""")
        saved = self.save(url, body)
        self.assertNotIn("quote_role", saved["items"][1])
        self.check_price("finished", [1, 2, 3], "13", "17.88", outer=True)

    def test_disabled_standard_category_cannot_silently_discard_a_manual_selection(self):
        url = self.create({"name": "支架", "category": "成品总装", "amount": "2"})
        original = self.admin.change("disable", {"id": "成品总装", "version": 1}, actor="qa")
        try:
            body = self.editor(url)
            body["items"][1]["quote_role"] = "weld"
            for path in ("/costs/preview", url):
                self.post(path, body, 422)
            self.assertEqual(self.service.get(body["id"])["version"], 1)
            valid = self.editor(url, """
if (choices.canEditRole(items[1])) throw Error("A fixed pricing group exposed a manual override");
items[1].amount="3";
""")
            saved = self.save(url, valid)
            self.assertEqual(saved["items"][1]["category"], "成品总装")
            self.check_price("weld", [1], "10", "13.75")
        finally:
            self.admin.change("enable", original, actor="qa")

    def test_disabled_category_cannot_enter_a_new_mirror_or_a_newly_linked_peer_row(self):
        from app.modules.costing.domain import CostingValidationError
        from app.modules.costing.pair_catalog import CostingPairCatalog

        entry = self.admin.change("create", {"name": "模压工时", "group_key": "衬套组件"}, actor="qa")
        original = self.service.create({"code": "K8156LA", "items": [
            {"category": entry["name"], "name": "工时", "amount": "2"},
            {"category": "焊接组件", "name": "主板", "amount": "10"},
        ]}, actor="qa")
        self.admin.change("disable", entry, actor="qa")
        pairs = CostingPairCatalog(self.service)
        selection = {"id": original["id"], "version": 1}
        with self.assertRaisesRegex(CostingValidationError, "停用"):
            pairs.mirror_selected([selection], actor="qa")
        self.assertEqual(self.service.get(original["id"]), original)
        self.assertEqual(self.service.list(q="K8156RA")["total"], 0)
        fee, board = original["items"]
        selection["rows"] = [{"id": fee["id"], "pair_kind": "local"}, {"id": board["id"], "pair_kind": "shared"}]
        self.assertEqual(pairs.mirror_selected([selection], actor="qa"), 1)
        left = self.service.get(original["id"])
        right = self.service.get(left["pair"]["peer_id"])
        self.assertEqual(right["net_cost"], "10")
        left["items"][0]["pair_kind"] = "shared"
        with self.assertRaisesRegex(CostingValidationError, "停用"):
            self.service.update(left["id"], {"items": left["items"], "peer_version": right["version"]},
                                actor="qa", expected_version=left["version"])
        self.assertEqual(self.service.get(right["id"]), right)
        self.assertEqual(self.service.get(left["id"])["items"][0]["pair_kind"], "local")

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
        from app.modules.costing.repository import initialize_costing_database
        from app.modules.costing.service import CostingService
        from app.modules.costing.transfer_service import CostingTransferService

        local = self.admin.change("create", {"name": "支架工序", "group_key": "球头组件"}, actor="qa")
        path = self.root / "source.sqlite3"
        initialize_costing_database(path)
        remote = uuid4().hex
        record = CostingService(path).create({"code": self.code, "items": [
            {"category": "焊接组件", "name": "主板", "amount": "10"},
            {"category": "球头组件", "name": "球头", "amount": "5"},
            {"category": "支架工序", "name": "支架", "amount": "3", "category_id": remote, "category_group": "衬套组件"},
        ]}, actor="qa", source="excel")
        transfer = CostingTransferService(self.service.db_path)
        snapshot = CostingTransferService(path).export_snapshot()
        self.assertEqual(snapshot["format_version"], 5)
        transfer.apply(snapshot, actor="qa", expected_digest=snapshot["digest"])
        url = "/costs/" + record["id"]
        body = self.editor(url, """
items.push({...blankCostItem(),category:choices.next(items[2]),name:"焊接工费",amount:"2"});
""")
        raw = {**body, "items": [*body["items"][:3], {"category": "焊接工费", "name": "焊接工费", "amount": "2"}]}
        server = self.post("/costs/preview", raw)["record"]
        self.assertEqual(server["items"][3]["category"], "衬套组件")
        self.assertNotEqual(body["items"][3].get("category_key"), local["id"])
        saved = self.save(url, body)
        self.assertEqual(saved["items"][2]["category_id"], remote)
        self.assertEqual(saved["items"][3]["category"], "衬套组件")
        self.check_price("without_bushing", [1, 2], "15", "20.63")
        self.check_price("without_ball", [1, 3, 4], "15", "20.63")
        self.check_price("weld", [1], "10", "13.75")
        self.check_price("finished", [1, 2, 3, 4], "20", "27.5")
