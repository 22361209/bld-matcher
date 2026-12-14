"""Only actual component references affect cost refresh order and failure propagation."""
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from app.database import connect
from app.modules.costing.business_sync import apply_costing, preview_costing
from app.modules.costing.cost_refresh import CostRefreshService
from app.modules.costing.domain import CostingConflict, CostingValidationError
from app.modules.costing.material_prices import MaterialPriceService
from app.modules.costing.parts_service import PartsService
from app.modules.costing.repository import SQLiteCostingRepository
from app.modules.costing.service import CostingService
from app.modules.costing.transfer_service import CostingTransferService, snapshot_digest
from app.modules.costing.weight_lookup import CostWeightLookup
from app.modules.materials.item_store import upsert_material_item
from app.modules.materials.repository import SQLiteMaterialRepository
from app.modules.tubes.cost_service import TubeCostService
from app.modules.tubes.repository import TubeUnitOfWork
from app.modules.tubes.service import TubeService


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
                         ([], 1, 1, 1))
        self.assertEqual(self.current(left_b, right_a, right_b, parent), [left_b, right_a, right_b, parent])
        self.assertEqual(self.current(left_a)[0]["net_cost"], "6")
        all_rows = self.confirm()
        self.assertEqual((all_rows["blocked"], all_rows["updated_models"]), ([], 4))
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
        self.assertEqual(self.confirm(parent)["updated_models"], 1)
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
                self.assertEqual(proof.pop("projection"), {child["items"][0]["id"]: {"unit_price": "3"}})
        snapshot["digest"] = snapshot_digest(snapshot)
        with self.assertRaisesRegex(CostingValidationError, "制造成本"):
            transfer.preview(snapshot)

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
        self.assertEqual((result["updated_models"], len(result["blocked"])), (0, 3))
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
        left, right = self.make("K301LA", rows[0]), self.make("K301RA", rows[1])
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
            actual = {row["items"][0]["product_code"]: row["net_cost"] for row in self.current(*sheets)}
            self.assertEqual(actual, {"P1": "24.12933", "C440": "32.97"})
            self.assertEqual(self.confirm()["updated_rows"], 0)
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
        self.assertEqual(current["net_cost"], "1")
        row = current["items"][0]
        self.assertEqual((row["product_code"], row["grade_source"]["product_code"]), ("p1", "P1"))
        self.assertFalse(row.get("weight_source"))
        material(id=new_id, active="0")
        material()
        self.assertEqual(len(self.confirm()["blocked"]), 1)
        self.assertEqual(self.current(sheet)[0], current)
        self.assertEqual(CostingTransferService(self.path).export_snapshot()["format_version"], 8)
