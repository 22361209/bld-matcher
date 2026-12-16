"""Only actual component references affect cost refresh order and failure propagation."""
from contextlib import closing
from fractions import Fraction
from functools import partial
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from app.database import connect
from app.modules.costing.business_sync import apply_costing, preview_costing, validate_costing
from app.modules.costing.component_prices import projection_id
from app.modules.costing.cost_refresh import CostRefreshService
from app.modules.costing.domain import CostingConflict, CostingValidationError, calculate_cost
from app.modules.costing.material_prices import MaterialPriceService
from app.modules.costing.parts_service import PartsService
from app.modules.costing.repository import SQLiteCostingRepository
from app.modules.costing.service import CostingService
from app.modules.costing.transfer_codec import read_transfer, transfer_chunks
from app.modules.costing.transfer_service import CostingTransferService, snapshot_digest
from app.modules.costing.values import read_amount
from app.modules.costing.weight_lookup import CostWeightLookup
from app.modules.materials.item_store import upsert_material_item
from app.modules.materials.repository import SQLiteMaterialRepository
from app.modules.tubes.cost_service import TubeCostService
from app.modules.tubes.repository import TubeUnitOfWork
from app.modules.tubes.service import TubeService
from scripts.prepare_costing_baseline import build_baseline
from tests.costing_examples import check_sample
from tests.costing_legacy_projection import legacy_descendant, legacy_projection


def fee(name, amount, category="球头组件"):
    return {"category": category, "name": name, "amount": amount}


def reference(costs, code="A01", kind="part", quantity="1", **changes):
    source, = [r for r in costs.lookup_prices(code) if r["code"] == code and r["cost_source"]["kind"] == kind]
    return {"mode": "unit", "quantity": quantity, "product_code": code, "category": "球头组件",
            "picked_price_fraction": source.get("unit_price_fraction"),
            **{key: source[key] for key in ("name", "supplier", "unit_price", "cost_source", "material_attribute")},
            **changes}


