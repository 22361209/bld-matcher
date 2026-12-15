"""An existing steel identity must survive code entry and formula changes in the browser."""
import json

from tests.test_costing_editor_roundtrip import _EditorCase
from tests.test_costing_grade_identity import plate, set_price


_LOOKUP = """
import assert from "node:assert/strict";
import {changeCostMode} from "./static/pages/costing_part_picker.js";
import {createWeightLookup} from "./static/pages/costing_weight_lookup.js";
const item = items[0], candidates = CANDIDATES;
const original = item.grade_source || item.weight_source;
let calls = 0;
const weights = createWeightLookup({items, categoryGroup:i=>choices.itemGroup(i),
  notify(){}, lookup:async code => {
    calls++;
    return {available:true,candidates:candidates.filter(c=>c.product_code.toLowerCase()===code.toLowerCase())};
  }});
const type = code => {item.product_code=code; weights.changed(item);};
const cycle = () => {
  changeCostMode(item,"unit"); weights.clearMode(item);
  changeCostMode(item,"weight"); weights.changed(item,false);
};
"""
_RESELECT = """
await weights.resolve(item,true);
assert.equal(await weights.settle(),item);
assert.equal(weights.state(item).phase,"multiple");
assert.equal(weights.state(item).candidates.length,1);
assert.notEqual(item.weight_choice,candidates[0].token);
weights.choose(item,weights.state(item).candidates[0]);
assert.equal(await weights.settle(),undefined);
"""


