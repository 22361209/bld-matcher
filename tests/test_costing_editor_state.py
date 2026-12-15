"""Exercise copy previews and parked stamping inputs through the authenticated editor."""
from html import unescape
import json
import re

from tests.test_costing_editor_roundtrip import _EditorCase


LOOKUP = """
import {changeCostMode} from "./static/pages/costing_part_picker.js";
import {createWeightLookup} from "./static/pages/costing_weight_lookup.js";
const weights=createWeightLookup({items,categoryGroup:i=>choices.itemGroup(i),notify(){}});
const item=items[0];
"""
PARK = 'changeCostMode(item,"estimate");weights.clearMode(item);item.amount="8";'
RESUME = 'changeCostMode(item,"weight");'


class EstimateScrapTest(_EditorCase):
    def setUp(self):
        super().setUp()
        from app.modules.materials.factory import get_material_service

        code = self.code + "-P"
        get_material_service().save_item({"code": code, "model": self.code, "part": "主板",
                                          "spec_text": "2×300×1000", "pieces": "1", "net_weight": "3"}, actor="qa")
        self.option, = self.client.get("/costs/weight-lookup", query_string={
            "code": code, "kind": "stamping",
        }).get_json()["candidates"]

    def initial(self, *, stamped=True):
        editor = """
record.kind="bushing";
const candidate=CANDIDATE;
for (let i=0;i<2;i++) {
  items.push({...blankCostItem(),name:"主板"+i,product_code:candidate.product_code,
    mode:"weight",unit_price:"5",weight:"4"});
  enter(i,"衬");
}
""".replace("CANDIDATE", json.dumps(self.option)) + LOOKUP
        if stamped:
            editor += 'weights.choose(item,candidate);item.weight="4";weights.manual(item);'
        editor += "weights.choose(items[1],candidate);"
        body = self.editor("/costs/new", editor)
        return self.post("/costs/new", {**body, "code": self.code}, 201)["record"]

    def check_pending(self, sheet):
        self.assertTrue(sheet["items"][0]["scrap_expected"])
        self.assertFalse(sheet["scrap_complete"])
        self.assertEqual(sheet["calculated_cost"], "43.55")
        self.assertEqual((sheet["status"], sheet["scrap_credit"], sheet["net_cost"], sheet["minimum_tax_price"]),
                         ("ready", None, "43.55", "59.89"))

    def test_unverified_manual_stamping_does_not_unblock_other_scrap_or_lower_parent_cost(self):
        first = self.initial()
        self.check_pending(first)
        url = "/costs/" + first["id"]
        self.check_pending(self.save(url, self.editor(url, LOOKUP + PARK + RESUME)))
        parked = self.save(url, self.editor(url, LOOKUP + PARK))
        self.assertTrue(parked["items"][0]["estimate_scrap_expected"])
        self.assertFalse(parked["items"][0]["scrap_expected"])
        self.assertEqual(parked["scrap_credit"], "2.42")
        copied = self.editor("/costs/new?copy=" + first["id"], LOOKUP + RESUME)
        copied["code"] = self.code + "-COPY"
        self.check_pending(self.post("/costs/new", copied, 201)["record"])
        resumed = self.save(url, self.editor(url, LOOKUP + RESUME))
        self.check_pending(resumed)
        self.assertEqual([c["unit_price"] for c in self.service.lookup_prices(self.code) if c["code"] == self.code], ["43.55"])
        reweigh = LOOKUP + 'weights.choose(item,' + json.dumps(self.option) + ');'
        restored = self.save(url, self.editor(url, reweigh))
        self.assertEqual((restored["scrap_credit"], restored["net_cost"]), ("5.84", "41.26"))
        part, = [c for c in self.service.lookup_prices(self.code) if c["code"] == self.code]
        self.assertEqual(part["unit_price"], "41.26")
        parent = self.post("/costs/new", {"code": self.code + "-ARM", "items": [{
            "category": "衬套组件", "name": "衬套", "mode": "unit", "product_code": self.code,
            "cost_source": part["cost_source"], "unit_price": part["unit_price"], "quantity": "2",
            "picked_price_fraction": part.get("unit_price_fraction"),
        }]}, 201)["record"]
        self.assertEqual(parent["net_cost"], "82.52")

    def test_manual_weight_without_a_stamp_does_not_inherit_scrap_from_same_code(self):
        first = self.initial(stamped=False)
        url = "/costs/" + first["id"]
        body = self.editor(url, LOOKUP + PARK)
        body["items"][0]["estimate_scrap_expected"] = "false"
        for endpoint in ("/costs/preview", url):
            self.post(endpoint, body, 422)
        parked = self.save(url, self.editor(url, LOOKUP + PARK))
        self.assertFalse(parked["items"][0]["estimate_scrap_expected"])
        result = self.save(url, self.editor(url, LOOKUP + RESUME))
        self.assertFalse(result["items"][0]["scrap_expected"])
        self.assertEqual((result["status"], result["scrap_credit"], result["net_cost"], result["minimum_tax_price"]),
                         ("ready", "2.42", "41.13", "56.56"))


