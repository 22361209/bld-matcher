"""Submit actual browser payloads against signed steel selections in an isolated app."""
import json
from unittest.mock import patch

from tests.costing_examples import check_sample
from tests.test_costing_editor_roundtrip import _EditorCase


class _StampEditorCase(_EditorCase):
    def setUp(self):
        from app.modules.costing.material_prices import MaterialPriceService
        from app.modules.materials.factory import get_material_service

        super().setUp()
        self.prices = MaterialPriceService(self.service)
        self.material = self.code.replace("4", "P") + "-PLATE"  # A code containing 440 selects SAPH440.
        self.materials = get_material_service()
        self.material_id = self.materials.save_item({
            "code": self.material, "model": self.code, "part": "主板", "material_grade": "SPHC",
            "spec_text": "2×300×1000", "pieces": "1", "net_weight": "3",
        }, actor="007")
        self.rate("5")

    def rate(self, price, grade="SPHC"):
        change = self.prices.request(grade, price)
        plan = self.prices.preview(change)
        if plan["changed"]:
            self.prices.apply(change, plan["digest"], actor="采购")

    def pick(self, *, category="焊接组件", after="", code=None):
        option, = self.client.get("/costs/weight-lookup", query_string={
            "code": code or self.material, "kind": "stamping",
        }).get_json()["candidates"]
        return self.editor("/costs/new", """
import {createWeightLookup} from "./static/pages/costing_weight_lookup.js";
const option = OPTION;
record.code = MODEL;
const item = {...blankCostItem(), mode:"weight", name:"主板", product_code:option.product_code};
items.push(item);
enter(0, CATEGORY);
const weights = createWeightLookup({items, categoryGroup:i=>choices.itemGroup(i),
  notify(){}, lookup:async()=>({candidates:[option]})});
await weights.resolve(item,true);
if (await weights.settle()) throw Error("unresolved stamp");
""".replace("OPTION", json.dumps(option)).replace("MODEL", json.dumps(self.code)).replace("CATEGORY", json.dumps(category)) + after)


class StampReviewTest(_StampEditorCase):
    def test_signed_stamping_with_only_gross_weight_uses_actual_credit_in_the_editor(self):
        code = self.material + "-GROSS"
        self.materials.save_item({"code": code, "model": self.code, "part": "主板", "material_grade": "SPHC",
                                  "spec_text": "2×300×1000", "pieces": "1"}, actor="007")
        draft = self.post("/costs/new", self.pick(code=code), 201)["record"]
        url = "/costs/" + draft["id"]
        self.assertEqual(draft["calculated_cost"], "23.55")
        self.assertIsNone(draft["scrap_credit"])
        self.check_price("23.55", "32.39", "23.55")
        for credit, net, minimum in (("2", "21.55", "29.64"), ("0", "23.55", "32.39"), ("", "23.55", "32.39")):
            body = self.editor(url, f'record.scrap_credit_override="{credit}";')
            saved = self.save(url, body)
            self.assertIsNone(saved["items"][0]["weight_source"]["net_weight"])
            self.assertIsNone(saved["theoretical_scrap"])
            self.assertEqual(saved["scrap_credit"], credit or None)
            self.check_price(net, minimum, net)

    def test_manual_stamp_review_survives_category_and_formula_round_trips(self):
        draft = self.pick()
        draft["items"].append({**draft["items"][0], "name": "副板"})
        lookup = """
import {createWeightLookup} from "./static/pages/costing_weight_lookup.js";
import {setManualUnitPrice} from "./static/pages/costing_line_pricing.js";
import {changeCostMode} from "./static/pages/costing_part_picker.js";
const item=items[0];
const weights=createWeightLookup({items, categoryGroup:choices.itemGroup, notify(){},
  lookup:async()=>({available:true,candidates:[]})});
"""
        category = 'enter(0,"本体表面处理");weights.reclassify(item);enter(0,"焊接组件");weights.reclassify(item);'
        formula = """
changeCostMode(item,"fixed");weights.clearMode(item);
changeCostMode(item,"weight");weights.changed(item,false);await weights.resolve(item);
"""
        manual = 'item.weight="4";weights.manual(item);setManualUnitPrice(item,"6");'
        for name, change in (("category", category), ("formula", formula)):
            with self.subTest(change=name):
                first = self.post("/costs/new", {**draft, "code": self.code + name}, 201)["record"]
                url = "/costs/" + first["id"]
                for visit in (1, 2):
                    body = self.editor(url, lookup + change + manual)
                    body["remark"] = f"复核 {visit}"
                    self.assertTrue(body["items"][0]["scrap_expected"])
                    self.assertIsNone(body["items"][0]["weight_choice"])
                    saved = self.save(url, body)
                    row, other = saved["items"]
                    self.assertIsNone(row["weight_source"])
                    self.assertEqual(row["grade_source"]["source_id"], first["items"][0]["weight_source"]["source_id"])
                    self.assertEqual(other, first["items"][1])
                    self.assertTrue(row["scrap_expected"])
                    self.assertFalse(saved["scrap_complete"])
                    self.assertEqual(saved["calculated_cost"], "47.55")
                    self.assertEqual((saved["status"], saved["scrap_credit"], saved["net_cost"], saved["minimum_tax_price"]),
                                     ("ready", None, "47.55", "65.39"))
                # Even a stale editor dropping both the flag and rate token cannot
                # turn the other row's known scrap into a whole-sheet deduction.
                park = 'changeCostMode(item,"estimate");weights.clearMode(item);item.amount="8";'
                for field, action in (("scrap_expected", ""), ("estimate_scrap_expected", park + category)):
                    stale = self.editor(url, lookup + action)
                    self.assertTrue(stale["items"][0][field])
                    stale["items"][0].update({field: False, "grade_choice": None})
                    for route in ("/costs/preview", url):
                        self.assertEqual(self.post(route, stale, 422)["field"], field)
                self.assertEqual(self.service.get(first["id"]), saved)