class GradeEditorIdentityTest(_EditorCase):
    def setUp(self):
        from app.modules.costing.cost_refresh import CostRefreshService
        from app.modules.materials.factory import get_material_service

        super().setUp()
        self.materials = get_material_service()
        self.code = self.code.replace("4", "P")
        self.stamp = self.code + "-P1"
        self.original = self.add(self.stamp, "2×300×1000")
        from app.modules.costing.material_prices import MaterialPriceService

        if MaterialPriceService(self.service).catalog()["rates"].get("SPHC") != "5.123":
            set_price(self.service, "5.123")
        self.refresh = CostRefreshService(self.service)

    def add(self, code, spec):
        return self.materials.save_item({"code": code, "model": self.code, "part": "主板",
                                         "spec_text": spec, "pieces": "1", "net_weight": "3"}, actor="qa")

    def saved(self, suffix, *, scrap_mode="auto", **codes):
        body = {"kind": "bushing", "code": self.code + suffix, "scrap_mode": scrap_mode,
                "items": [plate(**{"product_code": self.stamp, "scrap_expected": True, **codes})]}
        sheet = self.post("/costs/new", body, 201)["record"]
        scope = {"record_id": sheet["id"], "version": 1}
        self.refresh.confirm(self.refresh.preview(**scope)["token"], actor="qa", **scope)
        saved = self.service.get(sheet["id"])
        self.assertEqual((saved["calculated_cost"], saved["scrap_credit"], saved["net_cost"]),
                         ("20.492", None, "20.492"))
        return saved

    def options(self, code):
        return self.client.get("/costs/weight-lookup", query_string={
            "code": code, "kind": "stamping",
        }).get_json()["candidates"]

    def replace(self):
        self.materials.deactivate_item(self.original, actor="qa")
        self.add(self.stamp, "2×400×1000")
        set_price(self.service, "9")
        options = self.options(self.stamp)
        self.assertEqual(len(options), 1)
        return options

    def edit(self, sheet, options, action):
        url = "/costs/" + sheet["id"]
        body = self.editor(url, _LOOKUP.replace("CANDIDATES", json.dumps(options)) + action)
        return self.save(url, body)

    def test_copy_retains_confirmed_grade_after_the_live_price_changes(self):
        saved = self.saved("-ORIGINAL")
        copy = "/costs/new?copy=" + saved["id"]
        set_price(self.service, "9")
        body = self.editor(copy, 'record.code="' + self.code + '-COPY";')
        self.assertTrue(body["items"][0]["grade_choice"])
        result = self.post("/costs/new", body, 201)
        self.assertEqual(result["record"]["items"][0]["grade_source"], saved["items"][0]["grade_source"])
        self.assertEqual(result["record"]["calculated_cost"], "20.492")
        self.assertEqual(result["manufacturing_cost"], "20.492")
        self.assertEqual(self.service.get(saved["id"]), saved)

    def test_reentering_saved_code_and_weight_require_explicit_replacement(self):
        rows = [self.saved("-A"), self.saved("-B"), self.saved("-C")]
        options = self.replace()
        for sheet, action in zip(rows, ('type(original.product_code);', 'cycle();',
                                        'type("");type(original.product_code.slice(0,-1));type(original.product_code);'), strict=True):
            with self.subTest(action=action):
                result = self.refresh.preview(record_id=sheet["id"], version=sheet["version"])
                self.assertEqual((len(result["blocked"]), result["updated_rows"]), (1, 0))
                updated = self.edit(sheet, options, action + _RESELECT)
                row = updated["items"][0]
                self.assertEqual(row["weight_source"]["source_id"], options[0]["source_id"])
                self.assertEqual((row["unit_price"], row["weight"], updated["scrap_credit"], updated["net_cost"]),
                                 ("9", "6.28", "5.56", "50.96"))

    def test_cosmetic_edits_keep_automatic_price_manual_weight_and_identity(self):
        rows = [self.saved("-A"), self.saved("-B")]
        options = self.replace()
        for sheet, action in zip(rows, ('item.spec="3 mm";item.name="焊接物料";weights.reclassify(item);',
                                        'type(item.product_code+" ");type(item.product_code.toLowerCase());'), strict=True):
            with self.subTest(action=action):
                saved = self.edit(sheet, options, action + """
await weights.resolve(item);
assert.equal(await weights.settle(),undefined);
assert.equal(calls,0);
""")
                row = saved["items"][0]
                self.assertEqual(row["grade_source"], sheet["items"][0]["grade_source"])
                self.assertEqual((row["weight"], row["unit_price"], saved["calculated_cost"]), ("4", "5.123", "20.492"))
                self.assertEqual((saved["scrap_credit"], saved["net_cost"]), (None, "20.492"))
                plan = self.refresh.preview(record_id=saved["id"], version=saved["version"])
                self.assertEqual((len(plan["blocked"]), plan["updated_rows"]), (1, 0))

    def test_same_code_uses_saved_specification_and_new_code_can_still_auto_select(self):
        same, new = self.saved("-A"), self.saved("-B", product_code=self.stamp)
        self.add(self.stamp, "2×400×1000")
        other = self.stamp + "-NEW"
        self.add(other, "2×400×1000")
        set_price(self.service, "9")
        options = self.options(self.stamp)
        self.assertEqual(len(options), 2)
        retained = self.edit(same, options, """
type(original.product_code.slice(0,-1)); type(original.product_code);
assert.equal(await weights.settle(),undefined);
assert.equal(item.weight_source.source_id,original.source_id);
""")
        self.assertEqual(retained["items"][0]["unit_price"], "5.123")
        options = self.options(other)
        changed = self.edit(new, options, """
type(candidates[0].product_code);
assert.equal(await weights.settle(),undefined);
""")
        row = changed["items"][0]
        self.assertEqual(row["weight_source"]["source_id"], options[0]["source_id"])
        self.assertEqual((row["unit_price"], row["weight"], changed["net_cost"]), ("9", "6.28", "50.96"))

    def test_weight_and_copy_keep_identity_until_the_replacement_is_selected(self):
        first = self.saved("-A", product_code=self.stamp)
        weighted = self.edit(first, self.options(self.stamp), "await weights.resolve(item,true);")
        self.assertEqual(weighted["items"][0]["weight"], "4.71")
        options = self.replace()
        untouched = self.edit(weighted, options, """
type(item.product_code.toLowerCase()+" ");
assert.equal(await weights.settle(),undefined);
assert.equal(calls,0);
""")
        self.assertEqual(untouched["items"][0]["weight_source"], weighted["items"][0]["weight_source"])
        self.assertEqual(untouched["net_cost"], weighted["net_cost"])
        actions = _LOOKUP.replace("CANDIDATES", json.dumps(options))
        body = self.editor("/costs/new?copy=" + weighted["id"], actions +
                           'record.code+="-COPY";cycle();' + _RESELECT)
        copied = self.post("/costs/new", body, 201)["record"]
        self.assertEqual(copied["net_cost"], "50.96")
        self.assertEqual(copied["items"][0]["weight_source"]["source_id"], options[0]["source_id"])
        self.assertEqual(self.service.get(weighted["id"]), untouched)

    def test_name_model_and_spec_cannot_substitute_for_an_uncoded_stamping_source(self):
        original = self.post("/costs/new", {"kind": "bushing", "code": self.code,
                             "items": [plate(product_code="", scrap_expected=True)]}, 201)["record"]
        options = self.options(self.stamp)
        saved = self.edit(original, options, """
item.spec = candidates[0].product_code;
item.name = "副板";
weights.reclassify(item);
assert.equal(await weights.settle(), undefined);
assert.equal(calls, 0);
""")
        row = saved["items"][0]
        self.assertFalse(row.get("product_code"))
        self.assertEqual(row["spec"], self.stamp)
        self.assertFalse(row.get("grade_source"))
        self.assertEqual((row["unit_price"], saved["calculated_cost"], saved["net_cost"]), ("3", "12", "12"))
        self.assertFalse(row.get("weight_source"))
        plan = self.refresh.preview(record_id=saved["id"], version=saved["version"])
        self.assertEqual((len(plan["reviews"]), plan["updated_rows"]), (1, 0))
        self.assertIn("缺少材料编码", plan["reviews"][0]["reason"])
        self.assertEqual(self.service.get(saved["id"]), saved)
