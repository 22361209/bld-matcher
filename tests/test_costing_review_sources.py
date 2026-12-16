"""Component prices use recorded amounts. Estimates carry only a source annotation."""
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from app.database import connect
from app.modules.costing.component_prices import check_component_prices, projection_id
from app.modules.costing.cost_basis import manufacturing_cost
from app.modules.costing.cost_refresh import CostRefreshService
from app.modules.costing.material_prices import MaterialPriceService
from app.modules.costing.parts_service import PartsService
from app.modules.costing.repository import SQLiteCostingUnitOfWork
from app.modules.costing.service import CostingService
from app.modules.costing.transfer_service import CostingTransferService
from app.modules.costing.values import CostingConflict, CostingValidationError
from app.modules.costing.weight_lookup import CostWeightLookup
from app.modules.materials.item_store import upsert_material_item
from app.modules.materials.repository import SQLiteMaterialRepository
from app.platform.stamping_references import current_stamping_source_ids


class IncompleteComponentGuardTest(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "test.sqlite3"
        connect(self.path).close()
        self.costs = CostingService(self.path)
        self.refresh = CostRefreshService(self.costs)

    def make(self, code, row=None, kind="ball"):
        row = row or {"name": "球销", "category": "球头组件", "mode": "weight", "weight": "2", "unit_price": "4"}
        return self.costs.create({"code": code, "kind": kind, "items": [row]}, actor="核算")

    def selected(self, code):
        picked, = [c for c in self.costs.lookup_prices(code) if c["code"] == code]
        return {"mode": "unit", "quantity": "1", "name": picked["name"], "product_code": code,
                "unit_price": picked["unit_price"], "cost_source": picked["cost_source"],
                "category": "球头组件", "picked_price_fraction": picked.get("unit_price_fraction")}

    def mark(self, *sheets, **metadata):
        # Only a fixture can forge this stale state. Leave the saved prices and
        # revision numbers intact to exercise the fast paths used on a normal edit.
        with SQLiteCostingUnitOfWork(self.path, write=True) as work:
            for sheet in sheets:
                record = dict(sheet, **(metadata or {"credit_required": True}))
                self.assertTrue(work.repository.update(record, expected_version=sheet["version"]))
            work.commit()
        return record

    def test_component_and_purchase_remain_distinct_without_a_recorded_scrap_credit(self):
        child = self.make("C01")
        selected = self.selected("C01")
        pending = self.mark(child)
        self.assertEqual(manufacturing_cost(pending), "8")
        parts = PartsService(self.path)
        supplier = parts.save_supplier({"name": "甲厂"}, actor="采购")["id"]
        parts.save({"code": "C01", "name": "外购件", "supplier_id": supplier,
                    "price": {"supplier_id": supplier, "unit_price": "8"}}, actor="采购")
        candidates = {row["cost_source"]["kind"]: row for row in self.costs.lookup_prices("C01")}
        self.assertEqual(set(candidates), {"component", "part"})
        self.assertEqual(candidates["component"]["unit_price"], "8")
        active = self.make("P01", selected, kind="arm")
        self.assertEqual(active["items"][0]["cost_source"], selected["cost_source"])
        self.assertEqual(active["net_cost"], "8")
        with self.assertRaises(CostingConflict):
            self.make("INVALID", dict(selected, unit_price="0"), kind="arm")

    def test_surface_only_and_partial_component_choose_the_recorded_manufacturing_amount(self):
        child = self.make("SURF", {"category": "本体表面处理", "name": "电泳", "amount": "5"})
        self.assertEqual(self.selected("SURF")["unit_price"], "5")
        self.costs.update(child["id"], {"items": [
            dict(child["items"][0], review_note="待确认"),
            {"name": "球座", "category": "球头组件", "amount": ""},
            {"name": "运费", "category": "成品运费", "amount": "4"},
        ]}, expected_version=1, actor="核算")
        active = self.make("P01", self.selected("SURF"), kind="arm")
        self.assertEqual((active["net_cost"], active["minimum_tax_price"]), ("5", "6.88"))
        CostingTransferService(self.path).export_snapshot()

    def test_pending_records_do_not_hide_eligible_matches_beyond_the_first_page(self):
        for i in range(20):
            self.make(f"PART{i:02}", {"name": "球座", "category": "球头组件", "amount": ""})
        self.make("PART20")
        matches = self.costs.lookup_prices("PART")
        self.assertEqual((matches[0]["code"], matches[0]["unit_price"]), ("PART20", "8"))
        self.assertTrue(all(row["unit_price"] == "" for row in matches[1:]))
        for i in range(11):
            self.make(f"PART-B{i:02}", {"name": "胶套", "category": "衬套组件", "amount": "3"}, kind="bushing")
        self.assertEqual(sum(1 for row in self.costs.lookup_prices("PART") if row["unit_price"]), 12)
        unpriced = self.selected("PART00")
        self.assertEqual(unpriced["unit_price"], "")
        with self.assertRaises(CostingConflict):
            self.make("INVALID", unpriced, kind="arm")

    def test_later_child_review_does_not_invalidate_an_archived_unpriced_estimate(self):
        child = self.make("BALL", {"name": "球座", "category": "球头组件", "amount": ""})
        parked = dict(self.selected("BALL"), mode="estimate", estimate_mode="unit", amount="20")
        parent = self.make("ARM", parked, kind="arm")
        self.assertEqual((parent["net_cost"], parent["minimum_tax_price"]), ("20", "27.5"))
        self.costs.update(parent["id"], {"items": [{"name": "本体", "category": "焊接组件", "amount": "10"}]},
                          expected_version=1, actor="核算")
        self.costs.update(child["id"], {"items": [dict(child["items"][0], amount="5", review_note="待核")]},
                          expected_version=1, actor="核算")
        ledger = CostingTransferService(self.path).export_snapshot()
        original, = [r["after"] for r in ledger["revisions"] if r["record_id"] == parent["id"] and r["version"] == 1]
        self.assertEqual(original, parent)

    def test_pending_weight_evidence_never_binds_material_or_changes_an_active_reference(self):
        with closing(connect(self.path)) as db:
            upsert_material_item(db, {"model": "8057", "code": "P1", "part": "主板", "net_weight": "3",
                                      "spec_text": "2×300×1000", "pieces": "1"})
            db.commit()
            source, = CostWeightLookup("test", materials=SQLiteMaterialRepository(db)).candidates("P1")
        source.pop("token")
        row = {"category": "焊接组件", "name": "主板", "product_code": "P1", "mode": "weight",
               "weight": source["gross_weight"], "unit_price": "4", "scrap_expected": True}
        current = self.make("LIVE", dict(row, weight_source=source), kind="arm")
        self.mark(current, intake={"header": {}})
        held = self.make("HELD", row, kind="arm")
        evidence = dict(source, source_id="unverified")
        self.mark(held, intake={"header": {"weight_source": evidence}})
        prices = MaterialPriceService(self.costs)
        change = prices.request("SPHC", "5")
        prices.apply(change, prices.preview(change)["digest"], actor="采购")
        result = self.refresh.confirm(self.refresh.preview()["token"], actor="核算")
        self.assertEqual(result["blocked"], [])
        self.assertIn("LIVE", [r["code"] for r in result["details"]])
        self.assertEqual(self.costs.get(held["id"])["minimum_tax_price"], "32.39")
        updated = self.costs.get(current["id"])
        self.assertEqual(updated["items"][0]["unit_price"], "5")
        self.assertNotIn("migration", updated)
        with SQLiteCostingUnitOfWork(self.path) as work:
            self.assertEqual(current_stamping_source_ids(work.connection), {source["source_id"]})
            self.assertIsNone(work.repository.get(held["id"])["items"][0]["weight_source"])

    def test_saved_snapshot_and_estimate_copy_survive_loss_of_current_component_price(self):
        child = self.make("C01")
        selected = self.selected("C01")
        parent = self.make("P01", selected, kind="arm")
        row, = parent["items"]
        self.costs.update(child["id"], {"items": [dict(child["items"][0], unit_price=None)]},
                          expected_version=1, actor="核算")
        self.assertEqual(self.selected("C01")["unit_price"], "")
        with self.assertRaises(CostingConflict):
            self.make("STALE", selected, kind="arm")
        parked = dict(selected, mode="estimate", estimate_mode="unit", amount="7",
                      copy_price_from={"id": parent["id"], "version": 1, "item_id": row["id"]})
        self.assertEqual(self.make("COPY", parked, kind="arm")["net_cost"], "7")
        for changes, expected in (({"remark": "只改备注"}, "8"), ({"items": [dict(row, quantity="2")]}, "16")):
            self.assertEqual(self.costs.preview(changes, previous=parent)["net_cost"], expected)
            parent = self.costs.update(parent["id"], changes, expected_version=parent["version"], actor="核算")
            self.assertEqual(parent["net_cost"], expected)
        self.assertEqual(len(self.costs.revisions(parent["id"])), 3)
        CostingTransferService(self.path).export_snapshot()

    def test_copy_of_a_review_sheet_still_requires_the_exact_original_line(self):
        self.make("C01")
        selected = self.selected("C01")
        original = self.make("P01", selected, kind="arm")
        self.mark(original)
        reference = {"id": original["id"], "version": 1, "item_id": original["items"][0]["id"]}
        parked = dict(selected, mode="estimate", estimate_mode="unit", amount="7", copy_price_from=reference)
        self.assertEqual(self.make("COPY", parked, kind="arm")["net_cost"], "7")
        with self.assertRaises(CostingConflict):
            self.make("BAD", dict(parked, copy_price_from=dict(reference, item_id="0" * 32)), kind="arm")
        # A fresh estimate on the same eligible source is unaffected.
        parked.pop("copy_price_from")
        self.assertEqual(self.make("NORMAL", parked, kind="arm")["net_cost"], "7")

    def test_refresh_blocks_all_ancestors_but_other_targets_can_update(self):
        leaf = self.make("SUB")
        middle = self.make("MID", self.selected("SUB"))
        parent = self.make("TOP", self.selected("MID"), kind="arm")
        other = self.make("OTHER")
        target = self.make("TARGET", self.selected("OTHER"), kind="arm")
        self.mark(target, intake={"header": {}})
        self.costs.update(other["id"], {"items": [dict(other["items"][0], unit_price="5")]},
                          expected_version=1, actor="核算")
        stale = self.refresh.preview()
        self.costs.update(leaf["id"], {"items": [dict(leaf["items"][0], unit_price=None)]},
                          expected_version=1, actor="核算")
        with self.assertRaises(CostingConflict):
            self.refresh.confirm(stale["token"], actor="核算")
        for scope, blocked in (({"record_id": parent["id"], "version": 1}, set()),
                               ({"record_id": middle["id"], "version": 1}, {"MID"}),
                               ({}, {"MID", "TOP"})):
            plan = self.refresh.preview(**scope)
            self.assertEqual({item["codes"] for item in plan["blocked"]}, blocked)
            self.assertEqual(plan["updated_models"], 0 if scope else 1)
            self.refresh.confirm(plan["token"], actor="核算", **scope)
        self.assertEqual([self.costs.get(s["id"]) for s in (middle, parent)], [middle, parent])
        updated = self.costs.get(target["id"])
        self.assertEqual((updated["version"], updated["net_cost"]), (2, "10"))
        self.assertNotIn("intake", updated)
        self.assertNotIn("migration", updated)

    def test_replay_checks_identity_and_exact_projected_amount_independently_of_review_notes(self):
        child = self.make("C01")
        row = self.selected("C01")
        parent = self.make("ARM", row, kind="arm")
        key = child["id"]
        identities = {(key, child["code"], row["cost_source"]["origin"])}
        history = {key: [{"after": dict(child, credit_required=True)}]}
        self.assertEqual(check_component_prices(parent, history, identities), {(key, 1)})
        parked = self.make("PARK", dict(row, mode="estimate", estimate_mode="unit", unit_price=None, amount="7"))
        self.assertEqual(check_component_prices(parked, history, identities), {(key, None)})
        with self.assertRaisesRegex(CostingValidationError, "历史不符"):
            check_component_prices(parked, history, set())
        changes = {child["items"][0]["id"]: {"unit_price": "4"}}
        token = projection_id(changes)
        parent.update(version=2, source_info={"projections": {token: changes}})
        proof = parent["items"][0]["source_info"]["component_price"]
        proof["projection"] = token
        history[key].append({"after": dict(child, version=2)})
        self.assertEqual(check_component_prices(parent, history, identities), {(key, 1)})
        proof["version"] = 2
        self.assertEqual(check_component_prices(parent, history, identities), {(key, 2)})
        changes[child["items"][0]["id"]]["unit_price"] = "4.000000000000000001"
        proof["projection"] = projection_id(changes)
        parent["source_info"]["projections"] = {proof["projection"]: changes}
        with self.assertRaisesRegex(CostingValidationError, "制造成本不一致"):
            check_component_prices(parent, history, identities)

    def test_projection_cannot_blank_a_repriced_row_and_rely_on_another_amount(self):
        child = self.make("C01")
        parent = self.make("ARM", self.selected("C01"), kind="arm")
        child = self.costs.update(child["id"], {"items": [
            child["items"][0], {"name": "球座", "category": "球头组件", "amount": "8"},
        ]}, expected_version=1, actor="核算")
        changes = {child["items"][0]["id"]: {"unit_price": ""}}
        token = projection_id(changes)
        parent.update(version=2, source_info={"projections": {token: changes}})
        row, = parent["items"]
        row["source_info"]["component_price"] = {"version": 2, "projection": token}
        history = {child["id"]: list(reversed(self.costs.revisions(child["id"])))}
        identities = {(child["id"], child["code"], row["cost_source"]["origin"])}
        with self.assertRaisesRegex(CostingValidationError, "调价明细缺少单价"):
            check_component_prices(parent, history, identities)
