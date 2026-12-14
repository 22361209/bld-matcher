"""Tube costs enter sheets only by an explicit lookup and update."""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from app.database import connect
from app.modules.costing.service import CostingService
from app.modules.costing.values import CostingConflict, CostingValidationError
from app.modules.tubes.cost_service import TubeCostService
from app.modules.tubes.repository import TubeUnitOfWork
from app.modules.tubes.service import TubeService


class TubeReferenceTest(TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = Path(folder.name) / "tube.sqlite3"
        with connect(path):
            pass
        self.costing = CostingService(path)
        self.tubes = TubeService(lambda: TubeUnitOfWork(path))
        self.pricing = TubeCostService(self.tubes.unit_of_work_factory)
        self.source = self.tubes.save(
            dict(code="KA123", tube_type="普通管", spec_text="Φ25×2×12", weight_kg=".2",
                 weight_mode="manual", purchase_base="8", borrowed_codes="KA124"), actor="fixture")

    def price(self, **fields):
        row = self.pricing.get(self.source)
        return self.pricing.save(self.source, {**row, **fields}, actor="fixture")

    def line(self, code="KA123"):
        candidate, = self.costing.lookup_prices(code)
        self.assertEqual(candidate["code"], code)
        self.assertEqual(candidate["cost_source"]["kind"], "tube")
        self.assertEqual(candidate["cost_source"]["id"], candidate["source_id"])
        return {"product_code": code, "category": "焊接组件", "mode": "unit", "quantity": "3",
                "picked_price_fraction": candidate.get("unit_price_fraction"),
                **{key: candidate[key] for key in ("name", "supplier", "unit_price", "material_attribute", "cost_source")}}

    def test_borrowed_weight_and_batch_price_wait_for_explicit_cost_refresh(self):
        from app.modules.costing.cost_refresh import CostRefreshService

        self.price(material_attribute="委外加工", raw_price="4.5", processing_fee=".3")
        line = self.line("KA124")
        self.assertEqual(line["unit_price"], "1.2")
        saved = self.costing.create({"code": "ARM", "items": [line]}, actor="qa")
        self.assertEqual(saved["calculated_cost"], "3.6")
        self.tubes.save({**self.tubes.get_item(self.source), "weight_kg": ".3"}, actor="fixture")
        self.assertEqual(self.line("KA124")["unit_price"], "1.65")
        refresh = CostRefreshService(self.costing)
        stale = refresh.preview()
        batch = self.pricing.preview("KA123", "6")
        self.pricing.apply("KA123", "6", batch["digest"], actor="fixture")
        self.assertEqual(self.line("KA124")["unit_price"], "2.1")
        with self.assertRaises(CostingConflict):
            refresh.confirm(stale["token"], actor="qa")
        preview = refresh.preview()
        self.assertEqual(self.costing.get(saved["id"]), saved)
        self.assertEqual(len(self.costing.revisions(saved["id"])), 1)
        refresh.confirm(preview["token"], actor="qa")
        updated = self.costing.get(saved["id"])
        self.assertEqual(updated["version"], 2)
        self.assertEqual(updated["items"][0]["cost_source"], line["cost_source"])
        self.assertEqual(updated["items"][0]["unit_price"], "2.1")
        self.assertEqual(updated["calculated_cost"], "6.3")
        self.assertEqual(self.costing.revisions(saved["id"])[-1]["after"], saved)

    def test_ordinary_tube_sync_preserves_local_price_bindings_for_source_and_alias(self):
        from app.modules.business_sync.infrastructure import BusinessSyncRepository
        from app.modules.costing.cost_refresh import CostRefreshService

        self.price(material_attribute="委外加工", raw_price="4.5", processing_fee=".3")
        original = [self.line("KA123"), self.line("KA124")]
        saved = self.costing.create({"code": "ARM", "items": original}, actor="qa")
        self.assertEqual(saved["net_cost"], "7.2")
        root = self.costing.db_path.parent
        remote, package = root / "remote.sqlite3", root / "tube.tar.gz"
        connect(remote).close()
        tubes = TubeService(lambda: TubeUnitOfWork(remote))
        with patch("app.modules.tubes.repository.now_text", return_value="2025-01-01 12:01:01"):
            tubes.save(dict(code="KA123", tube_type="普通管", spec_text="Φ25×2×12", weight_kg=".3",
                            weight_mode="manual", purchase_base="8", borrowed_codes="KA124"), actor="qa")
        BusinessSyncRepository(remote, allow_costing=False).export(output_path=package, selected=("tubes",), actor="qa")
        local = BusinessSyncRepository(self.costing.db_path, allow_costing=False)
        preview = local.preview(package)
        self.assertEqual(preview["summary"]["tubes"]["counts"]["updated"], 2)
        local.apply(package, backup_path=root / "backup.sqlite3", expected_token=preview["token"],
                    actor="qa", selected_conflicts={})
        self.assertEqual(self.costing.get(saved["id"]), saved)
        for old in original:
            current = self.line(old["product_code"])
            self.assertEqual(current["unit_price"], "1.65")
            self.assertEqual(current["cost_source"], old["cost_source"])
        refresh = CostRefreshService(self.costing)
        plan = refresh.preview()
        self.assertEqual((plan["updated_rows"], plan["blocked"]), (2, []))
        refresh.confirm(plan["token"], actor="qa")
        self.assertEqual(self.costing.get(saved["id"])["net_cost"], "9.9")
        self.assertEqual(local.preview(package)["summary"]["tubes"]["counts"]["unchanged"], 2)

        with connect(self.costing.db_path) as connection:
            connection.execute("DELETE FROM tube_items WHERE code='KA123'")
        preview = local.preview(package)
        local.apply(package, backup_path=root / "second.sqlite3", expected_token=preview["token"],
                    actor="qa", selected_conflicts={})
        for old in original:
            current = self.line(old["product_code"])
            self.assertNotEqual(current["cost_source"], old["cost_source"])
            self.assertEqual(current["unit_price"], "")
        self.assertEqual(len(refresh.preview()["blocked"]), 1)

    def test_historical_collision_cannot_block_an_unrelated_exact_tube_or_component(self):
        self.price(material_attribute="外购", purchase_price="99")
        good = self.tubes.save(dict(code="KA1", tube_type="普通管", spec_text="Φ25×2×12", weight_kg=".25",
                                    weight_mode="manual"), actor="fixture")
        self.pricing.save(good, {**self.pricing.get(good), "purchase_price": "5"}, actor="qa")
        self.costing.create({"code": "KA1", "kind": "ball", "items": [
            {"name": "球座", "category": "球头组件", "amount": "3"},
        ]}, actor="qa")
        with connect(self.costing.db_path) as connection:
            connection.execute("""INSERT INTO tube_items(code,tube_type,spec_text,active,created_at,updated_at)
                VALUES ('ka123','普通管','Φ35×2×12',0,'2026-01-01','2026-01-01')""")
        found = self.costing.lookup_prices("KA1")
        self.assertEqual([(row["cost_source"]["kind"], row["code"], row["unit_price"]) for row in found],
                         [("tube", "KA1", "5"), ("component", "KA1", "3")])
        self.assertEqual([row["code"] for row in self.costing.lookup_prices("普通管")], ["KA1"])
        for conflict in ("ka123", "KA124"):
            with self.assertRaisesRegex(CostingValidationError, "大小写冲突"):
                self.costing.lookup_prices(conflict)

    def test_exact_part_and_component_survive_a_same_code_tube_collision_without_rebinding(self):
        from app.modules.costing.cost_refresh import CostRefreshService
        from app.modules.costing.parts_service import PartsService

        tube = self.tubes.save(dict(code="X12", tube_type="普通管", spec_text="Φ30×2×10",
                                    weight_kg=".2", weight_mode="manual", borrowed_codes="X13"), actor="qa")
        self.pricing.save(tube, {**self.pricing.get(tube), "purchase_price": "99"}, actor="qa")
        candidate = next(row for row in self.costing.lookup_prices("X12") if row["code"] == "X12")
        old = {**candidate, "product_code": "X12", "category": "焊接组件", "quantity": "1", "mode": "unit",
               "picked_price_fraction": candidate.get("unit_price_fraction")}
        sheet = self.costing.create({"code": "ARM", "items": [old]}, actor="qa")
        parts = PartsService(self.costing.db_path)
        supplier = parts.save_supplier({"name": "甲厂"}, actor="qa")
        parts.save({"code": "X123", "name": "模糊命中"}, actor="qa")
        with connect(self.costing.db_path) as connection:
            connection.execute("""INSERT INTO tube_items(code,tube_type,spec_text,active,created_at,updated_at)
                VALUES ('x12','普通管','Φ35×2×12',0,'2026-01-01','2026-01-01')""")
        with self.assertRaisesRegex(CostingValidationError, "大小写冲突"):
            self.costing.lookup_prices("X12")
        self.costing.create({"code": "X12", "kind": "ball", "items": [
            {"name": "球座", "category": "球头组件", "amount": "3"},
        ]}, actor="qa")

        def exact(code):
            return [r for r in self.costing.lookup_prices(code) if r["code"].casefold() == code.casefold()]

        self.assertEqual([r["cost_source"]["kind"] for r in exact("x12")], ["component"])
        for code in ("X12", "X13"):
            parts.save({"code": code, "name": "外购球座", "price": {"supplier_id": supplier["id"], "unit_price": "2"}},
                       actor="qa")
        rows = exact("X12")
        self.assertEqual([(r["cost_source"]["kind"], r["unit_price"]) for r in rows],
                         [("part", "2.0000"), ("component", "3")])
        self.assertEqual([r["cost_source"]["kind"] for r in exact("x13")], ["part"])
        selected = [{"product_code": "X12", "category": "球头组件", "quantity": "1", "mode": "unit",
                     "picked_price_fraction": row.get("unit_price_fraction"),
                     **{k: row[k] for k in ("name", "supplier", "unit_price", "material_attribute", "cost_source")}}
                    for row in rows]
        self.assertEqual(self.costing.create({"code": "VALID", "items": selected}, actor="qa")["net_cost"], "5")
        with self.assertRaisesRegex(CostingValidationError, "大小写冲突"):
            self.costing.create({"code": "BLOCKED", "items": [old]}, actor="qa")
        refresh = CostRefreshService(self.costing)
        plan = refresh.preview(sheet["id"], version=1)
        self.assertEqual(plan["updated_rows"], 0)
        self.assertIn("大小写冲突", plan["blocked"][0]["reason"])
        refresh.confirm(plan["token"], record_id=sheet["id"], version=1, actor="qa")
        self.assertEqual(self.costing.get(sheet["id"]), sheet)

    def test_purchase_and_unknown_prices_cannot_be_forged_or_reused_for_another_tube(self):
        unpriced = self.line()
        self.assertEqual(unpriced["unit_price"], "")
        with self.assertRaises(CostingConflict):
            self.costing.create({"code": "ARM", "items": [{**unpriced, "unit_price": "0"}]}, actor="qa")
        self.price(material_attribute="外购", purchase_price="1.25")
        priced = self.line()
        self.assertEqual(priced["unit_price"], "1.25")
        saved = self.costing.create({"code": "ARM", "items": [priced]}, actor="qa")
        self.assertEqual(saved["calculated_cost"], "3.75")
        with self.assertRaises(CostingValidationError):
            self.costing.update(saved["id"], {"items": [{**saved["items"][0], "unit_price": "2"}]},
                                expected_version=1, actor="qa")
        self.price(purchase_price="2.25")
        with self.assertRaises(CostingConflict):
            self.costing.create({"code": "OTHER", "items": [priced]}, actor="qa")
        self.assertEqual(self.costing.get(saved["id"]), saved)
        self.tubes.save({**self.tubes.get_item(self.source), "active": 0}, actor="fixture")
        self.assertEqual(self.costing.lookup_prices("KA123"), [])
        with self.assertRaises(CostingConflict):
            self.costing.create({"code": "OTHER", "items": [{**priced, "unit_price": "2.25"}]}, actor="qa")

    def test_v24_business_sync_keeps_foreign_snapshots_separate_from_same_code_local_prices(self):
        from app.modules.business_sync.infrastructure import BusinessSyncRepository
        from app.modules.costing.cost_refresh import CostRefreshService

        self.price(material_attribute="外购", purchase_price="1.25")
        line = self.line()
        sheet = self.costing.create({"code": "ARM", "items": [line]}, actor="qa")
        root = self.costing.db_path.parent
        package, target = root / "mixed.tar.gz", root / "target.sqlite3"
        source_sync = BusinessSyncRepository(self.costing.db_path, allow_costing=True)
        source_sync.export(output_path=package, selected=("tubes", "costing"), actor="qa")
        target_sync = BusinessSyncRepository(target, allow_costing=True)
        with connect(target):
            pass
        preview = target_sync.preview(package)
        self.assertEqual(preview["manifest"]["version"], 24)
        target_sync.apply(package, backup_path=root / "backup.sqlite3", expected_token=preview["token"],
                          actor="qa", selected_conflicts={})
        receiver = CostingService(target)
        self.assertEqual(receiver.get(sheet["id"]), sheet)
        foreign, = receiver.lookup_prices("KA123")
        self.assertEqual(foreign["unit_price"], "")
        self.assertNotEqual(foreign["cost_source"]["origin"], line["cost_source"]["origin"])
        prices = TubeCostService(lambda: TubeUnitOfWork(target))
        tube, = prices.list("KA123")
        prices.save(tube["id"], {**prices.get(tube["id"]), "purchase_price": "8"}, actor="local")
        refresh = CostRefreshService(receiver)
        plan = refresh.preview()
        self.assertEqual(plan["updated_models"], 0)
        self.assertEqual(len(plan["blocked"]), 1)
        self.assertIn("其他资料库", plan["blocked"][0]["reason"])
        self.assertEqual(receiver.get(sheet["id"]), sheet)
        self.assertEqual(receiver.lookup_prices("KA123")[0]["unit_price"], "8")

    def test_switching_between_purchased_and_outsourced_keeps_the_sheet_frozen_until_confirmed(self):
        from app.modules.costing.cost_refresh import CostRefreshService

        self.price(material_attribute="外购", purchase_price="1.2")
        saved = self.costing.create({"code": "ARM", "items": [self.line()]}, actor="qa")
        self.price(material_attribute="委外加工", raw_price="4.5", processing_fee=".3")
        self.assertEqual(self.costing.get(saved["id"]), saved)
        refresh = CostRefreshService(self.costing)
        plan = refresh.preview()
        self.assertEqual(plan["details"][0]["rows"][0]["attribute"], "委外加工")
        with self.assertRaises(CostingConflict):
            refresh.confirm(plan["token"], record_id=saved["id"], version=1, actor="qa")
        refresh.confirm(plan["token"], actor="qa")
        new = self.costing.get(saved["id"])
        self.assertEqual(new["items"][0]["material_attribute"], "委外加工")
        self.assertEqual(new["net_cost"], "3.6")
        self.assertEqual(refresh.preview()["updated_rows"], 0)
