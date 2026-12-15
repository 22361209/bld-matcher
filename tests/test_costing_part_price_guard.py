"""Price selections must survive the real editor round trip without becoming silent overrides."""
from copy import deepcopy
import json

from tests.costing_examples import check_sample
from tests.test_costing_editor_roundtrip import _EditorCase


NEW = "/costs/new"
PREVIEW = "/costs/preview"
PICK = """
import {applyCostPart, changeCostMode} from "./static/pages/costing_part_picker.js";
if (!items.length) items.push(blankCostItem());
const item=items[0];
applyCostPart(item,PART,{categoryGroup:choices.itemGroup(item),matchCategory:name=>choices.match(name,item),
  defaultCategory:choices.defaultName,onPicked:choices.partSelected,confirmReplace:()=>true});
if (!item.category && item.cost_source?.kind === "part") enter(0,"球");
item.quantity="5";
"""
EDIT = 'import {setManualUnitPrice} from "./static/pages/costing_line_pricing.js";'


class PartPriceGuardTest(_EditorCase):
    def setUp(self):
        from app.modules.costing.parts_service import PartsService

        super().setUp()
        self.parts = PartsService(self.service.db_path)
        self.supplier = self.parts.save_supplier({"name": "甲厂" + self.code}, actor="采购")["id"]
        self.product_code = self.code + "-P"
        self.part = {}
        self.quote("2")

    def quote(self, price, supplier=None):
        supplier = supplier or self.supplier
        keys = {key: self.part[key] for key in ("id", "version") if key in self.part}
        self.part = self.parts.save({**keys, "code": self.product_code, "name": "球座", "spec": "Φ27", "supplier_id": supplier,
                                     "price": {"supplier_id": supplier, "unit_price": price}}, actor="采购")

    def pick(self, url=NEW, actions="", *, code=None):
        candidate, = self.client.get("/costs/references/lookup", query_string={
            "q": code or self.product_code,
        }).get_json()["candidates"]
        body = self.editor(url, PICK.replace("PART", json.dumps(candidate)) + actions)
        if not body.get("code"):
            body["code"] = self.code
        return body

    def readonly_prices(self):
        from app.modules.tubes.cost_service import TubeCostService
        from app.modules.tubes.repository import TubeUnitOfWork
        from app.modules.tubes.service import TubeService

        tubes = TubeService(lambda: TubeUnitOfWork(self.service.db_path))
        pricing = TubeCostService(tubes.unit_of_work_factory)
        tube = self.code + "-TUBE"
        key = tubes.save({"code": tube, "tube_type": "普通管", "spec_text": "Φ25×2×12",
                          "weight_mode": "manual", "weight_kg": ".2"}, actor="采购")
        child = self.service.create({"kind": "ball", "code": self.code + "-BALL", "items": [
            {"category": "球头组件", "name": "球座", "amount": "2"}]}, actor="核算")

        def buy(value):
            pricing.save(key, {**pricing.get(key), "material_attribute": "外购", "purchase_price": value}, actor="采购")

        def make(value):
            before = self.service.get(child["id"])
            row = {**before["items"][0], "amount": value}
            self.service.update(child["id"], {"items": [row]}, expected_version=before["version"], actor="核算")

        buy("2")
        return ((tube, buy), (child["code"], make))

    def readonly_pick(self, code, url=NEW, actions=""):
        body = self.pick(url, 'if (!item.category) enter(0,"焊");' + actions, code=code)
        if url == NEW:
            body["code"] = "ARM-" + code
        return body

    def test_tube_and_component_reselection_check_price_even_if_saved_price_matches(self):
        for code, change in self.readonly_prices():
            with self.subTest(code=code):
                initial = self.readonly_pick(code, actions='item.quantity="3";')
                saved = self.post(NEW, initial, 201)["record"]
                url = "/costs/" + saved["id"]
                selected = self.readonly_pick(code, url)
                self.assertEqual(self.post(PREVIEW, selected)["record"]["net_cost"], "10")
                change("7")
                self.post(url, selected, 409)
                self.post(PREVIEW, selected, 409)
                self.assertEqual(self.service.get(saved["id"]), saved)
                self.assertEqual(len(self.service.revisions(saved["id"])), 1)
                # A quantity edit alone uses the stored price, even with exactly the same numbers.
                quantity = self.editor(url, 'items[0].quantity="5";')
                self.assertNotIn("part_price_mode", quantity["items"][0])
                selected_row, = selected["items"]
                self.assertEqual(selected_row.pop("part_price_mode"), "selected")
                self.assertEqual(selected_row["cost_source"], quantity["items"][0]["cost_source"])
                self.assertEqual(self.save(url, quantity)["net_cost"], "10")
                fresh = self.save(url, self.readonly_pick(code, url))
                self.assertEqual((fresh["net_cost"], fresh["minimum_tax_price"]), ("35", "48.13"))
                self.assertNotIn("part_price_mode", fresh["items"][0])

    def test_new_readonly_picks_are_checked_on_preview_and_save(self):
        for code, change in self.readonly_prices():
            with self.subTest(code=code):
                selected = self.readonly_pick(code, actions='item.quantity="3";')
                self.assertEqual(self.post(PREVIEW, selected)["record"]["minimum_tax_price"], "8.25")
                cached = deepcopy(selected)
                self.assertIsNone(cached["items"][0].pop("picked_price_fraction"))
                self.post(PREVIEW, cached, 409)
                self.post(NEW, cached, 409)
                cached["items"][0].pop("part_price_mode")
                self.post(PREVIEW, cached, 409)
                self.post(NEW, cached, 409)
                change("7")
                self.post(PREVIEW, selected, 409)
                self.post(NEW, selected, 409)
                cached = deepcopy(selected)
                cached["items"][0].pop("part_price_mode", None)
                self.post(PREVIEW, cached, 409)
                self.post(NEW, cached, 409)
                forged = deepcopy(selected)
                forged["items"][0].update(part_price_mode="manual", unit_price="0")
                self.post(PREVIEW, forged, 422)
                self.post(NEW, forged, 422)
                self.assertEqual(self.service.list(q=selected["code"])["total"], 0)
                fresh = self.readonly_pick(code, actions='item.quantity="3";')
                self.assertEqual(self.post(PREVIEW, fresh)["record"]["minimum_tax_price"], "28.88")
                self.assertEqual(self.post(NEW, fresh, 201)["record"]["net_cost"], "21")

    def test_estimates_and_copies_keep_existing_readonly_source_boundaries(self):
        for code, change in self.readonly_prices():
            with self.subTest(code=code):
                saved = self.post(NEW, self.readonly_pick(code), 201)["record"]
                url = "/costs/" + saved["id"]
                copied = self.editor(NEW + "?copy=" + saved["id"])
                copied["code"] = saved["code"] + "-COPY"
                self.assertEqual(self.post(PREVIEW, copied)["record"]["net_cost"], "10")
                self.assertEqual(self.post(NEW, copied, 201)["record"]["net_cost"], "10")
                mode = 'import {changeCostMode} from "./static/pages/costing_part_picker.js";'
                park = 'changeCostMode(items[0],"estimate"); items[0].amount="8";'
                reselection = self.readonly_pick(code, url, park)
                change("7")
                # A new copy may not activate an obsolete read-only amount.
                copied["code"] += "-STALE"
                self.post(PREVIEW, copied, 409)
                self.post(NEW, copied, 409)
                if reselection["items"][0]["cost_source"]["kind"] == "component":
                    stale = self.post(PREVIEW, reselection)["record"]
                    self.assertEqual((stale["net_cost"], stale["items"][0]["unit_price"]), ("8", None))
                else:
                    self.post(PREVIEW, reselection, 409)
                    self.post(url, reselection, 409)
                # Merely parking the old number is not a new price selection.
                parked = self.save(url, self.editor(url, mode + park))
                self.assertEqual((parked["net_cost"], parked["items"][0]["unit_price"]), ("8", "2"))
                restored = self.editor(url, mode + 'changeCostMode(items[0],"unit");')
                self.post(PREVIEW, restored, 422)
                self.post(url, restored, 422)
                self.assertEqual(self.service.get(saved["id"]), parked)
                self.assertEqual(self.save(url, self.readonly_pick(code, url))["net_cost"], "35")

    def test_copied_old_readonly_prices_can_be_parked_but_not_forged_or_reactivated(self):
        from app.modules.costing.cost_refresh import CostRefreshService

        mode = 'import {changeCostMode} from "./static/pages/costing_part_picker.js";'
        park = 'changeCostMode(items[0],"estimate"); items[0].amount="8";'
        for code, change in self.readonly_prices():
            with self.subTest(code=code):
                original = self.post(NEW, self.readonly_pick(code), 201)["record"]
                copy = NEW + "?copy=" + original["id"]
                reselected = self.readonly_pick(code, copy, park)
                self.assertNotIn("copy_price_from", reselected["items"][0])
                change("7")
                body = self.editor(copy, mode + park)
                body["code"] = original["code"] + "-COPY"
                self.assertEqual(self.post(PREVIEW, body)["record"]["net_cost"], "8")
                forged = deepcopy(body)
                forged["items"][0]["unit_price"] = "7"
                wrong = deepcopy(body)
                wrong["items"][0]["copy_price_from"]["item_id"] = "a" * 32
                for invalid in (forged, wrong):
                    self.post(PREVIEW, invalid, 409)
                    self.post(NEW, invalid, 409)
                if reselected["items"][0]["cost_source"]["kind"] == "component":
                    reselected["code"] = original["code"] + "-EST"
                    self.assertEqual(self.post(PREVIEW, reselected)["record"]["net_cost"], "8")
                    estimate = self.post(NEW, reselected, 201)["record"]
                    self.assertEqual((estimate["net_cost"], estimate["items"][0]["unit_price"]), ("8", None))
                else:
                    self.post(PREVIEW, reselected, 409)
                    self.post(NEW, reselected, 409)
                saved = self.post(NEW, body, 201)["record"]
                row, = saved["items"]
                self.assertEqual((saved["net_cost"], row["unit_price"], row["quantity"]), ("8", "2", "5"))
                self.assertEqual(row["source_info"], original["items"][0]["source_info"])
                self.assertNotIn("copy_price_from", row)
                plan = CostRefreshService(self.service).preview(saved["id"], version=saved["version"])
                self.assertEqual((plan["estimates"], plan["updated_rows"]), (1, 0))
                # An already parked row can also be copied without repricing.
                second = self.editor(NEW + "?copy=" + saved["id"])
                second["code"] = body["code"] + "-2"
                self.assertEqual(self.post(NEW, second, 201)["record"]["net_cost"], "8")
                url = "/costs/" + saved["id"]
                restored = self.editor(url, mode + 'changeCostMode(items[0],"unit");')
                self.post(PREVIEW, restored, 422)
                self.post(url, restored, 422)
                self.assertEqual(self.service.get(saved["id"]), saved)
                self.assertEqual(self.save(url, self.readonly_pick(code, url))["net_cost"], "35")
                # A changed source sheet cannot certify the old copy form.
                second["code"] += "-STALE"
                self.post(PREVIEW, second, 409)
                self.post(NEW, second, 409)
                self.assertEqual(self.service.get(original["id"]), original)

    def test_copy_can_park_renamed_component_but_requires_a_fresh_pick_to_reactivate(self):
        from app.modules.costing.transfer_service import CostingTransferService

        code, _ = self.readonly_prices()[1]
        original = self.post(NEW, self.readonly_pick(code), 201)["record"]
        source = original["items"][0]["cost_source"]
        copy = NEW + "?copy=" + original["id"]
        mode = 'import {changeCostMode} from "./static/pages/costing_part_picker.js";'
        park = 'changeCostMode(items[0],"estimate"); items[0].amount="8";'
        stale_pick = self.readonly_pick(code, copy, park)
        self.service.update(source["id"], {"code": code + "-R"}, expected_version=1, actor="核算")
        body = self.editor(copy, mode + park)
        body["code"] = original["code"] + "-COPY"
        forged = deepcopy(body)
        forged["items"][0]["supplier"] = "其他供应商"
        for invalid in (forged, stale_pick):
            self.post(PREVIEW, invalid, 409)
            self.post(NEW, invalid, 409)
        self.assertEqual(self.post(PREVIEW, body)["record"]["net_cost"], "8")
        saved = self.post(NEW, body, 201)["record"]
        row, = saved["items"]
        self.assertEqual((saved["net_cost"], row["unit_price"], row["cost_source"]), ("8", "2", source))
        self.assertEqual(row["source_info"]["component_price"], {"version": 1})
        snapshot = CostingTransferService(self.service.db_path).export_snapshot()
        self.assertIn(saved["id"], {record["id"] for record in snapshot["records"]})
        url = "/costs/" + saved["id"]
        restore = self.editor(url, mode + 'changeCostMode(items[0],"unit");')
        self.post(PREVIEW, restore, 409)
        self.post(url, restore, 409)
        self.assertEqual(self.service.get(saved["id"]), saved)
        latest = self.save(url, self.readonly_pick(code + "-R", url))
        self.assertEqual((latest["net_cost"], latest["items"][0]["product_code"]), ("10", code + "-R"))
        self.assertEqual(latest["items"][0]["source_info"]["component_price"], {"version": 2})
        self.assertEqual(self.service.get(original["id"]), original)

    def test_component_estimate_stands_alone_through_missing_and_changed_child_prices(self):
        from io import BytesIO

        from app.modules.costing.cost_refresh import CostRefreshService
        from app.modules.costing.transfer_codec import read_transfer

        code, change = self.readonly_prices()[1]
        selected = self.readonly_pick(code, actions='changeCostMode(item,"estimate");item.amount="20";')
        change("")  # The selected rate disappeared before the first save.
        self.assertEqual(self.post(PREVIEW, selected)["record"]["net_cost"], "20")
        parent = self.post(NEW, selected, 201)["record"]
        url = "/costs/" + parent["id"]
        row, = parent["items"]
        self.assertEqual((row["unit_price"], row["quantity"], row["line_total"]), (None, "5", "20"))
        self.assertNotIn("component_price", row["source_info"])
        self.check_price("20", "27.5", "20", code=parent["code"])
        hold = self.editor(url, 'record.remark="旁注";')
        self.assertEqual(self.save(url, hold)["net_cost"], "20")
        change("7")
        refresh = CostRefreshService(self.service)
        result = refresh.preview(parent["id"], version=2)
        self.assertEqual((result["blocked"], result["estimates"], result["updated_rows"]), ([], 1, 0))
        export = self.client.get("/costs/transfer/export", headers={"Accept": "application/json"})
        self.addCleanup(export.close)
        self.assertEqual(export.status_code, 200)
        ledger = read_transfer(BytesIO(export.data))
        saved, = [s for s in ledger["records"] if s["id"] == parent["id"]]
        self.assertEqual((saved["net_cost"], saved["minimum_tax_price"]), ("20", "27.5"))
        restored = self.save(url, self.readonly_pick(code, url))
        self.assertEqual((restored["net_cost"], restored["minimum_tax_price"]), ("35", "48.13"))
        self.assertEqual(restored["items"][0]["source_info"]["component_price"], {"version": 3})

    def test_copy_unpriced_estimates_after_component_rename_or_tube_deactivation(self):
        from app.modules.costing.cost_refresh import CostRefreshService
        from app.modules.costing.transfer_service import CostingTransferService
        from app.modules.tubes.repository import TubeUnitOfWork
        from app.modules.tubes.service import TubeService

        ball_code, tube_code = self.code + "-BALL", self.code + "-TUBE"
        child = self.service.create({"kind": "ball", "code": ball_code, "items": []}, actor="核算")
        tubes = TubeService(lambda: TubeUnitOfWork(self.service.db_path))
        tube = tubes.save({"code": tube_code, "tube_type": "普通管", "spec_text": "Φ25×2×12",
                           "weight_mode": "manual", "weight_kg": ".2"}, actor="采购")
        totals = []
        for code in (ball_code, tube_code):
            with self.subTest(code=code):
                initial = self.readonly_pick(code, actions='changeCostMode(item,"estimate");item.amount="7";')
                original = self.post(NEW, initial, 201)["record"]
                source = original["items"][0]["cost_source"]
                self.assertIsNone(original["items"][0]["unit_price"])
                if code == ball_code:
                    self.service.update(child["id"], {"code": code + "-R", "items": [
                        {"category": "球头组件", "name": "球座", "amount": "2"},
                    ]}, expected_version=1, actor="核算")
                else:
                    tubes.save({**tubes.get_item(tube), "active": 0}, actor="采购")
                body = self.editor(NEW + "?copy=" + original["id"])
                body["code"] = original["code"] + "-COPY"
                self.assertEqual(self.post(PREVIEW, body)["record"]["net_cost"], "7")
                for invalid in ("stale", "price", "unbound"):
                    request = deepcopy(body)
                    item = request["items"][0]
                    if invalid == "stale":
                        item["copy_price_from"]["version"] += 1
                    elif invalid == "price":
                        item["unit_price"] = "0"
                    else:
                        item.pop("copy_price_from")
                    self.post(PREVIEW, request, 409)
                    self.post(NEW, request, 409)
                saved = self.post(NEW, body, 201)["record"]
                opened = self.service.get(saved["id"])
                row, = opened["items"]
                totals.append(opened["net_cost"])
                self.assertEqual((row["cost_source"], row["unit_price"], row["quantity"]), (source, None, "5"))
                self.assertNotIn("component_price", row["source_info"])
                self.assertNotIn("copy_price_from", row)
                self.assertEqual(CostRefreshService(self.service).preview(saved["id"], version=1)["updated_rows"], 0)
                url = "/costs/" + saved["id"]
                restore = self.editor(url, 'import {changeCostMode} from "./static/pages/costing_part_picker.js";'
                                          'changeCostMode(items[0],"unit");')
                self.post(PREVIEW, restore, 409)
                self.post(url, restore, 409)
                self.assertEqual(self.service.get(saved["id"]), saved)
                self.assertEqual(self.service.get(original["id"]), original)
                if code == ball_code:
                    self.assertEqual(self.save(url, self.readonly_pick(code + "-R", url))["net_cost"], "10")
        transfer = CostingTransferService(self.service.db_path)
        self.assertTrue(transfer.preview(transfer.export_snapshot())["already_imported"])
        check_sample(self, "复制无原价的组件和管件暂估", *totals)

    def test_stale_pick_and_cached_payload_cannot_create_a_sheet(self):
        from app.modules.costing.values import CostingConflict

        selected = self.pick()
        self.assertEqual(selected["items"][0]["unit_price"], "2.0000")
        self.assertEqual(selected["items"][0]["spec"], "Φ27")
        self.assertEqual(selected["items"][0]["product_code"], self.product_code)
        self.assertNotIn("part_code", selected["items"][0])
        self.quote("6")
        self.post(PREVIEW, selected, 409)
        failed = self.post(NEW, selected, 409)
        self.assertIn(self.product_code, json.dumps(failed, ensure_ascii=False))
        cached = deepcopy(selected)
        cached["items"][0].pop("part_price_mode", None)
        self.post(PREVIEW, cached, 409)
        self.post(NEW, cached, 409)
        with self.assertRaises(CostingConflict):
            self.service.create(cached, actor="核算")
        cached["items"][0]["part_price_mode"] = True
        self.post(NEW, cached, 422)
        self.assertEqual(self.service.list(q=self.code)["total"], 0)
        fresh = self.pick()
        self.assertEqual(fresh["items"][0].pop("part_price_mode"), "selected")
        self.assertEqual(self.post(PREVIEW, fresh)["record"]["net_cost"], "30")
        saved = self.post(NEW, fresh, 201)["record"]
        self.assertEqual((saved["net_cost"], saved["minimum_tax_price"]), ("30", "41.25"))

    def test_reselecting_same_source_or_switching_supplier_rechecks_price(self):
        saved = self.post(NEW, self.pick(), 201)["record"]
        url = "/costs/" + saved["id"]
        same = self.pick(url)
        self.quote("6")
        self.post(PREVIEW, same, 409)
        self.post(url, same, 409)
        changed = self.pick(url)
        changed["items"][0].pop("part_price_mode", None)
        self.quote("7")
        self.post(PREVIEW, changed, 409)
        self.post(url, changed, 409)
        other = self.parts.save_supplier({"name": "金城机件厂"}, actor="采购")["id"]
        self.quote("9", other)
        switched = self.pick(url)
        self.quote("10", other)
        self.post(PREVIEW, switched, 409)
        self.post(url, switched, 409)
        self.assertEqual(self.service.get(saved["id"]), saved)
        # An untouched price is still the old snapshot, even in a full editor submission.
        noted = self.save(url, self.editor(url, 'record.remark="核对";'))
        self.assertEqual(noted["items"], saved["items"])
        fresh = self.pick(url)
        self.quote("8")  # A preferred supplier change does not invalidate the selected supplier's quote.
        edited = self.save(url, fresh)
        self.assertEqual(edited["items"][0]["cost_source"]["supplier_id"], str(other))
        self.assertEqual(edited["net_cost"], "50")
        self.assertEqual(len(self.service.revisions(saved["id"])), 3)

    def test_manual_zero_release_and_unpriced_parts_remain_editable(self):
        from app.modules.costing.cost_refresh import CostRefreshService
        from app.modules.costing.transfer_service import CostingTransferService

        zero = self.pick(actions=EDIT + 'setManualUnitPrice(item,"0");')
        self.quote("6")
        self.assertEqual(zero["items"][0]["part_price_mode"], "manual")
        self.assertEqual(self.post(PREVIEW, zero)["record"]["net_cost"], "0")
        saved = self.post(NEW, zero, 201)["record"]
        self.assertEqual(saved["net_cost"], "0")
        url = "/costs/" + saved["id"]
        adjusted = self.save(url, self.editor(url, EDIT + 'setManualUnitPrice(items[0],"2.5");'))
        self.assertEqual(adjusted["net_cost"], "12.5")
        self.assertEqual(adjusted["items"][0]["cost_source"], saved["items"][0]["cost_source"])
        refresh = CostRefreshService(self.service)
        plan = refresh.preview(saved["id"], version=adjusted["version"])
        refresh.confirm(plan["token"], actor="核算", record_id=saved["id"], version=adjusted["version"])
        self.assertEqual(self.service.get(saved["id"])["net_cost"], "30")
        released = self.pick(url, 'import {releaseSource} from "./static/pages/costing_line_pricing.js";'
                                  'releaseSource(item);item.unit_price="3";')
        self.assertNotIn("part_price_mode", released["items"][0])
        standalone = self.save(url, released)
        self.assertNotIn("cost_source", standalone["items"][0])
        self.assertEqual(standalone["net_cost"], "15")
        blank = self.code + "-N"
        self.parts.save({"name": "球座", "code": blank}, actor="采购")
        manual = self.pick(actions='item.unit_price="1.5";', code=blank)
        manual.update(code=self.code + "-NEW")
        manual["items"][0].pop("part_price_mode", None)
        self.assertEqual(self.post(NEW, manual, 201)["record"]["net_cost"], "7.5")
        unbound = self.service.create({"code": self.code + "-OLD", "items": [
            {"name": "球座", "category": "球头组件", "mode": "unit", "product_code": self.product_code, "unit_price": "1", "quantity": "2"},
        ]}, actor="核算")
        self.assertEqual(unbound["net_cost"], "2")
        self.assertNotIn("cost_source", unbound["items"][0])
        self.assertNotIn("part_price_mode", json.dumps(CostingTransferService(self.service.db_path).export_snapshot()))

    def test_estimates_guard_new_picks_and_preserve_parked_prices(self):
        parked = 'changeCostMode(item,"estimate");item.amount="8";'
        old = self.pick(actions=parked)
        self.quote("6")
        self.post(PREVIEW, old, 409)
        self.post(NEW, old, 409)
        current = self.post(NEW, self.pick(actions=parked), 201)["record"]
        self.assertEqual((current["net_cost"], current["items"][0]["unit_price"]), ("8", "6"))
        url = "/costs/" + current["id"]
        self.quote("7")
        restored = self.save(url, self.editor(url, """
import {changeCostMode} from "./static/pages/costing_part_picker.js";
changeCostMode(items[0],"unit");
"""))
        self.assertEqual(restored["net_cost"], "30")
        self.assertEqual(restored["items"][0]["cost_source"], current["items"][0]["cost_source"])

    def test_copy_preserves_saved_price_until_a_new_pick(self):
        saved = self.post(NEW, self.pick(actions=EDIT + 'setManualUnitPrice(item,"0");'), 201)["record"]
        self.quote("6")
        copy = NEW + "?copy=" + saved["id"]
        body = self.editor(copy)
        body.update(code=self.code + "-COPY")
        self.assertEqual(self.post(PREVIEW, body)["record"]["net_cost"], "0")
        copied = self.post(NEW, body, 201)["record"]
        self.assertEqual(copied["net_cost"], "0")
        self.assertNotIn("part_price_mode", copied["items"][0])
        picked = self.pick(copy)
        picked.update(code=self.code + "-PICK")
        self.quote("7")
        self.post(PREVIEW, picked, 409)
        self.post(NEW, picked, 409)
        self.assertEqual(self.service.get(saved["id"]), saved)

    def test_preview_checks_picks_without_rejecting_incomplete_rows(self):
        body = self.pick()
        body["code"] = ""
        incomplete = {"name": "", "mode": "unit", "category": "未", "unit_price": "", "quantity": ""}
        body["items"].insert(0, incomplete)
        draft = self.post(PREVIEW, body)["record"]
        self.assertEqual((draft["status"], draft["known_subtotal"]), ("draft", "10"))
        self.assertEqual(draft["net_cost"], "10")
        self.assertNotIn("part_price_mode", draft["items"][1])
        self.quote("0")
        error = self.post(PREVIEW, body, 409)
        self.assertIn("第 2 项", json.dumps(error, ensure_ascii=False))
        body["items"][1].update(unit_price="", part_price_mode="manual")
        self.assertIsNone(self.post(PREVIEW, body)["record"]["net_cost"])
        self.assertEqual(self.service.list(q=self.code)["total"], 0)
