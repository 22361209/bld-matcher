"""A pending migration is not a component price, even with plausible old amounts."""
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
from app.modules.costing.values import CostingConflict, CostingValidationError
from app.modules.costing.weight_lookup import CostWeightLookup
from app.modules.materials.item_store import upsert_material_item
from app.modules.materials.repository import SQLiteMaterialRepository
from app.platform.stamping_references import current_stamping_source_ids


class MigrationComponentGuardTest(TestCase):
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
                record = dict(sheet, **(metadata or {"migration": {"pending": True}}))
                self.assertTrue(work.repository.update(record, expected_version=sheet["version"]))
            work.commit()
        return record

    def test_no_candidate_or_direct_pick_even_when_same_code_purchase_is_available(self):
        child = self.make("C01")
        selected = self.selected("C01")
        pending = self.mark(child)
        self.assertIsNone(manufacturing_cost(pending))
        self.assertEqual(self.costs.lookup_prices("C01"), [])
        parts = PartsService(self.path)
        supplier = parts.save_supplier({"name": "甲厂"}, actor="采购")["id"]
        parts.save({"code": "C01", "name": "外购件", "supplier_id": supplier,
                    "price": {"supplier_id": supplier, "unit_price": "8"}}, actor="采购")
        alternative, = self.costs.lookup_prices("C01")
        self.assertEqual(alternative["cost_source"]["kind"], "part")
        for row in (selected, dict(selected, mode="estimate", estimate_mode="unit", amount="7", unit_price=None)):
            data = {"code": "INVALID", "kind": "arm", "items": [row]}
            with self.assertRaisesRegex(CostingConflict, "待核"):
                self.costs.preview(data)
            with self.assertRaisesRegex(CostingConflict, "待核"):
                self.costs.create(data, actor="核算")
        self.assertEqual(self.costs.list(q="INVALID")["total"], 0)
        estimate = self.make("EST", {"mode": "estimate", "amount": "7", "category": "球头组件",
                                     "product_code": "C01", "name": "手填暂估"})
        self.assertEqual((estimate["net_cost"], manufacturing_cost(estimate)), ("7", "7"))

    def test_pending_records_do_not_hide_eligible_matches_beyond_the_first_page(self):
        self.mark(*(self.make(f"PART{i:02}") for i in range(20)))
        self.make("PART20")
        self.assertEqual([row["code"] for row in self.costs.lookup_prices("PART")], ["PART20"])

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
        self.mark(current, migration={"pending": False})
        held = self.make("HELD", row, kind="arm")
        evidence = dict(source, source_id="unverified")
        pending = self.mark(held, migration={"pending": True, "lines": [{"original": {"weight_source": evidence}}]})
        prices = MaterialPriceService(self.costs)
        change = prices.request("SPHC", "5")
        prices.apply(change, prices.preview(change)["digest"], actor="采购")
        result = self.refresh.confirm(self.refresh.preview()["token"], actor="核算")
        self.assertEqual([r["codes"] for r in result["blocked"]], ["HELD"])
        self.assertEqual([r["code"] for r in result["details"]], ["LIVE"])
        updated = self.costs.get(current["id"])
        self.assertEqual(updated["items"][0]["unit_price"], "5")
        self.assertNotIn("migration", updated)
        with SQLiteCostingUnitOfWork(self.path) as work:
            self.assertEqual(current_stamping_source_ids(work.connection), {source["source_id"]})
            self.assertEqual(work.repository.get(held["id"]), pending)

    def test_saved_price_and_estimate_copy_cannot_skip_a_child_review(self):
        child = self.make("C01")
        selected = self.selected("C01")
        parent = self.make("P01", selected, kind="arm")
        row, = parent["items"]
        self.mark(child)
        for changes in ({"remark": "只改备注"}, {"items": [dict(row, quantity="2")]}):
            with self.assertRaisesRegex(CostingConflict, "待核"):
                self.costs.preview(changes, previous=parent)
            with self.assertRaisesRegex(CostingConflict, "待核"):
                self.costs.update(parent["id"], changes, expected_version=1, actor="核算")
        parked = dict(selected, mode="estimate", estimate_mode="unit", amount="7",
                      copy_price_from={"id": parent["id"], "version": 1, "item_id": row["id"]})
        with self.assertRaisesRegex(CostingConflict, "待核"):
            self.make("COPY", parked, kind="arm")
        self.assertEqual(self.costs.get(parent["id"]), parent)
        self.assertEqual(len(self.costs.revisions(parent["id"])), 1)

    def test_a_pending_original_cannot_supply_an_estimate_copy_even_from_an_eligible_child(self):
        self.make("C01")
        selected = self.selected("C01")
        original = self.make("P01", selected, kind="arm")
        self.mark(original)
        reference = {"id": original["id"], "version": 1, "item_id": original["items"][0]["id"]}
        parked = dict(selected, mode="estimate", estimate_mode="unit", amount="7", copy_price_from=reference)
        with self.assertRaisesRegex(CostingConflict, "待核"):
            self.make("COPY", parked, kind="arm")
        # A fresh estimate on the same eligible source is unaffected.
        parked.pop("copy_price_from")
        self.assertEqual(self.make("NORMAL", parked, kind="arm")["net_cost"], "7")

    def test_refresh_blocks_all_ancestors_but_other_targets_can_update(self):
        leaf = self.make("SUB")
        middle = self.make("MID", self.selected("SUB"))
        parent = self.make("TOP", self.selected("MID"), kind="arm")
        other = self.make("OTHER")
        target = self.make("TARGET", self.selected("OTHER"), kind="arm")
        self.mark(target, migration_review={"basis": "旧版核准记录"})
        self.costs.update(other["id"], {"items": [dict(other["items"][0], unit_price="5")]},
                          expected_version=1, actor="核算")
        stale = self.refresh.preview()
        self.mark(leaf)
        with self.assertRaises(CostingConflict):
            self.refresh.confirm(stale["token"], actor="核算")
        for scope in ({"record_id": parent["id"], "version": 1}, {}):
            plan = self.refresh.preview(**scope)
            self.assertEqual({item["codes"] for item in plan["blocked"]}, {"SUB", "MID", "TOP"})
            self.assertEqual(plan["updated_models"], 0 if scope else 1)
            self.refresh.confirm(plan["token"], actor="核算", **scope)
        self.assertEqual([self.costs.get(s["id"]) for s in (middle, parent)], [middle, parent])
        updated = self.costs.get(target["id"])
        self.assertEqual((updated["version"], updated["net_cost"]), (2, "10"))
        self.assertNotIn("migration_review", updated)
        self.assertNotIn("migration", updated)

    def test_sync_rejects_pending_revision_even_with_valid_projection_or_parked_binding(self):
        child = self.make("C01")
        row = self.selected("C01")
        parent = self.make("ARM", row, kind="arm")
        key = child["id"]
        identities = {(key, child["code"], row["cost_source"]["origin"])}
        history = {key: [{"after": dict(child, migration={"pending": True})}]}
        with self.assertRaisesRegex(CostingValidationError, "待核"):
            check_component_prices(parent, history, identities)
        parked = self.make("PARK", dict(row, mode="estimate", estimate_mode="unit", unit_price=None, amount="7"))
        with self.assertRaisesRegex(CostingValidationError, "待核"):
            check_component_prices(parked, history, identities)
        changes = {child["items"][0]["id"]: {"unit_price": "4"}}
        token = projection_id(changes)
        parent.update(version=2, source_info={"projections": {token: changes}})
        proof = parent["items"][0]["source_info"]["component_price"]
        proof["projection"] = token
        history[key].append({"after": dict(child, version=2)})
        with self.assertRaisesRegex(CostingValidationError, "待核"):
            check_component_prices(parent, history, identities)
        proof["version"] = 2
        self.assertEqual(check_component_prices(parent, history, identities), {(key, 2)})
