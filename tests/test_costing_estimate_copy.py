"""Exercise copies through rendered forms, the JS serializer, and signed save requests."""
import json

from tests.test_costing_editor_roundtrip import _EditorCase


_LOOKUP = """
import {changeCostMode} from "./static/pages/costing_part_picker.js";
import {createWeightLookup} from "./static/pages/costing_weight_lookup.js";
const item = items[0], weights = createWeightLookup({items,
  categoryGroup:i=>choices.itemGroup(i), notify(){}, lookup:async()=>({candidates:[]})});
"""
_PARK = 'changeCostMode(item,"estimate");weights.clearMode(item);item.amount="8";'
_RESTORE = 'changeCostMode(item,"weight");'


class EstimateCopyTest(_EditorCase):
    def setUp(self):
        from app.modules.costing.material_prices import MaterialPriceService
        from app.modules.materials.factory import get_material_service

        super().setUp()
        self.materials = get_material_service()
        self.material = self.code.replace("4", "P") + "-PLATE"
        self.material_id = self.add_material(self.code)
        self.prices = MaterialPriceService(self.service)
        self.rate("5")
        option, = self.client.get("/costs/weight-lookup", query_string={
            "code": self.material, "kind": "stamping",
        }).get_json()["candidates"]
        body = self.editor("/costs/new", """
record.code = MODEL;
record.kind = "bushing";
items.push({...blankCostItem(),mode:"weight",name:"主板",product_code:CODE});
enter(0,"衬");
""".replace("MODEL", json.dumps(self.code)).replace("CODE", json.dumps(self.material)) +
                           _LOOKUP + 'weights.choose(item,' + json.dumps(option) + ');')
        first = self.post("/costs/new", body, 201)["record"]
        self.source = first["items"][0]["weight_source"]
        self.assertEqual(self.source["source_id"], option["source_id"])
        self.assert_cost(first)
        self.url = "/costs/" + first["id"]
        self.original = self.save(self.url, self.editor(self.url, _LOOKUP + _PARK))
        self.assertEqual((self.original["net_cost"], self.original["scrap_credit"]), ("8", "0"))
        self.assertEqual(self.original["items"][0]["estimate_weight"], self.source)
        self.copy_url = "/costs/new?copy=" + first["id"]

    def add_material(self, model):
        return self.materials.save_item({"code": self.material, "model": model, "part": "主板",
                                         "spec_text": "2×300×1000", "pieces": "1", "net_weight": "3"}, actor="qa")

    def rate(self, value):
        change = self.prices.request("SPHC", value)
        plan = self.prices.preview(change)
        if plan["changed"]:
            self.prices.apply(change, plan["digest"], actor="qa")

    def assert_cost(self, sheet):
        self.assertEqual((sheet["scrap_credit"], sheet["net_cost"], sheet["minimum_tax_price"]),
                         ("2.42", "21.13", "29.06"))
        row, = sheet["items"]
        self.assertEqual((row["weight"], row["unit_price"], row["scrap_total_weight"]), ("4.71", "5", "1.71"))
        self.assertEqual(row["weight_source"], self.source)

    def copied(self, suffix, actions=""):
        return self.editor(self.copy_url, _LOOKUP + f'record.code="{self.code}-{suffix}";' + actions)

    def check_parent(self, child, price="21.13", total="42.26"):
        selected, = [r for r in self.service.lookup_prices(child["code"])
                     if r["code"] == child["code"] and r["cost_source"]["kind"] == "component"]
        self.assertEqual((selected["cost_source"]["id"], selected["unit_price"]), (child["id"], price))
        parent = self.editor("/costs/new", """
import {applyCostPart} from "./static/pages/costing_part_picker.js";
const item=blankCostItem();
items.push(item);
record.code=MODEL;
applyCostPart(item,PART,{categoryGroup:choices.itemGroup(item),matchCategory:name=>choices.match(name,item),
  defaultCategory:choices.defaultName,onPicked:choices.partSelected,confirmReplace:()=>true});
item.quantity="2";
""".replace("MODEL", json.dumps("ARM-" + child["code"])).replace("PART", json.dumps(selected)))
        self.assertEqual(self.post("/costs/new", parent, 201)["record"]["net_cost"], total)

    def test_copy_restores_weight_before_first_save_and_preserves_parent_price(self):
        self.rate("9")
        body = self.copied("DIRECT", _RESTORE)
        self.assert_cost(self.post("/costs/preview", body)["record"])
        child = self.post("/costs/new", body, 201)["record"]
        self.assert_cost(child)
        self.check_parent(child)
        self.assertEqual(self.service.get(self.original["id"]), self.original)

    def test_saved_copy_restores_weight_after_reopen_and_preserves_parent_price(self):
        first = self.post("/costs/new", self.copied("REOPEN"), 201)["record"]
        self.assertEqual((first["net_cost"], first["scrap_credit"]), ("8", "0"))
        url = "/costs/" + first["id"]
        self.rate("9")
        child = self.save(url, self.editor(url, _LOOKUP + _RESTORE))
        self.assert_cost(child)
        self.assertEqual(first["items"][0]["estimate_weight"], self.source)
        self.check_parent(child)
        self.assertEqual(self.service.get(self.original["id"]), self.original)

    def test_invalidated_material_blocks_restoration_but_allows_copying_the_estimate(self):
        direct = self.copied("DIRECT", _RESTORE)
        self.materials.deactivate_item(self.material_id, actor="qa")
        self.add_material(self.code + "-OTHER")
        self.post("/costs/preview", direct, 409)
        self.post("/costs/new", direct, 409)
        self.assertEqual(self.service.list(q=direct["code"])["total"], 0)
        first = self.post("/costs/new", self.copied("PARKED"), 201)["record"]
        url = "/costs/" + first["id"]
        restored = self.editor(url, _LOOKUP + _RESTORE)
        self.post("/costs/preview", restored, 409)
        self.post(url, restored, 409)
        self.assertEqual(self.service.get(first["id"]), first)
        self.assertEqual(self.service.get(self.original["id"]), self.original)
        noted = self.save(url, self.editor(url, 'record.remark="继续暂估";'))
        self.assertEqual(noted["items"], first["items"])

    def test_manual_weights_never_recover_old_scrap_even_if_the_numbers_match(self):
        for index, (weight, net) in enumerate((("0.5", "2.5"), ("4.71", "23.55"))):
            manual = f'item.weight="{weight}";weights.manual(item);'
            body = self.copied(f"MANUAL-{index}", _RESTORE + manual)
            direct = self.post("/costs/new", body, 201)["record"]
            parked = self.post("/costs/new", self.copied(f"PARK-{index}", _RESTORE + manual + _PARK), 201)["record"]
            self.assertNotIn("estimate_weight", parked["items"][0])
            url = "/costs/" + parked["id"]
            restored = self.save(url, self.editor(url, _LOOKUP + _RESTORE))
            for sheet in (direct, restored):
                row, = sheet["items"]
                self.assertEqual((row["weight"], row["weight_source"], sheet["scrap_credit"]), (weight, None, None))
                self.assertEqual(sheet["net_cost"], net)
                self.assertEqual(row["grade_source"]["source_id"], self.source["source_id"])

    def test_changed_product_code_or_untrusted_source_cannot_restore_copied_scrap(self):
        body = self.copied("CHANGED", 'item.product_code="X";weights.changed(item);' + _RESTORE)
        row, = body["items"]
        self.assertFalse(row.get("weight_choice") or row.get("grade_choice"))
        row["unit_price"] = "7"
        row["estimate_weight"] = self.source
        row["weight_source"] = self.source
        saved = self.post("/costs/new", body, 201)["record"]
        self.assertIsNone(saved["scrap_credit"])
        self.assertEqual((saved["net_cost"], saved["minimum_tax_price"]), ("32.97", "45.34"))
        self.assertIsNone(saved["items"][0]["weight_source"])
        self.assertNotIn("grade_source", saved["items"][0])
        forged = self.copied("FORGED", _RESTORE)
        forged["items"][0]["product_code"] += "-OTHER"
        self.post("/costs/new", forged, 422)
        changed = self.copied("MISMATCH", _RESTORE)
        changed["items"][0]["weight"] = "0.5"
        self.post("/costs/new", changed, 422)

    def test_price_only_copy_tokens_bind_one_code_and_never_supply_weight(self):
        source = self.original["items"][0]["grade_source"]
        for index, part in enumerate(("", self.material)):
            original = self.service.create({"code": self.code + f"-MANUAL-{index}", "items": [{
                "name": "主板", "category": "焊接组件", "mode": "weight", "weight": "4", "quantity": "1",
                "unit_price": "5", "product_code": part, "grade_source": source,
                "auto_grade_price": True,
            }]}, actor="qa")
            url = "/costs/new?copy=" + original["id"]
            body = self.editor(url, f'record.code="{self.code}-RATE-{index}";')
            row, = body["items"]
            for edit in ({"product_code": "OTHER" if part else self.material},
                         {"weight_choice": row["grade_choice"], "grade_choice": None}):
                self.post("/costs/new", {**body, "items": [{**row, **edit}]}, 422)
            saved = self.post("/costs/new", body, 201)["record"]
            self.assertEqual(saved["net_cost"], "20")
            self.assertEqual(saved["items"][0]["grade_source"], source)
            self.assertFalse(saved["items"][0].get("weight_source"))
            url = "/costs/" + saved["id"]
            action = _LOOKUP + """
item.product_code = "OTHER";
weights.changed(item);
if (item.unit_price || item.auto_grade_price) throw Error("Previous automatic price survived the code edit");
item.unit_price = "3";
"""
            corrected = self.editor(url, action + (_PARK if index else ""))
            self.assertIsNone(corrected["items"][0]["grade_choice"])
            updated = self.save(url, corrected)
            self.assertNotIn("auto_grade_price", updated["items"][0])
            if index:
                updated = self.save(url, self.editor(url, _LOOKUP + _RESTORE))
            self.assertEqual(updated["net_cost"], "12")
            self.assertNotIn("grade_source", updated["items"][0])

    _RETYPE = """
const originalCode=item.product_code;
for (const input of ["",originalCode.slice(0,-1),originalCode.toLowerCase()+" ",originalCode]){
  item.product_code=input;
  weights.changed(item);
}
"""

    def test_retyping_parked_code_restores_the_same_weight_on_original_and_copy(self):
        self.rate("9")
        for action in ("direct", "saved", "original"):
            with self.subTest(action=action):
                url = self.url
                if action == "saved":
                    parked = self.post("/costs/new", self.copied("LATER", self._RETYPE), 201)["record"]
                    self.assertEqual(parked["items"][0]["estimate_weight"], self.source)
                    url = "/costs/" + parked["id"]
                if action == "direct":
                    payload = self.copied("NOW", self._RETYPE + _RESTORE)
                    self.assert_cost(self.post("/costs/preview", payload)["record"])
                    saved = self.post("/costs/new", payload, 201)["record"]
                else:
                    saved = self.save(url, self.editor(url, _LOOKUP + self._RETYPE + _RESTORE))
                self.assert_cost(saved)
                self.check_parent(saved)

    def test_retyped_code_never_reinstates_manual_or_invalidated_weight(self):
        manual = _RESTORE + 'weights.manual(item);' + _PARK
        body = self.copied("MANUAL", manual + self._RETYPE + _RESTORE)
        saved = self.post("/costs/new", body, 201)["record"]
        self.assertIsNone(saved["items"][0]["weight_source"])
        self.assertIsNone(saved["scrap_credit"])
        self.assertEqual((saved["net_cost"], saved["minimum_tax_price"]), ("23.55", "32.39"))
        stale = self.copied("STALE", self._RETYPE + _RESTORE)
        self.materials.deactivate_item(self.material_id, actor="qa")
        self.add_material(self.code + "-OTHER")
        self.post("/costs/preview", stale, 409)
        self.post("/costs/new", stale, 409)
        self.assertEqual(self.service.get(self.original["id"]), self.original)

    def test_manual_weight_while_code_detached_does_not_revive_parked_scrap(self):
        for action, temporary in (("BLANK", ""), ("OTHER", "OTHER"), ("PARKED", ""), ("ORIGINAL", "")):
            with self.subTest(action=action):
                edit = """
const original = item.product_code;
item.product_code = TEMP;
weights.changed(item);
""".replace("TEMP", json.dumps(temporary)) + _RESTORE + """
for (const weight of ["", "4", "4.71"]) {
  item.weight = weight;
  weights.manual(item);
}
""" + _PARK + """
item.product_code = original;
weights.changed(item);
"""
                if action == "PARKED":
                    parked = self.post("/costs/new", self.copied(action, edit), 201)["record"]
                    self.assertNotIn("estimate_weight", parked["items"][0])
                    url = "/costs/" + parked["id"]
                    body = self.editor(url, _LOOKUP + _RESTORE)
                elif action == "ORIGINAL":
                    url = self.url
                    body = self.editor(url, _LOOKUP + edit + _RESTORE)
                else:
                    url = "/costs/new"
                    body = self.copied(action, edit + _RESTORE)
                preview = self.post("/costs/preview", body)["record"]
                saved = self.post(url, body, 201 if url == "/costs/new" else 200)["record"]
                for sheet in (preview, saved, self.service.get(saved["id"])):
                    self.assertEqual(sheet["calculated_cost"], "23.55")
                    self.assertEqual((sheet["scrap_credit"], sheet["net_cost"], sheet["minimum_tax_price"]),
                                     (None, "23.55", "32.39"))
                    row, = sheet["items"]
                    self.assertIsNone(row["weight_source"])
                    self.assertEqual((row["weight"], row["unit_price"]), ("4.71", "5"))
                    self.assertEqual(row["grade_source"], self.original["items"][0]["grade_source"])
                self.check_parent(saved, price="23.55", total="47.1")

    def test_clearing_product_with_matching_spec_cannot_authorize_copied_weight(self):
        clear = """
item.spec = item.product_code;
item.product_code = "";
weights.changed(item);
"""
        # A spec is descriptive only. Removing the code detaches the weight and the price.
        for suffix, action, expected in (("PARK", "", "8"), ("RESTORE", _RESTORE, None)):
            draft = self.copied(suffix, clear + action)
            saved = self.post("/costs/new", draft, 201)["record"]
            for result in (self.post("/costs/preview", draft)["record"], self.service.get(saved["id"])):
                row, = result["items"]
                self.assertEqual((row["spec"], row["product_code"]), (self.material, ""))
                self.assertEqual((result["net_cost"], result["scrap_credit"]), (expected, "0" if not action else None))
                self.assertIsNone(row["weight_source"])
                self.assertFalse(row.get("grade_source") or row.get("estimate_weight") or row.get("auto_grade_price"))
            # A client retaining the copy token must fail, even if the spec contains the old code.
            stale = self.copied("BLANK", action)
            stale["items"][0].update(product_code="", spec=self.material)
            for path in ("/costs/preview", "/costs/new"):
                self.post(path, stale, 422)
            self.assertEqual(self.service.list(q=stale["code"])["total"], 0)
        retyped = self.copied("VALID", clear + 'item.product_code=item.spec;weights.changed(item);' + _RESTORE)
        self.assert_cost(self.post("/costs/new", retyped, 201)["record"])
        original = self.save(self.url, self.editor(self.url, _LOOKUP + clear + _RESTORE))
        self.assertEqual((original["scrap_credit"], original["net_cost"]), (None, None))
        row, = original["items"]
        self.assertIsNone(row["weight_source"])
        self.assertFalse(row.get("grade_source") or row.get("auto_grade_price"))