class InitialCopyPreviewTest(_EditorCase):
    def setUp(self):
        super().setUp()
        self.child = self.service.create({"kind": "ball", "code": self.code + "-BALL", "items": [
            {"category": "球头组件", "name": "球座", "amount": "8"}
        ]}, actor="qa")
        part, = self.service.lookup_prices(self.child["code"])
        self.arm = self.service.create({"code": self.code, "items": [
            {"category": "焊接组件", "name": "主板", "amount": "15"},
            {"category": "球头组件", "name": "球头", "mode": "unit", "quantity": "1",
             "picked_price_fraction": part.get("unit_price_fraction"),
             "product_code": part["code"], "cost_source": part["cost_source"], "unit_price": part["unit_price"]},
        ]}, actor="qa")
        self.url = "/costs/new?copy=" + self.arm["id"]

    def check_draft(self, status):
        page = self.client.get(self.url).get_data(as_text=True)
        record = json.loads(unescape(re.findall(r'data-record="([^"]+)"', page)[0]))
        self.assertEqual(record["status"], "draft")
        self.assertTrue(record["issues"])
        for field in ("manufacturing_cost", "minimum_tax_price", "suggested_tax_price"):
            self.assertIsNone(record[field])
        draft = self.editor(self.url, 'record.code="COPY-"+items[1].product_code;')
        self.post("/costs/new", draft, status)
        return record, draft

    def pick_child(self, url, *, display=None):
        part, = self.client.get("/costs/references/lookup", query_string={"q": self.child["code"]}).get_json()["candidates"]
        if display is not None:
            self.assertEqual(part["unit_price_display"], display)
        revised = self.editor(url, """
import assert from "node:assert/strict";
import {applyCostPart} from "./static/pages/costing_part_picker.js";
import {setCostInput} from "./static/pages/costing_numbers.js";
if (!record.code) record.code="COPY-"+items[1].product_code;
let message;
applyCostPart(items[1],PART,{categoryGroup:choices.itemGroup(items[1]),onPicked:choices.partSelected,
  defaultCategory:choices.defaultName,confirmReplace:text=>{message=text;return true;}});
const display=DISPLAY;
if (display) {
  assert.ok(message.includes(display+" 元/件"));
  const input={type:"number",dataset:{itemField:"unit_price"}};
  setCostInput(input,items[1].unit_price,items[1].unit_price_display);
  assert.equal(input.value,display);
  assert.equal(input.dataset.exactDecimal,items[1].unit_price);
}
""".replace("PART", json.dumps(part)).replace("DISPLAY", json.dumps(display)))
        self.assertEqual(revised["items"][1]["picked_price_fraction"], part.get("unit_price_fraction"))
        self.assertNotIn("unit_price_display", revised["items"][1])
        return revised

    def test_four_places_are_rounded_directly_from_the_fraction_for_picking_preview_reopen_and_copy(self):
        self.service.update(self.child["id"], {"items": [
            {**self.child["items"][0], "amount": "7.2"},
            {"name": "微调", "category": "球头组件", "mode": "unit", "unit_price": "8.000499999999999999", "quantity": "0.1"},
        ]}, expected_version=1, actor="qa")
        url = "/costs/" + self.arm["id"]
        selected = self.pick_child(url, display="8.0000")
        self.assertEqual(selected["items"][1]["unit_price"], "8.00005")
        preview = self.post("/costs/preview", selected)["record"]
        saved = self.save(url, selected)
        self.assertEqual(saved["items"][1]["line_total"], "8.0000499999999999999")
        self.assertNotIn("unit_price_display", saved["items"][1])
        self.assertNotIn("manufacturing_cost_display", saved)

        def rendered(path):
            page = self.client.get(path).get_data(as_text=True)
            self.assertIn('data-costing-total="manufacturing_cost">23.0000<', page)
            return json.loads(unescape(re.findall(r'data-record="([^"]+)"', page)[0]))

        for data in (preview, rendered(url), rendered(self.url)):
            self.assertEqual(data["items"][1]["unit_price"], "8.00005")
            self.assertEqual(data["items"][1]["unit_price_display"], "8.0000")
            self.assertEqual(data["manufacturing_cost"], "23.00005")
            self.assertEqual(data["manufacturing_cost_display"], "23.0000")
        changed = self.save(url, self.editor(url, 'items[1].quantity="2";'))
        self.assertEqual(changed["net_cost"], "31.0000999999999999998")

    def test_changed_component_keeps_inputs_but_cannot_offer_the_previous_sale_price(self):
        self.assertEqual(self.arm["minimum_tax_price"], "31.63")
        self.service.update(self.child["id"], {"items": [{**self.child["items"][0], "amount": "80"}]},
                            expected_version=1, actor="qa")
        record, draft = self.check_draft(409)
        self.assertIsNone(record["net_cost"])
        self.assertEqual(record["items"][1]["cost_source"], self.arm["items"][1]["cost_source"])
        self.post("/costs/preview", draft, 409)
        revised = self.pick_child(self.url)
        for endpoint, expected in (("/costs/preview", 200), ("/costs/new", 201)):
            result = self.post(endpoint, revised, expected)["record"]
            self.assertEqual((result["net_cost"], result["minimum_tax_price"]), ("95", "130.63"))
        self.assertEqual(self.service.get(self.arm["id"]), self.arm)

    def test_reselection_and_copy_detect_a_price_change_beyond_the_display_precision(self):
        url = "/costs/" + self.arm["id"]
        initial = self.pick_child(url)
        self.assertIsNone(initial["items"][1]["picked_price_fraction"])
        fixed = self.child["items"][0]
        self.service.update(self.child["id"], {"items": [
            {**fixed, "amount": "7.2"}, {"name": "微调", "category": "球头组件", "mode": "unit",
                                      "unit_price": "8.000000000000000001", "quantity": "0.1"},
        ]}, expected_version=1, actor="qa")
        for endpoint in ("/costs/preview", url):
            self.post(endpoint, initial, 409)
        initial["items"][1].pop("part_price_mode")
        self.post("/costs/preview", initial, 409)
        self.post(url, initial, 409)
        initial["items"][1]["part_price_mode"] = "selected"
        initial["items"][1].pop("picked_price_fraction")
        for endpoint in ("/costs/preview", url):
            self.post(endpoint, initial, 409)
        self.check_draft(409)
        precise = self.pick_child(url)
        self.assertEqual(precise["items"][1]["unit_price"], initial["items"][1]["unit_price"])
        ratio = "80000000000000000001/10000000000000000000"
        self.assertEqual(precise["items"][1]["picked_price_fraction"], ratio)
        saved = self.save(url, precise)
        self.assertEqual(saved["items"][1]["unit_price_fraction"], ratio)
        self.assertEqual(saved["items"][1]["source_info"]["component_price"], {"version": 2})
        old = self.pick_child(url)
        self.service.update(self.child["id"], {"items": [fixed]}, expected_version=2, actor="qa")
        for endpoint in ("/costs/preview", url):
            self.post(endpoint, old, 409)
        old["items"][1].pop("picked_price_fraction")
        for endpoint in ("/costs/preview", url):
            self.post(endpoint, old, 409)
        self.check_draft(409)
        parked = self.editor(self.url, """
import {changeCostMode} from "./static/pages/costing_part_picker.js";
changeCostMode(items[1],"estimate"); items[1].amount="5"; record.code="PARK-"+items[1].product_code;
""")
        result = self.post("/costs/new", parked, 201)["record"]
        self.assertEqual(result["net_cost"], "20")
        self.assertEqual(result["items"][1]["unit_price_fraction"], ratio)
        self.assertEqual(result["items"][1]["source_info"]["component_price"], {"version": 2})
        park_url = "/costs/" + result["id"]
        restore = self.editor(park_url, """
import {changeCostMode} from "./static/pages/costing_part_picker.js";
changeCostMode(items[1],"unit");
""")
        self.post("/costs/preview", restore, 409)
        self.post(park_url, restore, 409)
        self.assertEqual(self.service.get(result["id"]), result)
        replacement = self.pick_child(url)
        self.assertIsNone(replacement["items"][1]["picked_price_fraction"])
        updated = self.save(url, replacement)["items"][1]
        self.assertNotIn("unit_price_fraction", updated)
        self.assertEqual(updated["source_info"]["component_price"], {"version": 3})

    def test_blank_copy_category_does_not_assign_a_manufacturing_group(self):
        url = "/costs/" + self.arm["id"]
        self.save(url, self.editor(url, 'enter(1,"焊接组件");'))
        page = self.client.get(self.url).get_data(as_text=True)
        record = json.loads(unescape(re.findall(r'data-record="([^"]+)"', page)[0]))
        draft = self.editor(self.url, 'record.code="COPY-"+items[1].product_code;')
        self.post("/costs/new", draft, 422)
        self.assertEqual((record["net_cost"], record["manufacturing_cost"]), ("23", "15"))
        self.assertEqual(record["items"][1]["category"], "")
        self.assertTrue(record["items"][1]["issues"])
        preview = self.post("/costs/preview", draft)["record"]
        self.assertEqual(preview["items"][1]["issues"], record["items"][1]["issues"])
        self.assertEqual(preview["minimum_tax_price"], "31.63")
        corrected = self.editor(self.url, 'record.code="COPY-"+items[1].product_code;enter(1,"球头组件");')
        saved = self.post("/costs/new", corrected, 201)["record"]
        self.assertEqual((saved["status"], saved["minimum_tax_price"]), ("ready", "31.63"))


class NumericPayloadTest(_EditorCase):
    def test_decimal_json_is_exact_before_preview_save_and_reopen(self):
        # Use a JSON number, bypassing the test client's own conversion to binary floats.
        body = ('{"code":"' + self.code + '","items":[{"category":"焊接组件","name":"主板",'
                '"amount":80.000000000000000001}]}')
        headers = {"Accept": "application/json"}
        for url, status in (("/costs/preview", 200), ("/costs/new", 201)):
            response = self.client.post(url, data=body, content_type="application/json", headers=headers)
            self.assertEqual(response.status_code, status, response.get_json())
            record = response.get_json()["record"]
            self.assertEqual((record["net_cost"], record["minimum_tax_price"]), ("80.000000000000000001", "110.01"))
        self.assertEqual(self.service.get(record["id"])["net_cost"], "80.000000000000000001")
        summary, = self.service.list(q=self.code, summary_only=True)["records"]
        self.assertEqual(summary["minimum_tax_price"], "110.01")
        invalid = body.replace("80.000000000000000001", "80.0000000000000000001")
        rejected = self.client.post("/costs/preview", data=invalid, content_type="application/json", headers=headers)
        self.assertEqual(rejected.status_code, 422, rejected.get_json())
