"""End-to-end amount, binding and graph refresh invariants in a temporary main database."""
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from tests.costing_legacy_projection import legacy_projection

from app.database import connect
from app.modules.costing.cost_basis import manufacturing_cost
from app.modules.costing.cost_refresh import CostRefreshService
from app.modules.costing.domain import CostingConflict, CostingValidationError
from app.modules.costing.line_categories import CATEGORY_ROLES
from app.modules.costing.parts_service import PartsService
from app.modules.costing.service import CostingService
from app.modules.costing.transfer_service import CostingTransferService, snapshot_digest
from app.modules.tubes.cost_service import TubeCostService
from app.modules.tubes.repository import TubeUnitOfWork
from app.modules.tubes.service import TubeService


def fee(category, name, amount):
    return {"category": category, "name": name, "amount": amount}


class PriceSourcesTest(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "main.sqlite3"
        connect(path).close()
        self.costs = CostingService(path)
        self.refresh = CostRefreshService(self.costs)
        self.parts = PartsService(path)
        self.supplier = self.parts.save_supplier({"name": "长河"}, actor="采购")["id"]
        self.other = self.parts.save_supplier({"name": "金城"}, actor="采购")["id"]
        self.part = {}
        self.quote("2")

    def quote(self, price, supplier=None, **changes):
        data = {key: self.part[key] for key in ("id", "version") if key in self.part}
        self.part = self.parts.save({**data, "code": "X12", "name": "球座",
                                    "price": {"supplier_id": supplier or self.supplier, "unit_price": price},
                                    **changes}, actor="采购")

    def row(self, code="X12", kind="part", quantity="1", **overrides):
        candidate, = [row for row in self.costs.lookup_prices(code) if row["cost_source"]["kind"] == kind]
        return {"name": candidate["name"], "supplier": candidate["supplier"], "category": "球头组件",
                "mode": "unit", "product_code": code, "cost_source": candidate["cost_source"],
                "picked_price_fraction": candidate.get("unit_price_fraction"),
                "unit_price": candidate["unit_price"], "quantity": quantity, **overrides}

    def sheet(self, code, rows, **fields):
        return self.costs.create({"code": code, "items": rows, **fields}, actor="核算")

    def current(self, sheet):
        return self.costs.get(sheet["id"])

    def update(self, sheet, **data):
        return self.costs.update(sheet["id"], data, expected_version=sheet["version"], actor="编辑")

    def apply(self, sheet=None):
        args = {"record_id": sheet["id"], "version": sheet["version"]} if sheet else {}
        preview = self.refresh.preview(**args)
        result = self.refresh.confirm(preview["token"], actor="核算", **args)
        self.assertEqual(preview, result)
        return result

    def component(self):
        return self.sheet("X12", [
            self.row(quantity="5"), fee("球头组件", "焊接工费", "2"), fee("球头组件", "电泳", "1"),
            fee("内包装", "内袋", ".1"), fee("外包装", "外箱", ".2"),
            fee("包装公共工费", "包装工费", ".3"), fee("成品运费", "成品运费", ".5"),
        ], kind="ball", scrap_credit_override=".5", suggested_tax_price_override="150")

    def test_same_number_and_manufacturing_cost_never_include_child_delivery_or_sale_price(self):
        component = self.component()
        self.assertEqual((component["calculated_cost"], component["net_cost"], component["minimum_tax_price"]),
                         ("14.1", "13.6", "18.7"))
        self.assertEqual(manufacturing_cost(component), "12.5")
        part, child = self.row(), self.row(kind="component", quantity="2")
        self.assertEqual((part["unit_price"], child["unit_price"]), ("2.0000", "12.5"))
        arm = self.sheet("ARM", [part, child, fee("外包装", "外箱", 1), fee("成品运费", "成品运费", 2)])
        self.assertEqual((arm["net_cost"], manufacturing_cost(arm)), ("30", "27"))
        self.quote("7", self.other, supplier_id=self.other)
        self.assertEqual(self.apply()["updated_models"], 0)
        self.quote("3")
        self.assertEqual(self.current(arm), arm)
        self.assertEqual(self.current(component), component)
        self.assertEqual(self.apply()["updated_rows"], 3)
        updated = self.current(arm)
        self.assertEqual([r["unit_price"] for r in updated["items"][:2]], ["3", "17.5"])
        self.assertEqual(updated["net_cost"], "41")
        changed = self.current(component)
        self.assertEqual((changed["net_cost"], changed["minimum_tax_price"], changed["suggested_tax_price"]),
                         ("18.6", "25.58", "150"))
        self.assertEqual(self.apply()["updated_models"], 0)
        self.assertEqual(len(self.costs.revisions(arm["id"])), 2)

    def test_detail_uses_saved_child_then_all_writes_three_real_versions(self):
        child = self.component()
        mid = self.sheet("MID", [self.row(kind="component"), fee("衬套组件", "镀锌", 1),
                                 fee("成品运费", "成品运费", 20)], kind="bushing")
        top = self.sheet("TOP", [self.row("MID", "component", "2", category="衬套组件")])
        self.assertEqual(top["net_cost"], "27")
        self.quote("3")
        stale = self.refresh.preview()
        self.assertEqual(self.apply(top)["updated_models"], 0)
        self.assertEqual([self.current(r) for r in (child, mid, top)], [child, mid, top])
        plan = self.refresh.confirm(stale["token"], actor="核算")
        self.assertEqual(plan["updated_models"], 3)
        self.assertEqual((self.current(mid)["net_cost"], self.current(top)["net_cost"]), ("38.5", "37"))
        for row in (self.current(mid), self.current(top)):
            self.assertEqual(row["version"], 2)
            self.assertEqual(row["items"][0]["source_info"]["component_price"], {"version": 2})
            self.assertNotIn("projections", row["source_info"])
        with self.assertRaises(CostingConflict):
            self.refresh.confirm(stale["token"], actor="核算")
        self.assertEqual(len(CostingTransferService(self.costs.db_path).export_snapshot()["revisions"]), 6)

    def test_estimate_is_an_entire_line_for_every_category_and_survives_repricing(self):
        rows = [{**fee(group, group, "1.5"), "mode": "estimate", "quantity": "9"} for group in CATEGORY_ROLES]
        rows += [self.row(mode="estimate", amount="0", quantity="10"), self.row()]
        sheet = self.sheet("ARM", rows)
        self.assertEqual(sheet["net_cost"], "15.5")
        self.quote("3")
        self.assertEqual(self.apply()["estimates"], 10)
        new = self.current(sheet)
        self.assertEqual(new["net_cost"], "16.5")
        self.assertEqual(new["items"][:-1], sheet["items"][:-1])
        self.assertIsNone(self.sheet("PENDING", [self.row(mode="estimate")])["net_cost"])

    def test_estimated_eight_stays_whole_until_three_piece_usage_resumes(self):
        sheet = self.sheet("ARM", [self.row(quantity="3")])
        initial = sheet["items"][0]
        self.assertEqual(initial["line_total"], "6")
        parked = self.update(sheet, items=[{**initial, "mode": "estimate", "amount": "8"}])
        self.quote("4")
        self.assertEqual(self.apply()["estimates"], 1)
        self.assertEqual(self.current(sheet), parked)
        self.assertEqual(parked["net_cost"], "8")
        restored = self.update(parked, items=[{**parked["items"][0], "mode": "unit"}])
        self.assertEqual((restored["net_cost"], restored["items"][0]["quantity"]), ("6", "3"))
        self.assertEqual(restored["items"][0]["cost_source"], initial["cost_source"])
        self.assertEqual(self.apply()["updated_rows"], 1)
        self.assertEqual(self.current(sheet)["net_cost"], "12")

    def test_component_uses_categories_only_and_rejects_cycles_and_forged_prices(self):
        original = self.component()
        line = self.row(kind="component")
        with self.assertRaises(CostingConflict):
            self.sheet("FAKE", [{**line, "unit_price": "0"}])
        estimate = self.sheet("PARK", [{**line, "unit_price": "0", "mode": "estimate", "amount": "1"}])
        parked, = estimate["items"]
        self.assertEqual((estimate["net_cost"], parked["unit_price"]), ("1", None))
        self.assertEqual(parked["cost_source"], line["cost_source"])
        self.assertNotIn("component_price", parked["source_info"])
        with self.assertRaises((CostingValidationError, CostingConflict)):
            self.update(estimate, items=[{**parked, "mode": "unit", "unit_price": "0"}])
        other = self.sheet("MID", [line], kind="bushing")
        with self.assertRaisesRegex(CostingValidationError, "循环"):
            self.update(original, items=[self.row("MID", "component")])
        self.assertEqual(self.current(original), original)
        renamed = self.update(original, items=[{**row, "name": "改名不改变归属"} for row in original["items"]])
        self.assertEqual((renamed["net_cost"], manufacturing_cost(renamed)), ("13.6", "12.5"))
        self.assertEqual(self.row(kind="component")["unit_price"], "12.5")
        self.assertFalse(self.apply()["blocked"])
        self.assertEqual(self.current(other), other)

    def test_selected_supplier_is_stable_and_explicit_release_survives_a_metadata_edit(self):
        arm = self.sheet("ARM", [self.row()])
        released = self.update(arm, items=[{**arm["items"][0], "cost_source": None}])
        self.assertNotIn("cost_source", released["items"][0])
        self.quote("4")
        self.assertTrue(self.apply()["reviews"])
        self.assertEqual(self.current(released), released)

    def test_unrelated_edit_does_not_fetch_new_prices_and_stale_confirmation_changes_nothing(self):
        self.component()
        arm = self.sheet("ARM", [self.row(), self.row(kind="component")])
        self.quote("3")
        saved = self.update(arm, remark="核对")
        self.assertEqual(saved["items"], arm["items"])
        plan = self.refresh.preview()
        self.quote("4")
        with self.assertRaises(CostingConflict):
            self.refresh.confirm(plan["token"], actor="核算")
        self.assertEqual(self.current(saved), saved)

    def test_detail_refresh_only_revises_the_requested_sheet_and_remains_exportable(self):
        child = self.sheet("X12", [fee("球头组件", "球座", 2)], kind="ball")
        left = self.sheet("K301LA", [self.row(kind="component", quantity="2")])
        right = self.sheet("K301RA", [self.row(kind="component", quantity="3")])
        snapshot = CostingTransferService(self.costs.db_path).export_snapshot()
        original = {r["id"]: r for r in snapshot["records"]}
        obsolete = deepcopy(snapshot)
        bad = next(r for r in obsolete["records"] if r["id"] == left["id"])
        bad["pair"] = {"id": "a" * 32, "peer_id": right["id"]}
        next(r for r in obsolete["revisions"] if r["record_id"] == left["id"])["after"] = bad
        obsolete["digest"] = snapshot_digest(obsolete)
        path = self.costs.db_path.with_name("imported.sqlite3")
        connect(path).close()
        transfer = CostingTransferService(path)
        with self.assertRaises(CostingValidationError):
            transfer.apply(obsolete, expected_digest=obsolete["digest"], actor="导入")
        self.assertEqual(CostingService(path).list()["total"], 0)
        transfer.apply(snapshot, expected_digest=snapshot["digest"], actor="导入")
        self.costs = CostingService(path)
        self.refresh = CostRefreshService(self.costs)
        self.update(child, items=[fee("球头组件", "球座", 4)])
        plan = self.apply(left)
        self.assertEqual((plan["total"], plan["updated_models"], plan["updated_rows"], plan["blocked"]), (1, 1, 1, []))
        self.assertEqual(self.current(left)["net_cost"], "8")
        self.assertEqual(self.current(right), right)
        self.assertEqual(len(self.costs.revisions(right["id"])), 1)
        exported = transfer.export_snapshot()
        self.assertEqual(exported["format_version"], 8)
        current = {r["id"]: r for r in exported["records"]}
        self.assertEqual(current[right["id"]], original[right["id"]])
        self.assertNotIn("pair", current[left["id"]])
        self.assertNotIn("pair_kind", current[left["id"]]["items"][0])
        self.assertNotIn("peer_item_id", current[left["id"]]["items"][0])
        self.assertEqual(self.costs.revisions(left["id"])[0]["before"], original[left["id"]])
        self.assertEqual(self.apply()["updated_models"], 1)
        self.assertEqual(self.current(right)["net_cost"], "12")
        self.assertEqual(self.current(left)["version"], 2)
        self.assertEqual(self.apply()["updated_models"], 0)
        self.assertEqual(transfer.export_snapshot()["format_version"], 8)

    def test_releasing_a_source_does_not_change_other_sheets_with_the_same_binding(self):
        arm = self.sheet("K301LA", [self.row()])
        other = self.sheet("K301RA", [self.row()])
        released = self.update(arm, items=[{**arm["items"][0], "cost_source": None}])
        self.assertNotIn("cost_source", released["items"][0])
        self.assertEqual(self.current(other), other)
        self.quote("4")
        self.assertEqual(self.apply()["updated_rows"], 1)
        self.assertEqual(self.current(arm), released)
        self.assertEqual(self.current(other)["net_cost"], "4")
        self.assertEqual(self.current(other)["items"][0]["cost_source"], other["items"][0]["cost_source"])

    def test_child_conversion_with_the_same_code_blocks_misclassified_repricing(self):
        child = self.component()
        top = self.sheet("TOP", [self.row(kind="component")])
        self.update(child, kind="bushing", items=[fee("衬套组件", "内管", "29")])
        self.assertTrue(self.apply()["blocked"])
        self.assertEqual(self.current(top), top)

    def test_reactivating_an_estimate_requires_the_correct_reference_amount(self):
        child = self.component()
        arm = self.sheet("ARM", [self.row(kind="component", mode="estimate", amount="4")])
        self.update(child, items=[fee("球头组件", "球销", "18")])
        row = arm["items"][0]
        with self.assertRaises(CostingValidationError):
            self.update(arm, items=[{**row, "mode": "unit"}])
        fresh = self.row(kind="component", id=row["id"])
        saved = self.update(arm, items=[fresh])
        self.assertEqual(saved["net_cost"], "17.5")

    def test_component_version_follows_the_validated_price_only(self):
        self.component()
        fake = {"component_price": {"version": 99}}
        parent = self.sheet("ARM", [self.row(kind="component", source_info=fake, **fake)])
        row, = parent["items"]
        self.assertEqual(row["source_info"], {"component_price": {"version": 1}})
        for index, edit in enumerate((
                {"mode": "estimate", "unit_price": "", "amount": "3"},
                {"cost_source": None, "unit_price": "4"},
                self.row(),
        )):
            source = self.sheet("CHECK" + str(index), [self.row(kind="component")])
            changed = self.update(source, items=[{**source["items"][0], **edit, "source_info": fake}])
            self.assertNotIn("component_price", changed["items"][0]["source_info"])
            self.assertEqual(self.costs.revisions(source["id"])[0]["before"], source)
        CostingTransferService(self.costs.db_path).export_snapshot()

    def test_copy_can_park_a_projected_price_without_claiming_the_child_was_updated(self):
        child = self.component()
        arm = self.sheet("ARM", [self.row(kind="component")])
        self.quote("3")
        legacy_projection(self.costs, arm, child, "17.5", {child["items"][0]["id"]: {"unit_price": "3"}})
        projected = self.current(arm)["items"][0]
        self.assertEqual(projected["unit_price"], "17.5")
        self.assertIn("projection", projected["source_info"]["component_price"])
        draft, _ = self.costs.copy_draft(arm["id"], self.costs.category_catalog())
        draft["code"] = "COPY"
        draft["items"][0].update(mode="estimate", estimate_mode="unit", amount="9")
        saved = self.costs.create(draft, actor="核算")
        self.assertEqual(saved["net_cost"], "9")
        self.assertEqual(saved["items"][0]["source_info"], projected["source_info"])
        self.assertEqual(self.current(child), child)
        CostingTransferService(self.costs.db_path).export_snapshot()

    def test_transferred_estimate_cannot_reactivate_a_foreign_price(self):
        tubes = TubeService(lambda: TubeUnitOfWork(self.costs.db_path))
        tube = tubes.save(dict(code="KA123", tube_type="普通管", spec_text="Φ25×2×12",
                               weight_mode="manual", weight_kg=".2"), actor="采购")
        pricing = TubeCostService(tubes.unit_of_work_factory)
        pricing.save(tube, dict(pricing.get(tube), material_attribute="外购", purchase_price="1.25"), actor="采购")
        sheets = [self.sheet(f"ARM-{kind}", [self.row(code, kind, mode="estimate", estimate_mode="unit",
                                                       quantity="3", amount="2.2")])
                  for code, kind in (("X12", "part"), ("KA123", "tube"))]
        snapshot = CostingTransferService(self.costs.db_path).export_snapshot()
        path = self.costs.db_path.parent / "other.sqlite3"
        connect(path).close()
        transfer = CostingTransferService(path)
        malformed = deepcopy(snapshot)
        for row in [*malformed["records"], *(revision["after"] for revision in malformed["revisions"])]:
            row["items"][0]["mode"] = " estimate "
        malformed["digest"] = snapshot_digest(malformed)
        with self.assertRaises(CostingValidationError):
            transfer.preview(malformed)
        transfer.apply(snapshot, actor="核算", expected_digest=snapshot["digest"])
        receiver = CostingService(path)
        for saved in sheets:
            with self.subTest(code=saved["code"]):
                before = receiver.get(saved["id"])
                self.assertEqual(before["net_cost"], "2.2")
                with self.assertRaisesRegex(CostingConflict, "其他资料库"):
                    receiver.update(saved["id"], {"items": [{**before["items"][0], "mode": "unit"}]},
                                    expected_version=1, actor="核算")
                self.assertEqual(receiver.get(saved["id"]), before)
                self.assertEqual(len(receiver.revisions(saved["id"])), 1)

    def test_all_sheets_covers_more_than_a_full_page_and_does_not_touch_other_amounts(self):
        purchased = self.row(quantity="2")
        parked = self.row(mode="estimate", amount="4.20", quantity="7")
        rows = [purchased, parked,
                {"mode": "weight", "category": "本体表面处理", "name": "电泳",
                 "product_code": "X12", "weight": "2", "unit_price": "0.5"},
                {"mode": "freight", "category": "成品运费", "name": "运费", "weight": "3", "unit_price": "0.4"},
                {"mode": "package", "category": "外包装", "name": "纸箱", "units_per_box": "4",
                 "unit_price": "8", "strap_rate": "0"}]
        sheets = [self.sheet(f"QA{i:03}", rows) for i in range(201)]
        self.assertEqual(len(self.costs.list(page_size=200)["records"]), 200)
        self.quote("2.16")
        result = self.apply()
        self.assertEqual((result["updated_models"], result["updated_rows"], result["estimates"]), (201, 201, 201))
        for old in sheets:
            new = self.current(old)
            self.assertEqual((old["net_cost"], new["net_cost"]), ("12.4", "12.72"))
            self.assertEqual(new["items"][1:], old["items"][1:])
        self.assertEqual(self.apply()["updated_rows"], 0)
        self.assertEqual(len(CostingTransferService(self.costs.db_path).export_snapshot()["revisions"]), 402)