class SavedStampCategoryTest(_StampEditorCase):
    def test_disabled_renamed_group_keeps_stamp_identity_and_scrap(self):
        body = self.pick()
        first = self.post("/costs/new", body, 201)["record"]
        second = self.post("/costs/new", {**body, "code": self.code + "-2",
            "items": [*body["items"], {**body["items"][0], "name": "副板"}]}, 201)["record"]
        for action, version in (("update", 1), ("disable", 2)):
            response = self.client.post("/costs/categories", data={
                "action": action, "id": "焊接组件", "name": "支架用材", "version": version,
            })
            self.assertEqual(response.status_code, 303)
        self.assertEqual(self.service.get(first["id"]), first)
        self.materials.save_item({
            "id": self.material_id, "code": self.material, "model": self.code, "part": "主板",
            "material_grade": "SPHC", "spec_text": "2×400×1000", "pieces": "1", "net_weight": "4",
        }, actor="qa")
        option, = self.client.get("/costs/weight-lookup", query_string={
            "code": self.material, "kind": "stamping",
        }).get_json()["candidates"]
        lookup = """
import {createWeightLookup} from "./static/pages/costing_weight_lookup.js";
const weights = createWeightLookup({items, categoryGroup:choices.itemGroup,
  notify(){}, lookup:async()=>({candidates:[OPTION]})});
""".replace("OPTION", json.dumps(option))
        url = "/costs/" + first["id"]
        # An old editor could drop both the weight and the review flag while
        # retaining the same stamping identity. Reject the inconsistent source.
        stale = self.editor(url)
        stale["items"][0].update(weight_choice=None, scrap_expected=False)
        for endpoint in ("/costs/preview", url):
            self.assertEqual(self.post(endpoint, stale, 422)["field"], "scrap_expected")
        self.assertEqual(self.service.get(first["id"]), first)
        saved = self.save(url, self.editor(url, lookup + "await weights.refreshStamps();"))
        check_sample(self, "制造类别改名停用后重新取重", saved["scrap_credit"], saved["net_cost"], saved["minimum_tax_price"])
        row, = saved["items"]
        self.assertEqual((row["category"], row["weight"], row["weight_source"]["source_id"]),
                         ("焊接组件", "6.28", option["source_id"]))
        # Manually weighing one of two stampings invalidates the whole automatic credit.
        url = "/costs/" + second["id"]
        manual = self.save(url, self.editor(url, lookup + 'items[0].weight="4";weights.manual(items[0]);'))
        self.assertTrue(manual["items"][0]["scrap_expected"])
        self.assertFalse(manual["scrap_complete"])
        self.assertEqual(manual["items"][1], second["items"][1])
        self.assertEqual(manual["calculated_cost"], "43.55")
        self.assertEqual((manual["status"], manual["scrap_credit"], manual["net_cost"], manual["minimum_tax_price"]),
                         ("ready", None, "43.55", "59.89"))