class RefreshDependenciesTest(TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "main.sqlite3"
        connect(self.path).close()
        self.costs = CostingService(self.path)
        self.refresh = CostRefreshService(self.costs)
        self.parts = PartsService(self.path)
        self.supplier = self.parts.save_supplier({"name": "甲厂"}, actor="采购")["id"]
        self.part = {}

    def quote(self, price, supplier=None):
        previous = {key: self.part[key] for key in ("id", "version") if self.part}
        self.part = self.parts.save({**previous, "code": "A01", "name": "外购球头",
                                     "price": {"unit_price": price, "supplier_id": supplier or self.supplier},
                                     "supplier_id": supplier or self.supplier}, actor="采购")

    def make(self, code, *rows, kind="ball", **fields):
        return self.costs.create({"code": code, "kind": kind, "items": list(rows), **fields}, actor="核算")

    def current(self, *sheets):
        return [self.costs.get(sheet["id"]) for sheet in sheets]

    def confirm(self, target=None):
        args = {"record_id": target["id"], "version": target["version"]} if target else {}
        preview = self.refresh.preview(**args)
        self.assertEqual(self.refresh.confirm(preview["token"], actor="确认", **args), preview)
        return preview

    def component(self):
        return self.make("A01", fee("球销", "13"), fee("纸箱", "2", "外包装"),
                         fee("成品运费", "1", "成品运费"), scrap_credit_override=".5")

    def test_unrelated_refresh_preserves_the_carton_basis_of_each_revision(self):
        self.quote("10")
        box = dict(category="外包装", name="箱", mode="package", unit_price="10", units_per_box="2", strap_rate="0.5")
        with patch("app.modules.costing.service.calculate_cost", partial(calculate_cost, use_saved_carton_basis=True)):
            old = self.make("OLD", reference(self.costs), box)
        new = self.make("NEW", reference(self.costs), box)
        self.quote("11")
        self.assertEqual(self.confirm(old)["blocked"], [])
        self.assertEqual(self.confirm()["blocked"], [])
        first, second = self.current(old, new)
        self.assertEqual((first["net_cost"], second["net_cost"]), ("11", "16"))
        for saved, original in ((first, old), (second, new)):
            self.assertEqual(saved["items"][1], original["items"][1])
            self.assertEqual(saved.get("carton_basis"), original.get("carton_basis"))
        self.assertEqual(len(CostingTransferService(self.path).export_snapshot()["revisions"]), 4)

    def test_independent_chains_only_check_and_save_the_selected_document_and_its_dependencies(self):
        self.quote("2")
        left_b = self.make("K402LA", reference(self.costs))
        left_a = self.make("K301LA", reference(self.costs, "K402LA", "component", "2"))
        right_a = self.make("K301RA", reference(self.costs, quantity="3"))
        right_b = self.make("K402RA", reference(self.costs, "K301RA", "component", "2"))
        parent = self.make("ARM", reference(self.costs, "K301LA", "component"),
                           reference(self.costs, "K402RA", "component"), kind="arm")
        self.quote("3")
        target = {"record_id": left_a["id"], "version": left_a["version"]}
        stale = self.refresh.preview(**target)
        left_b = self.costs.update(left_b["id"], {"remark": "核对"}, expected_version=1, actor="同事")
        with self.assertRaises(CostingConflict):
            self.refresh.confirm(stale["token"], actor="确认", **target)
        plan = self.refresh.preview(**target)
        right_b = self.costs.update(right_b["id"], {"remark": "独立"}, expected_version=1, actor="同事")
        changed = self.refresh.confirm(plan["token"], actor="确认", **target)
        self.assertEqual((changed["blocked"], changed["total"], changed["updated_models"], changed["updated_rows"]),
                         ([], 1, 0, 0))
        self.assertEqual(self.current(left_b, right_a, right_b, parent), [left_b, right_a, right_b, parent])
        self.assertEqual(self.current(left_a), [left_a])
        all_rows = self.confirm()
        self.assertEqual((all_rows["blocked"], all_rows["updated_models"]), ([], 5))
        saved = self.current(left_a, right_a, left_b, right_b, parent)
        self.assertEqual([r["net_cost"] for r in saved], ["6", "9", "3", "18", "24"])
        self.assertEqual([r["version"] for r in saved], [2, 2, 3, 3, 2])
        self.assertEqual(self.confirm()["updated_models"], 0)
        self.assertEqual(CostingTransferService(self.path).export_snapshot()["format_version"], 8)

    def test_detail_projection_is_reproducible_without_rewriting_the_child(self):
        self.quote("2")
        child = self.make("BJ", reference(self.costs), fee("外箱", "6", "外包装"))
        parent = self.make("ARM", reference(self.costs, "BJ", "component", "2"), kind="arm")
        self.quote("3")
        legacy_projection(self.costs, parent, child, "3", {child["items"][0]["id"]: {"unit_price": "3"}})
        self.assertEqual(self.current(child), [child])
        transfer = CostingTransferService(self.path)
        snapshot = transfer.export_snapshot()
        self.assertTrue(transfer.preview(snapshot)["already_imported"])
        saved, = self.current(parent)
        self.assertEqual(saved["net_cost"], "6")
        for row in [*snapshot["records"], *(r["after"] for r in snapshot["revisions"])]:
            if row["code"] == "ARM" and row["version"] == 2:
                proof = row["items"][0]["source_info"]["component_price"]
                self.assertEqual(proof["version"], 1)
                changes = {child["items"][0]["id"]: {"unit_price": "3"}}
                self.assertEqual(proof.pop("projection"), projection_id(changes))
                self.assertEqual(row["source_info"].pop("projections"), {projection_id(changes): changes})
        snapshot["digest"] = snapshot_digest(snapshot)
        with self.assertRaisesRegex(CostingValidationError, "制造成本"):
            transfer.preview(snapshot)

    def test_only_full_refresh_fills_a_missing_child_rate_and_replays_its_new_version(self):
        with closing(connect(self.path)) as db:
            upsert_material_item(db, {"model": "8057", "code": "P1", "part": "主板",
                                      "spec_text": "2×300×1000", "pieces": "1"})
            db.commit()
            source, = CostWeightLookup("test", materials=SQLiteMaterialRepository(db)).candidates("P1")
        source.pop("token")
        child = self.make("BALL", {"name": "主板", "mode": "weight", "product_code": "P1",
                                   "category": "球头组件", "weight": source["gross_weight"],
                                   "weight_source": source, "unit_price": "2", "quantity": "1"},
                          scrap_credit_override="0")
        parent = self.make("ARM", reference(self.costs, "BALL", "component"), kind="arm")
        blank = self.costs.update(child["id"], {"items": [dict(child["items"][0], unit_price=None)]},
                                  expected_version=1, actor="核算")
        self.assertIsNone(blank["net_cost"])
        prices = MaterialPriceService(self.costs)
        change = prices.request("SPHC", "5")
        prices.apply(change, prices.preview(change)["digest"], actor="采购")

        for target, filename in ((parent, "detail.sqlite3"), (None, "full.sqlite3")):
            result = self.confirm(target)
            current, priced = self.current(child, parent)
            if target:
                self.assertEqual((len(result["blocked"]), result["updated_models"]), (1, 0))
                self.assertEqual((current, priced), (blank, parent))
            else:
                self.assertEqual((result["blocked"], result["updated_models"]), ([], 2))
                self.assertEqual(current["net_cost"], "23.55")
                self.assertEqual((priced["net_cost"], priced["minimum_tax_price"]), ("23.55", "32.39"))
                self.assertEqual(priced["items"][0]["source_info"]["component_price"], {"version": 3})
                self.assertNotIn("projections", priced["source_info"])
            source_snapshot = CostingTransferService(self.path).export_snapshot()
            receiver = self.path.with_name(filename)
            connect(receiver).close()
            transfer = CostingTransferService(receiver)
            summary = transfer.preview(source_snapshot)
            self.assertTrue(summary["can_apply"])
            transfer.apply(source_snapshot, actor="接入", expected_digest=summary["digest"])
            self.assertEqual(transfer.export_snapshot(), source_snapshot)

    def _legacy_three_levels(self, *, count, quantity):
        leaf = self.make("BALL", fee("球座", "7.2"), dict(
            category="球头组件", name="微调", mode="unit", quantity=quantity, unit_price="8.000000000000000001"))
        inner = reference(self.costs, "BALL", "component")
        middle = self.make("MID", *(dict(inner) for _ in range(count)))
        outer = reference(self.costs, "MID", "component")
        arm = self.make("ARM", *(dict(outer) for _ in range(count)), kind="arm")
        revised = self.costs.update(leaf["id"], {"items": [
            leaf["items"][0], dict(leaf["items"][1], unit_price="8.000000000000000002")
        ]}, expected_version=1, actor="核算")
        legacy_descendant(self.costs, arm)
        self.assertEqual(self.current(leaf, middle), [revised, middle])
        saved, = self.current(arm)
        expected = (Fraction("7.2") + Fraction("8.000000000000000002") * Fraction(quantity)) * count * count
        self.assertEqual(read_amount(saved, "net_cost"), expected)
        return middle, saved

    def test_rebuilt_projection_must_match_the_exact_grandchild_revision(self):
        middle, saved = self._legacy_three_levels(count=1, quantity="0.1")
        self.assertEqual(saved["minimum_tax_price"], "11.01")
        snapshot = CostingTransferService(self.path).export_snapshot()
        recipient = self.path.with_name("target.sqlite3")
        connect(recipient).close()
        transfer = CostingTransferService(recipient)
        self.assertTrue(transfer.preview(snapshot)["can_apply"])
        # Simulate a rewriter truncating both prices and rebuilding every checksum.
        # The projected middle sheet must still agree with BALL v2.
        revision, = [r for r in snapshot["revisions"] if r["record_id"] == saved["id"] and r["version"] == 2]
        parent = revision["after"]
        line, = parent["items"]
        proof = line["source_info"]["component_price"]
        projections = parent["source_info"]["projections"]
        changes = projections.pop(proof["projection"])
        price = changes[middle["items"][0]["id"]]
        self.assertEqual(price["component_price"], {"version": 2})
        self.assertEqual(price.pop("unit_price_fraction"), line.pop("unit_price_fraction"))
        proof["projection"] = projection_id(changes)
        projections[proof["projection"]] = changes
        parent.update(calculate_cost(parent))
        self.assertEqual(parent["minimum_tax_price"], "11")
        damaged = read_transfer(BytesIO(b"".join(transfer_chunks(snapshot))))
        damaged["digest"] = snapshot_digest(damaged)
        with self.assertRaisesRegex(CostingValidationError, "制造成本"):
            transfer.preview(damaged)
        with self.assertRaisesRegex(CostingValidationError, "制造成本"):
            transfer.apply(damaged, expected_digest=damaged["digest"], actor="核算")
        with closing(connect(recipient)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            with self.assertRaisesRegex(CostingValidationError, "制造成本"):
                preview_costing(db, damaged)
            with self.assertRaisesRegex(CostingValidationError, "制造成本"):
                apply_costing(db, damaged, set())
            self.assertEqual(db.total_changes, 0)
        self.assertEqual(CostingService(recipient).list()["total"], 0)

    def test_repeated_500_by_500_component_prices_share_one_transferable_projection(self):
        middle, saved = self._legacy_three_levels(count=500, quantity="0.100000000000000001")
        self.assertEqual(saved["minimum_tax_price"], "2750000.01")
        (key, changes), = saved["source_info"]["projections"].items()
        self.assertEqual(key, projection_id(changes))
        self.assertEqual(set(changes), {row["id"] for row in middle["items"]})
        for line in saved["items"]:
            self.assertEqual(line["source_info"]["component_price"], {"version": 1, "projection": key})
        snapshot = CostingTransferService(self.path).export_snapshot()
        incoming = read_transfer(BytesIO(b"".join(transfer_chunks(snapshot))))
        recipient = self.path.with_name("large.sqlite3")
        connect(recipient).close()
        transfer = CostingTransferService(recipient)
        result = transfer.apply(incoming, actor="核算", expected_digest=snapshot["digest"])
        self.assertEqual((result["records"], result["revisions"]), (3, 5))
        self.assertEqual(CostingService(recipient).get(saved["id"]), saved)
        self.assertEqual(transfer.export_snapshot()["digest"], snapshot["digest"])
        # Both prices are already equal to the legacy projection. Only the
        # committed middle revision can replace the historical evidence.
        plan = self.confirm()
        self.assertEqual((plan["updated_models"], plan["updated_rows"], plan["blocked"]), (2, 1000, []))
        updated, = self.current(saved)
        self.assertEqual(read_amount(updated, "net_cost"), read_amount(saved, "net_cost"))
        self.assertNotIn("projections", updated["source_info"])
        for line in updated["items"]:
            self.assertEqual(line["source_info"]["component_price"], {"version": 2})
        self.assertEqual(CostingTransferService(self.path).export_snapshot()["revisions"][:5], snapshot["revisions"])

    def test_normalized_duplicate_child_checks_each_line_mode_even_when_the_price_is_cached(self):
        ref = dict(category="球头组件", name="球头", component=True, mode="unit", product_code="BALL", quantity="1")
        snapshot = build_baseline(dict(batch="核对", actor="核算", date="2026-12-14T08:00:00+08:00", sheets=[
            dict(code="BALL", kind="ball", items=[fee("球销", "10")], expected_net=10, expected_manufacturing=10),
            dict(code="ARM", kind="arm", items=[ref, dict(ref)], expected_net=20, expected_manufacturing=20),
        ]))
        transfer = CostingTransferService(self.path)
        self.assertTrue(transfer.preview(snapshot)["can_apply"])
        for index in (0, 1):
            damaged = read_transfer(BytesIO(b"".join(transfer_chunks(snapshot))))
            arm, = [r for r in damaged["records"] if r["code"] == "ARM"]
            arm["items"][index].update(mode="estimate", estimate_mode="unit", amount="1")
            arm.update(calculate_cost(arm))
            damaged["digest"] = snapshot_digest(damaged)
            with self.subTest(index=index), self.assertRaises(CostingValidationError):
                transfer.preview(damaged)

    def test_one_way_reference_uses_the_childs_projected_price(self):
        self.quote("2")
        left = self.make("K301LA", reference(self.costs))
        right = self.make("K301RA", reference(self.costs, "K301LA", "component", "2"))
        parent = self.make("ARM", reference(self.costs, "K301RA", "component"), kind="arm")
        self.quote("3")
        plan = self.confirm()
        self.assertEqual(plan["updated_models"], 3)
        self.assertEqual([r["code"] for r in plan["details"]], ["K301LA", "K301RA", "ARM"])
        self.assertEqual([r["net_cost"] for r in self.current(left, right, parent)], ["3", "6", "6"])

    def test_two_valid_histories_cannot_merge_into_a_cycle_and_damaged_graphs_cannot_reprice_parents(self):
        self.quote("2")
        a, b = self.make("K301LA", fee("球销", 2)), self.make("K402LA", fee("球销", 2))
        ar = self.make("K301RA", reference(self.costs))
        br = self.make("K402RA", reference(self.costs))
        parent = self.make("ARM", reference(self.costs, "K301LA", "component"), reference(self.costs), kind="arm")
        other = self.make("NORMAL", reference(self.costs))
        remote = self.path.with_name("remote.sqlite3")
        connect(remote).close()
        transfer = CostingTransferService(remote)
        base = CostingTransferService(self.path).export_snapshot()
        transfer.apply(base, expected_digest=base["digest"], actor="同步")
        for costs, target, child in ((self.costs, a, b), (CostingService(remote), b, a)):
            costs.update(target["id"], {"items": [reference(costs, child["code"], "component")]},
                         expected_version=target["version"], actor="核算")
        local = CostingTransferService(self.path)
        before_merge = local.export_snapshot()
        incoming = transfer.export_snapshot()
        with closing(connect(self.path)) as conn, conn:
            with self.assertRaisesRegex(CostingValidationError, "循环"):
                preview_costing(conn, incoming)
            conn.execute("BEGIN IMMEDIATE")
            with self.assertRaisesRegex(CostingValidationError, "循环"):
                apply_costing(conn, incoming, set())
            self.assertEqual(conn.total_changes, 0)
        self.assertEqual(local.export_snapshot(), before_merge)
        self.assertEqual(transfer.export_snapshot(), incoming)

        # Feed the refresh planner a damaged graph without ever saving an invalid ledger.
        incoming_b = next(r for r in incoming["records"] if r["id"] == b["id"])
        damaged = [incoming_b if r["id"] == b["id"] else r for r in before_merge["records"]]
        self.quote("4")
        before = self.current(a, b, parent)
        with patch.object(SQLiteCostingRepository, "list", return_value=damaged):
            result = self.confirm()
        self.assertEqual((result["updated_models"], len(result["blocked"])), (3, 3))
        self.assertEqual({issue["codes"] for issue in result["blocked"]}, {"K301LA", "K402LA", "ARM"})
        self.assertTrue(all("循环" in issue["reason"] for issue in result["blocked"]))
        self.assertEqual(self.current(*before), before)
        self.assertEqual([r["net_cost"] for r in self.current(ar, br, other)], ["4", "4", "4"])

    def test_same_code_purchased_and_manufactured_prices_stay_independent_even_during_estimates(self):
        self.quote("11")
        component = self.component()
        self.assertEqual(component["net_cost"], "15.5")
        left = self.make("K301LA", reference(self.costs, quantity="2"), kind="arm")
        right = self.make("K301RA", reference(self.costs, kind="component"), kind="arm")
        self.assertEqual((left["net_cost"], right["net_cost"]), ("22", "12.5"))
        sources = [r["items"][0]["cost_source"] for r in (left, right)]
        for record, amount in ((left, "8"), (right, "0")):
            self.costs.update(record["id"], {"items": [{**record["items"][0], "mode": "estimate", "amount": amount}]},
                              expected_version=record["version"], actor="核算")
            if record is left:
                self.assertEqual(self.current(right), [right])
        parked = self.current(left, right)
        self.assertEqual([r["net_cost"] for r in parked], ["8", "0"])
        plan = self.confirm()
        self.assertEqual((plan["estimates"], plan["blocked"], plan["updated_rows"]), (2, [], 0))
        self.assertEqual(self.current(*parked), parked)
        for record in parked:
            self.costs.update(record["id"], {"items": [{**record["items"][0], "mode": "unit"}]},
                              expected_version=record["version"], actor="核算")
            if record is parked[0]:
                self.assertEqual(self.current(right), [parked[1]])
        restored = self.current(left, right)
        self.assertEqual([r["net_cost"] for r in restored], ["22", "12.5"])
        self.quote("12")
        self.assertEqual(self.confirm(restored[1])["updated_rows"], 0)
        self.assertEqual(self.current(*restored), restored)
        self.assertEqual(self.confirm(restored[0])["updated_rows"], 1)
        saved = self.current(left, right)
        self.assertEqual([r["net_cost"] for r in saved], ["24", "12.5"])
        self.assertEqual([r["items"][0]["cost_source"] for r in saved], sources)
        self.assertEqual([r["items"][0]["quantity"] for r in saved], ["2", "1"])
        self.assertEqual(CostingTransferService(self.path).export_snapshot()["format_version"], 8)

    def test_disabled_tube_cannot_use_a_same_code_component_and_invalidates_its_ancestors(self):
        self.quote("11")
        self.component()
        tubes = TubeService(lambda: TubeUnitOfWork(self.path))
        prices = TubeCostService(tubes.unit_of_work_factory)
        key = tubes.save({"code": "A01", "tube_type": "普通管", "spec_text": "Φ25×2×12",
                          "weight_mode": "manual", "weight_kg": ".2"}, actor="采购")
        prices.save(key, {**prices.get(key), "purchase_price": "11"}, actor="采购")
        tube = self.make("K402LA", reference(self.costs, kind="tube"))
        independent = self.make("K402RA", reference(self.costs))
        mid = self.make("MID", reference(self.costs, "K402LA", "component"), reference(self.costs))
        top = self.make("ARM", reference(self.costs, "MID", "component", "2"), kind="arm")
        other = self.make("OTHER", reference(self.costs, kind="component"), reference(self.costs))
        self.assertEqual(other["net_cost"], "23.5")
        self.quote("13")
        tubes.save({**tubes.get_item(key), "active": 0}, actor="采购")
        before = self.current(tube, mid, top)
        result = self.confirm(top)
        self.assertEqual((result["updated_models"], len(result["blocked"])), (0, 0))
        plan = self.confirm()
        self.assertEqual((plan["updated_models"], len(plan["blocked"])), (2, 3))
        self.assertEqual({issue["codes"] for issue in plan["blocked"]}, {"K402LA", "MID", "ARM"})
        self.assertEqual(self.current(*before), before)
        self.assertEqual([r["net_cost"] for r in self.current(other, independent)], ["25.5", "13"])

    def test_suppliers_follow_each_binding_when_the_preferred_supplier_switches(self):
        self.quote("11")
        left = self.make("K301LA", reference(self.costs, quantity="2"))
        supplier = self.parts.save_supplier({"name": "乙厂"}, actor="采购")["id"]
        self.quote("7", supplier)
        right = self.make("K301RA", reference(self.costs))
        self.quote("10", supplier)
        self.quote("13")
        self.assertEqual(self.confirm()["updated_rows"], 2)
        saved = self.current(left, right)
        self.assertEqual([r["net_cost"] for r in saved], ["26", "10"])
        self.assertEqual([r["items"][0]["supplier"] for r in saved], ["甲厂", "乙厂"])
        self.assertEqual([r["items"][0]["cost_source"] for r in (left, right)],
                         [r["items"][0]["cost_source"] for r in saved])
        self.assertEqual(self.confirm()["updated_models"], 0)

    def test_same_code_grade_and_price_do_not_merge_distinct_stamping_sources(self):
        with closing(connect(self.path)) as conn:
            for model in ("8057", "8058"):
                upsert_material_item(conn, {"model": model, "part": "主板", "code": "P1", "material_grade": "SPHC",
                                            "spec_text": "2×300×1000", "pieces": "1"})
            conn.commit()
            lookup = CostWeightLookup("test", materials=SQLiteMaterialRepository(conn))
            rows = [{"mode": "weight", "name": "主板", "product_code": "P1", "weight_choice": candidate["token"],
                     "category": "球头组件", "unit_price": "5", "quantity": "1"}
                    for candidate in lookup.candidates("P1", "stamping")]
            lookup.apply(rows)
        self.assertNotEqual(rows[0]["weight_source"]["source_id"], rows[1]["weight_source"]["source_id"])
        left = self.make("K301LA", rows[0], scrap_credit_override="0")
        right = self.make("K301RA", rows[1], scrap_credit_override="0")
        self.quote("2")
        parent = self.make("TOP", reference(self.costs, "K301LA", "component"), reference(self.costs))
        self.quote("4")
        prices = MaterialPriceService(self.costs)
        request = prices.request("SPHC", "5")
        prices.apply(request, prices.preview(request)["digest"], actor="采购")
        plan = self.confirm()
        self.assertEqual((plan["updated_models"], plan["blocked"]), (1, []))
        self.assertEqual(self.current(left, right), [left, right])
        self.assertEqual(self.current(parent)[0]["net_cost"], "27.55")
        request = prices.request("SPHC", "6")
        prices.apply(request, prices.preview(request)["digest"], actor="采购")
        plan = self.confirm()
        self.assertEqual((plan["updated_models"], plan["blocked"]), (3, []))
        saved = self.current(left, right, parent)
        self.assertEqual([r["net_cost"] for r in saved], ["28.26", "28.26", "32.26"])
        self.assertEqual([r["items"][0]["weight_source"] for r in saved[:2]],
                         [r["items"][0]["weight_source"] for r in (left, right)])
        self.assertEqual([r["items"][0]["weight_source"]["source_id"] for r in saved[:2]],
                         [r["weight_source"]["source_id"] for r in rows])

    def test_stampings_update_each_document_from_its_own_grade(self):
        with closing(connect(self.path)) as conn, conn:
            for code, grade in (("P1", "SPHC"), ("C440", "SAPH440")):
                upsert_material_item(conn, {"model": "8057", "part": "主板", "code": code, "material_grade": grade,
                                            "spec_text": "2×300×1000", "pieces": "1"})
        prices = MaterialPriceService(self.costs)
        for grade, value in (("SPHC", "5.123"), ("SAPH440", "7")):
            request = prices.request(grade, value)
            prices.apply(request, prices.preview(request)["digest"], actor="采购")
        for index, codes in enumerate((("P1", "C440"), ("C440", "P1"))):
            sheets = [self.make("K8057" + hand + "AB"[index],
                                {"mode": "weight", "product_code": code, "name": "主板", "category": "焊接组件",
                                 "weight": "4.71", "quantity": "1", "unit_price": "3", "scrap_expected": True}, kind="arm")
                      for hand, code in zip("LR", codes)]
            result = self.confirm(sheets[index])
            self.assertEqual((result["updated_rows"], result["blocked"]), (1, []))
            self.assertEqual(self.current(sheets[1 - index]), [sheets[1 - index]])
            self.assertEqual(self.confirm()["updated_rows"], 1)
            updated = self.current(*sheets)
            actual = {row["items"][0]["product_code"]: row["calculated_cost"] for row in updated}
            self.assertEqual(actual, {"P1": "24.12933", "C440": "32.97"})
            self.assertEqual({row["items"][0]["product_code"]: row["net_cost"] for row in updated}, actual)
            self.assertTrue(all(row["scrap_credit"] is None for row in updated))
            self.assertEqual(self.confirm()["updated_rows"], 0)
        self.assertEqual(CostingTransferService(self.path).export_snapshot()["format_version"], 8)

    def test_detail_reads_only_saved_component_versions_and_never_binds_a_descendant(self):
        def material(**options):
            with closing(connect(self.path)) as conn, conn:
                return upsert_material_item(conn, dict(model="8057", part="主板", code="P1",
                                                       spec_text="2×300×1000", pieces="1") | options)

        def rate(price):
            prices = MaterialPriceService(self.costs)
            change = prices.request("SPHC", price)
            prices.apply(change, prices.preview(change)["digest"], actor="采购")

        original = material()
        leaf = self.make("BUSH", dict(name="主板", category="衬套组件", mode="weight", weight="1",
                                      unit_price="3", product_code="P1", scrap_expected=True),
                         fee("待录", None), fee("运费", "5", "成品运费"), kind="bushing", scrap_credit_override="0")
        mid = self.make("BALL", reference(self.costs, "BUSH", "component"), fee("箱", "2", "外包装"))
        top = self.make("ARM", reference(self.costs, "BALL", "component"), kind="arm")
        rate("5.123")
        for target in (top, mid):
            plan = self.confirm(target)
            self.assertEqual((plan["blocked"], plan["details"]), ([], []))
        self.assertEqual(self.current(leaf, mid, top), [leaf, mid, top])

        first = self.confirm(leaf)
        self.assertIn("首次绑定材料 P1", first["details"][0]["rows"][0]["source"])
        bound, = self.current(leaf)
        self.assertTrue(bound["items"][0]["grade_source"]["source_id"])
        self.assertEqual(self.confirm(top)["updated_rows"], 0)
        material(id=original, active="0")
        material(spec_text="4×300×1000")
        rate("8")
        self.assertEqual(len(self.confirm(bound)["blocked"]), 1)
        self.assertEqual(self.confirm(mid)["updated_rows"], 1)
        self.assertEqual(self.confirm(top)["updated_rows"], 1)
        child, middle, arm = self.current(leaf, mid, top)
        self.assertEqual(child, bound)
        self.assertEqual([r["net_cost"] for r in (child, middle, arm)], ["10.123", "7.123", "5.123"])
        for row in (middle, arm):
            self.assertEqual(row["items"][0]["source_info"]["component_price"], {"version": 2})
            self.assertNotIn("projections", row["source_info"])
        self.assertEqual(len(self.confirm()["blocked"]), 3)
        self.assertEqual(CostingTransferService(self.path).export_snapshot()["format_version"], 8)

    def test_equal_price_replacement_requires_a_new_preview_and_never_replaces_a_confirmed_identity(self):
        def material(**fields):
            with closing(connect(self.path)) as conn, conn:
                return upsert_material_item(conn, {"model": "8057", "part": "主板", "code": "P1",
                                                    "material_grade": "SPHC", "spec_text": "2×300×1000",
                                                    "pieces": "1", **fields})

        old_id = material()
        prices = MaterialPriceService(self.costs)
        change = prices.request("SPHC", "5")
        prices.apply(change, prices.preview(change)["digest"], actor="采购")
        sheet = self.make("K8057LA", {"mode": "weight", "product_code": "p1", "name": "主板",
                                     "category": "焊接组件", "weight": ".2", "unit_price": "3", "scrap_expected": True}, kind="arm")
        old = self.refresh.preview()
        self.assertEqual(old["updated_rows"], 1)
        material(id=old_id, active="0")
        new_id = material()
        with self.assertRaises(CostingConflict):
            self.refresh.confirm(old["token"], actor="确认")
        self.assertEqual(self.current(sheet)[0], sheet)
        self.assertEqual(self.confirm()["updated_rows"], 1)
        current, = self.current(sheet)
        self.assertEqual((current["calculated_cost"], current["net_cost"]), ("1", "1"))
        row = current["items"][0]
        self.assertEqual((row["product_code"], row["grade_source"]["product_code"]), ("p1", "P1"))
        self.assertFalse(row.get("weight_source"))
        material(id=new_id, active="0")
        material()
        self.assertEqual(len(self.confirm()["blocked"]), 1)
        self.assertEqual(self.current(sheet)[0], current)
        self.assertEqual(CostingTransferService(self.path).export_snapshot()["format_version"], 8)

    def test_copied_estimate_keeps_projected_history_only_while_bound(self):
        _, arm = self._legacy_three_levels(count=1, quantity="0.1")
        line = arm["items"][0]
        parked = dict(line, mode="estimate", estimate_mode="unit", amount="7",
                      copy_price_from={"id": arm["id"], "version": arm["version"], "item_id": line["id"]},
                      picked_price_fraction=line["unit_price_fraction"], part_price_mode="selected")
        for field in ("id", "source_info", "unit_price_fraction"):
            parked.pop(field)
        copied = self.make("COPY", parked, kind="arm")
        self.assertEqual(copied["net_cost"], "7")
        self.assertEqual(copied["source_info"], arm["source_info"])
        copy = self.costs.update(copied["id"], {"remark": "保留"}, expected_version=1, actor="核算")
        self.assertEqual(copy["source_info"], arm["source_info"])
        changed = self.costs.update(copy["id"], {"items": [fee("手工", "3")]}, expected_version=2, actor="核算")
        self.assertEqual(changed["source_info"], {})
        transfer = CostingTransferService(self.path)
        self.assertTrue(transfer.preview(transfer.export_snapshot())["already_imported"])

    def test_sync_blocks_only_changes_using_a_conflicting_projected_descendant(self):
        leaf = self.make("C1", fee("球销", "8"))
        middle = self.make("B1", reference(self.costs, "C1", "component"))
        arm = self.make("A1", reference(self.costs, "B1", "component"), kind="arm")
        remote = self.path.with_name("target.sqlite3")
        connect(remote).close()
        source, target = CostingTransferService(self.path), CostingTransferService(remote)
        common = source.export_snapshot()
        target.apply(common, actor="接入", expected_digest=common["digest"])
        receiver = CostingService(remote)
        for service, price in ((self.costs, "9"), (receiver, "10")):
            service.update(leaf["id"], {"items": [fee("球销", price)]}, expected_version=1, actor="编辑")
        legacy_descendant(self.costs, arm)
        self.assertEqual(self.current(middle), [middle])
        self.assertEqual(self.current(arm)[0]["net_cost"], "9")
        self.make("OTHER", fee("球销", "1"))
        incoming = read_transfer(BytesIO(b"".join(transfer_chunks(source.export_snapshot()))))
        with closing(connect(remote)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            preview = preview_costing(db, incoming)
            self.assertEqual({row["label"] for row in preview["conflicts"]}, {"C1", "A1"})
            self.assertEqual([row["label"] for row in preview["rows"]], ["OTHER"])
            result = apply_costing(db, incoming, set())
            self.assertEqual((result["new"], result["updated"], result["conflict"]), (1, 0, 2))
        self.assertEqual(receiver.get(arm["id"]), arm)
        self.assertEqual(receiver.get(leaf["id"])["net_cost"], "10")
        self.assertEqual(len(target.export_snapshot()["records"]), 4)
        with closing(connect(remote)) as db:
            self.assertEqual(preview_costing(db, incoming)["counts"]["unchanged"], 2)

    def test_newer_receiver_with_shared_descendant_history_can_keep_an_older_projection(self):
        leaf = self.make("C1", fee("球销", "8"))
        self.make("B1", reference(self.costs, "C1", "component"))
        arm = self.make("A1", reference(self.costs, "B1", "component"), kind="arm")
        self.costs.update(leaf["id"], {"items": [fee("球销", "9")]}, expected_version=1, actor="编辑")
        remote = self.path.with_name("target.sqlite3")
        connect(remote).close()
        source, target = CostingTransferService(self.path), CostingTransferService(remote)
        common = source.export_snapshot()
        target.apply(common, actor="接入", expected_digest=common["digest"])
        receiver = CostingService(remote)
        receiver.update(leaf["id"], {"items": [fee("球销", "10")]}, expected_version=2, actor="编辑")
        legacy_descendant(self.costs, arm)
        incoming = source.export_snapshot()
        with closing(connect(remote)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            result = apply_costing(db, incoming, set())
            self.assertEqual((result["stale"], result["updated"], result["conflict"]), (1, 1, 0))
        self.assertEqual(receiver.get(arm["id"])["net_cost"], "9")
        self.assertEqual(receiver.get(leaf["id"])["net_cost"], "10")
        self.assertTrue(target.preview(target.export_snapshot())["already_imported"])

    def _clone_receiver(self):
        remote = self.path.with_name("target.sqlite3")
        connect(remote).close()
        common = CostingTransferService(self.path).export_snapshot()
        CostingTransferService(remote).apply(common, actor="接入", expected_digest=common["digest"])
        return CostingService(remote)

    def _merge(self, receiver, *, conflicts, accepted):
        snapshot = CostingTransferService(self.path).export_snapshot()
        with patch("app.modules.costing.transfer_rows.MEMORY_BYTES", 1):
            incoming = validate_costing(read_transfer(BytesIO(b"".join(transfer_chunks(snapshot)))))
            with closing(connect(receiver.db_path)) as db, db:
                db.execute("BEGIN IMMEDIATE")
                preview = preview_costing(db, incoming)
                self.assertEqual({row["label"] for row in preview["conflicts"]}, conflicts)
                self.assertEqual({row["label"] for row in preview["rows"]}, accepted)
                result = apply_costing(db, incoming, set())
                self.assertEqual(result, preview["counts"])
                self.assertEqual(preview_costing(db, incoming)["rows"], [])
            target = CostingTransferService(receiver.db_path)
            self.assertTrue(target.preview(target.export_snapshot())["already_imported"])
        return result

    def test_parent_fee_uses_shared_price_before_child_fork(self):
        leaf = self.make("C1", fee("球销", "8"))
        arm = self.make("A1", reference(self.costs, "C1", "component"), fee("工费", "2"), kind="arm")
        receiver = self._clone_receiver()
        updated = self.costs.update(arm["id"], {"items": [arm["items"][0], fee("工费", "3")]},
                                    expected_version=1, actor="核算")
        for service, price in ((self.costs, "9"), (receiver, "10")):
            service.update(leaf["id"], {"items": [fee("球销", price)]}, expected_version=1, actor="编辑")
        result = self._merge(receiver, conflicts={"C1"}, accepted={"A1"})
        self.assertEqual(receiver.get(arm["id"]), updated)
        check_sample(self, "父单沿用共同版本而子单后续分叉", result["updated"], result["conflict"],
                     receiver.get(arm["id"])["net_cost"], receiver.get(leaf["id"])["net_cost"])

    def test_shared_projection_survives_later_fork_but_conflicting_intermediate_price_does_not(self):
        leaf = self.make("C1", fee("球销", "8"))
        self.make("B1", reference(self.costs, "C1", "component"))
        safe, blocked = [self.make(code, reference(self.costs, "B1", "component"), kind="arm")
                         for code in ("SAFE", "BLOCKED")]
        self.costs.update(leaf["id"], {"items": [fee("球销", "9")]}, expected_version=1, actor="编辑")
        receiver = self._clone_receiver()
        legacy_descendant(self.costs, safe)  # Project through B1 using the shared C1 v2.
        for service, price in ((self.costs, "10"), (receiver, "11")):
            service.update(leaf["id"], {"items": [fee("球销", price)]}, expected_version=2, actor="编辑")
        legacy_descendant(self.costs, blocked)  # Only this intermediate revision uses the conflicting C1 v3.
        self.costs.update(blocked["id"], {"items": [fee("工费", "2")]}, expected_version=2, actor="编辑")
        self._merge(receiver, conflicts={"C1", "BLOCKED"}, accepted={"SAFE"})
        self.assertEqual(receiver.get(safe["id"])["net_cost"], "9")
        self.assertEqual(receiver.get(blocked["id"]), blocked)
        self.assertEqual(receiver.get(leaf["id"])["net_cost"], "11")

    def test_parked_prices_need_shared_history_and_missing_proof_cannot_cross_a_fork(self):
        leaf = self.make("C1", fee("球销", "8"))
        receiver = self._clone_receiver()

        def parked():
            return reference(self.costs, "C1", "component", mode="estimate", estimate_mode="unit", amount="7")

        safe = self.make("SAFE", parked(), kind="arm")
        for service, name in ((self.costs, "甲"), (receiver, "乙")):
            service.update(leaf["id"], {"name": name}, expected_version=1, actor="编辑")
        # Both prices are 8, but the latest source revision is different.
        self.make("FORK", parked(), kind="arm")
        copy, _ = self.costs.copy_draft(safe["id"], self.costs.category_catalog())
        self.make("MIXED", parked(), copy["items"][0], kind="arm")
        self.make("NO-PRICE", {**parked(), "unit_price": None}, kind="arm")
        self._merge(receiver, conflicts={"C1", "FORK", "MIXED", "NO-PRICE"}, accepted={"SAFE"})
        self.assertEqual(receiver.get(safe["id"])["net_cost"], "7")