class StampRateEditorTest(_StampEditorCase):
    def test_material_change_between_signed_selection_and_write_lock_requires_reselection(self):
        draft = self.pick()
        weights = self.web.app.extensions["costing_weights"]
        apply = weights.apply

        def change_material_after_selection(rows):
            apply(rows)
            self.materials.save_item({
                "id": self.material_id, "code": self.material, "model": self.code, "part": "主板",
                "material_grade": "SPHC", "spec_text": "2×400×1000", "pieces": "1", "net_weight": "4",
            }, actor="qa")

        with patch.object(weights, "apply", side_effect=change_material_after_selection):
            response = self.client.post("/costs/new", json=draft, headers={"Accept": "application/json"})
        self.assertEqual(response.status_code, 409, response.get_json())
        self.assertIn("重新按编码取重", response.get_json()["error"])
        self.assertEqual(self.service.list(q=self.code)["records"], [])
        current = self.post("/costs/new", self.pick(), 201)["record"]
        self.assertEqual((current["version"], current["net_cost"]), (1, "27.84"))

    def test_grade_prices_and_scrap_use_the_resolved_group_before_first_save(self):
        from app.modules.costing.transfer_service import CostingTransferService

        custom = self.admin.change("create", {"name": "冲压材料费", "group_key": "焊接组件"}, actor="qa")
        for entry in (custom, {"id": "焊接组件", "version": 1}):
            if entry is not custom:
                entry = self.admin.change("update", {**entry, "name": "板材采购费"}, actor="qa")
            body = self.pick(category=entry["name"])
            body["code"] += "-CUSTOM" if entry is custom else "-DEFAULT"
            self.assertTrue(body["items"][0]["scrap_expected"])
            preview = self.post("/costs/preview", body)["record"]
            saved = self.post("/costs/new", body, 201)["record"]
            self.admin.change("update", {**entry, "name": entry["name"] + "组" if entry is custom else "焊接组件",
                                         "keywords": ""}, actor="qa")
            url = "/costs/" + saved["id"]
            noted = self.save(url, self.editor(url, 'record.remark="复核";'))
            for current in (preview, saved, noted):
                self.assertEqual((current["calculated_cost"], current["scrap_credit"], current["net_cost"]),
                                 ("23.55", "2.42", "21.13"))
                self.assertEqual(current["items"][0]["scrap_total_weight"], "1.71")
            CostingTransferService(self.service.db_path).export_snapshot()

    def test_finishing_and_consumables_are_never_repriced_as_stamped_material(self):
        from app.modules.costing.cost_refresh import CostRefreshService

        body = self.pick(after="""
for (const name of ["主板酸洗", "主板焊接材料"]) {
  const fee = {...blankCostItem(), name, mode:"weight", product_code:option.product_code, weight:"0.2", unit_price:"12"};
  items.push(fee);
  enter(items.length-1, "焊接组件");
  weights.changed(fee);
}
await weights.refreshStamps();
""")
        for fee in body["items"][1:]:
            self.assertFalse(fee.get("weight_choice"))
            self.assertEqual(fee["weight"], "0.2")
        first = self.post("/costs/new", body, 201)["record"]
        self.rate("9")
        refresh = CostRefreshService(self.service)
        preview = refresh.preview(record_id=first["id"], version=1)
        self.assertEqual(preview["updated_rows"], 1)
        refresh.confirm(preview["token"], record_id=first["id"], version=1, actor="qa")
        saved = self.service.get(first["id"])
        self.assertEqual(saved["items"][1:], first["items"][1:])
        for fee in saved["items"][1:]:
            self.assertFalse(fee["scrap_expected"])
            self.assertEqual(fee["line_total"], "2.4")
        self.assertEqual((first["net_cost"], saved["net_cost"]), ("25.93", "44.77"))

    def test_stale_automatic_grade_cannot_be_quoted_before_save(self):
        pending = self.pick()
        manual = self.pick(after="""
import {setManualUnitPrice} from "./static/pages/costing_line_pricing.js";
item.weight="0.2";weights.manual(item);setManualUnitPrice(item,"0");
""")
        manual["code"] += "-MANUAL"
        preview = self.post("/costs/preview", pending)["record"]
        self.assertEqual((preview["net_cost"], preview["minimum_tax_price"]), ("21.13", "29.06"))
        self.rate("9")
        self.post("/costs/preview", pending, 409)
        self.post("/costs/new", pending, 409)
        self.assertEqual(self.service.list(q=self.code)["total"], 0)
        for route, status in (("/costs/preview", 200), ("/costs/new", 201)):
            result = self.post(route, manual, status)["record"]
            self.assertEqual((result["calculated_cost"], result["net_cost"], result["minimum_tax_price"]), ("0", "0", "0"))
        fresh = self.pick()
        for route, status in (("/costs/preview", 200), ("/costs/new", 201)):
            result = self.post(route, fresh, status)["record"]
            self.assertEqual((result["net_cost"], result["minimum_tax_price"]), ("39.97", "54.96"))

    def test_refilling_same_saved_price_requires_a_fresh_price_even_when_quantity_changes(self):
        saved = self.post("/costs/new", self.pick(), 201)["record"]
        url = "/costs/" + saved["id"]

        def reselect():
            option, = self.client.get("/costs/weight-lookup", query_string={
                "code": self.material, "kind": "stamping",
            }).get_json()["candidates"]
            return self.editor(url, """
import {createWeightLookup} from "./static/pages/costing_weight_lookup.js";
import {setManualUnitPrice} from "./static/pages/costing_line_pricing.js";
const weights = createWeightLookup({items, categoryGroup:i=>choices.itemGroup(i),
  notify(){}, lookup:async()=>({candidates:[OPTION]})});
setManualUnitPrice(items[0],"");
items[0].quantity="2";
await weights.resolve(items[0], true);
""".replace("OPTION", json.dumps(option)))

        pending = reselect()
        self.assertEqual(pending["items"][0]["grade_price_action"], "selected")
        self.rate("9")
        for route in ("/costs/preview", url):
            self.post(route, pending, 409)
        self.assertEqual(self.service.get(saved["id"]), saved)
        self.assertEqual(len(self.service.revisions(saved["id"])), 1)
        fresh = self.save(url, reselect())
        self.assertEqual((fresh["net_cost"], fresh["minimum_tax_price"]), ("78.94", "108.55"))

    def test_manual_weight_retains_the_rate_source_and_its_concurrency_check(self):
        from app.modules.costing.transfer_service import CostingTransferService

        actions = 'item.weight="0.2";item.quantity="2";weights.manual(item);'
        old = self.pick(after=actions)
        old["code"] += "-SAVED"
        first = self.post("/costs/new", old, 201)["record"]
        self.assertEqual((first["calculated_cost"], first["scrap_credit"], first["net_cost"]), ("2", None, "2"))
        self.assertIsNone(first["items"][0]["weight_source"])
        pending = self.pick(after=actions)
        self.rate("9")
        self.post("/costs/preview", pending, 409)
        self.post("/costs/new", pending, 409)
        url = "/costs/" + first["id"]
        noted = self.save(url, self.editor(url, 'record.remark="复核";'))
        self.assertEqual((noted["calculated_cost"], noted["net_cost"]), ("2", "2"))
        saved = self.post("/costs/new", self.pick(after=actions), 201)["record"]
        self.assertEqual((saved["calculated_cost"], saved["net_cost"]), ("3.6", "3.6"))
        self.assertEqual(saved["items"][0]["grade_source"], first["items"][0]["grade_source"])
        self.assertEqual(saved["items"][0]["grade_source"]["product_code"], self.material)
        self.assertNotIn("grade_choice", saved["items"][0])
        CostingTransferService(self.service.db_path).export_snapshot()

    def test_two_grades_keep_saved_automatic_rates_when_reweighing_the_same_source(self):
        second = self.material + "-440"
        self.materials.save_item({"code": second, "model": self.code + "B", "part": "主板",
                                  "spec_text": "2×300×1000", "pieces": "1", "net_weight": "3"}, actor="007")
        self.rate("7", "SAPH440")
        for grade, code, price, expected in (("SPHC", self.material, "5", "41.26"), ("SAPH440", second, "7", "60.1")):
            body = self.pick(code=code, after='item.weight="0.2";item.quantity="2";weights.manual(item);')
            body["code"] += grade
            saved = self.post("/costs/new", body, 201)["record"]
            origin = saved["items"][0]["grade_source"]
            self.rate("9", grade)
            option, = self.client.get("/costs/weight-lookup", query_string={
                "code": code, "kind": "stamping",
            }).get_json()["candidates"]
            self.assertEqual(option["unit_price"], "9")
            url = "/costs/" + saved["id"]
            refresh = self.editor(url, """
import {createWeightLookup} from "./static/pages/costing_weight_lookup.js";
const weights = createWeightLookup({items, categoryGroup:i=>choices.itemGroup(i),
  notify(){}, lookup:async()=>({candidates:[OPTION]})});
await weights.resolve(items[0], true);
""".replace("OPTION", json.dumps(option)))
            updated = self.save(url, refresh)
            row = updated["items"][0]
            self.assertEqual(row["weight_source"]["source_id"], origin["source_id"])
            self.assertNotIn("grade_source", row)
            self.assertEqual((row["unit_price"], row["weight"], updated["scrap_credit"], updated["net_cost"]),
                             (price, "4.71", "5.84", expected))

    def test_parked_new_selection_checks_the_current_rate_and_restores_its_own_weight(self):
        from app.modules.costing.transfer_service import CostingTransferService

        park = """
import {changeCostMode} from "./static/pages/costing_part_picker.js";
changeCostMode(item, "estimate");
weights.clearMode(item);
item.amount = "8";
"""
        stale = self.pick(after=park)
        self.rate("9")
        self.post("/costs/preview", stale, 409)
        self.post("/costs/new", stale, 409)
        saved = self.post("/costs/new", self.pick(after=park), 201)["record"]
        url = "/costs/" + saved["id"]
        self.assertEqual((saved["scrap_credit"], saved["net_cost"]), ("0", "8"))
        row = saved["items"][0]
        self.assertEqual(row["estimate_weight"]["source_id"], row["grade_source"]["source_id"])
        self.assertIsNone(row["weight_source"])
        CostingTransferService(self.service.db_path).export_snapshot()
        restored = self.save(url, self.editor(url, """
import {changeCostMode} from "./static/pages/costing_part_picker.js";
changeCostMode(items[0], "weight");
delete items[0].weight_choice;
"""))
        self.assertEqual(restored["items"][0]["weight_source"], row["estimate_weight"])
        self.assertEqual((restored["scrap_credit"], restored["net_cost"]), ("2.42", "39.97"))

    def test_manual_weight_never_rebinds_to_a_replacement_material_with_the_same_code(self):
        from app.modules.costing.cost_refresh import CostRefreshService

        payload = self.pick(after='item.weight="0.2";item.quantity="2";weights.manual(item);')
        first = self.post("/costs/new", payload, 201)["record"]
        self.materials.deactivate_item(self.material_id, actor="采购")
        self.materials.save_item({"code": self.material, "model": self.code + "-2", "part": "主板",
                                  "spec_text": "2×300×1000", "pieces": "1", "net_weight": "3"}, actor="采购")
        self.rate("9")
        replacement, = self.client.get("/costs/weight-lookup", query_string={
            "code": self.material, "kind": "stamping",
        }).get_json()["candidates"]
        self.assertNotEqual(replacement["source_id"], first["items"][0]["grade_source"]["source_id"])
        pending = {**payload, "code": self.code + "-2"}
        self.post("/costs/new", pending, 409)
        plan = CostRefreshService(self.service).preview(record_id=first["id"], version=first["version"])
        self.assertEqual(plan["updated_rows"], 0)
        self.assertIn("原取重材料已停用或不存在", plan["blocked"][0]["reason"])
        self.assertEqual(self.service.get(first["id"]), first)

    def test_estimate_roundtrip_before_first_save_keeps_signed_weight_and_scrap(self):
        body = self.pick(after="""
import {changeCostMode} from "./static/pages/costing_part_picker.js";
changeCostMode(item, "estimate");
weights.clearMode(item);
item.amount = "8";
changeCostMode(item, "weight");
""")
        self.assertTrue(body["items"][0]["weight_choice"])
        self.assertNotIn("grade_choice", body["items"][0])
        saved = self.post("/costs/new", body, 201)["record"]
        self.assertEqual((saved["scrap_credit"], saved["net_cost"]), ("2.42", "21.13"))
