"""Tube pricing belongs to the local cost catalogue, not ordinary tube sync."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.database import connect
from app.modules.business_sync.infrastructure import BusinessSyncRepository
from app.modules.tubes.cost_service import TubeCostService
from app.modules.tubes.costing import ensure_tube_costs, tube_cost_candidates
from app.modules.tubes.domain import TubeCodeConflict
from app.modules.tubes.repository import TubeUnitOfWork
from app.modules.tubes.service import TubeService
from app.platform.record_revision import EditConflict


class TubeCostTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "catalog.sqlite3"
        with connect(self.path) as connection:
            ensure_tube_costs(connection)
        self.tubes = TubeService(lambda: TubeUnitOfWork(self.path))
        self.costs = TubeCostService(self.tubes.unit_of_work_factory)
        self.a = self.create("KA12", "0.1353899503125", borrowed_codes="KA13", purchase_base="8")
        self.b = self.create("KB21", "0.20")
        self.c = self.create("KB22", "")

    def create(self, code, weight, **extras):
        return self.tubes.save(dict(code=code, tube_type="普通管", spec_text="ø41×34.5×41", weight_mode="manual",
                                    weight_kg=weight, **extras), actor="qa")

    def save(self, key, raw_price="4.5", fee="0.8", purchase=None):
        form = {"revision": self.costs.get(key)["revision"], "material_attribute": "委外加工",
                "processing_fee": fee, "raw_price": raw_price}
        if purchase is not None:
            form.update(material_attribute="外购", purchase_price=purchase)
        return self.costs.save(key, form, actor="qa")

    def lookup(self, code):
        with connect(self.path) as connection:
            return tube_cost_candidates(connection, code, exact=True)

    def test_pricing_is_per_tube_and_borrowed_codes_follow_the_active_source(self):
        original = self.lookup("ka13")[0]
        self.assertEqual(original["unit_price"], "")
        self.assertEqual(self.save(self.a)["unit_price"], "1.40925477640625")
        actual, = self.lookup("ka13")
        self.assertEqual(actual, {**original, "unit_price": "1.40925477640625", "material_attribute": "委外加工"})
        self.assertNotEqual(actual["source_id"], self.lookup("KA12")[0]["source_id"])
        self.assertEqual(self.costs.list("ka13")[0]["id"], self.a)
        with connect(self.path) as connection:
            self.assertEqual(len(tube_cost_candidates(connection, "41x34.5")), 4)
        self.assertEqual(self.save(self.c, purchase="2.125")["unit_price"], "2.125")
        self.assertEqual(self.save(self.c, purchase="0")["unit_price"], "0")
        for raw, fee in (("NaN", "1"), ("-1", "0"), ("1", "-1"), ("", "0"), ("4", ""),
                         ("0.0000000000000000001", "1"), ("2", "Infinity"), ("0.000000000000000001", "0")):
            with self.subTest(raw=raw, fee=fee), self.assertRaises(ValueError):
                self.save(self.a, raw, fee)
        with self.assertRaisesRegex(ValueError, "重量"):
            self.save(self.c)
        self.assertEqual(self.lookup("KB22")[0]["unit_price"], "0")
        self.assertEqual(self.save(self.a, "0.123456789123456789", "0")["unit_price"], "0.016714808545165605")

    def test_inactive_historical_case_duplicate_cannot_supply_a_price_even_through_an_alias(self):
        self.save(self.a)
        with connect(self.path) as connection:
            connection.execute("""INSERT INTO tube_items(code,tube_type,spec_text,active,created_at,updated_at)
                VALUES ('ka12','普通管','Φ35×2×12',0,'2026-01-01','2026-01-01')""")
            for query in ("ka12", "KA13"):
                for exact in (False, True):
                    with self.subTest(query=query, exact=exact), self.assertRaises(TubeCodeConflict):
                        tube_cost_candidates(connection, query, exact=exact)
            self.assertEqual(tube_cost_candidates(connection, "KB22")[0]["unit_price"], "")

    def test_price_tied_to_item_not_code_and_alias_cannot_silently_retarget(self):
        self.save(self.a)
        source = self.lookup("KA12")[0]
        alias = self.lookup("KA13")[0]
        self.tubes.save({**self.tubes.get_item(self.a), "code": "KA99"}, actor="qa")
        self.assertEqual(self.lookup("KA99"), [{**source, "code": "KA99"}])
        self.assertEqual(self.lookup("KA13"), [alias])
        self.create("KA12", ".1")
        self.assertEqual(self.lookup("KA12")[0]["unit_price"], "")
        self.save(self.b, purchase="5")
        self.tubes.save({**self.tubes.get_item(self.b), "borrowed_codes": "KA13"}, actor="qa")
        self.assertNotEqual(self.lookup("KA13")[0]["source_id"], alias["source_id"])
        self.assertEqual(self.lookup("KA13")[0]["unit_price"], "5")
        self.tubes.save({**self.tubes.get_item(self.b), "active": 0}, actor="qa")
        self.assertFalse(self.lookup("KB21"))
        self.assertFalse(self.lookup("KA13"))
        with connect(self.path) as connection:
            connection.execute("DELETE FROM tube_items WHERE id = ?", (self.a,))
            self.assertFalse(connection.execute("SELECT 1 FROM tube_item_costs WHERE tube_id=?", (self.a,)).fetchone())
        self.create("KA99", ".1")
        self.assertNotEqual(self.lookup("KA99")[0]["source_id"], source["source_id"])
        self.assertEqual(self.lookup("KA99")[0]["unit_price"], "")

    def test_batch_preview_updates_only_raw_materials_and_never_reprices_saved_sheets(self):
        from app.modules.costing.service import CostingService

        self.save(self.a)
        self.save(self.b)
        purchased = self.save(self.c, purchase="9")
        service = CostingService(self.path)
        sheet = service.create({"code": "A-1", "items": [{"name": "普通管", "category": "焊接组件",
                               "product_code": "KA12", "mode": "unit", "unit_price": "1.234", "quantity": "3"}]}, actor="qa")
        self.assertEqual(len(self.costs.preview("KA13", "5")["rows"]), 1)
        before = self.costs.list("")
        plan = self.costs.preview("", "6")
        self.assertEqual([row["code"] for row in plan["rows"]], ["KA12", "KB21"])
        self.assertEqual(self.costs.list(""), before)
        with self.assertRaises(EditConflict):
            self.costs.apply("", "7", plan["digest"], actor="qa")
        with patch("app.modules.tubes.cost_service.log_event", side_effect=[None, RuntimeError("audit")]):
            with self.assertRaisesRegex(RuntimeError, "audit"):
                self.costs.apply("", "6", plan["digest"], actor="qa")
        self.assertEqual(self.costs.list(""), before)
        self.assertEqual(self.costs.apply("", "6", plan["digest"], actor="qa"), 2)
        self.assertEqual(self.costs.get(self.b)["unit_price"], "2")
        self.assertEqual(self.costs.get(self.b)["processing_fee"], "0.8")
        self.assertEqual(self.costs.get(self.c), purchased)
        self.assertEqual(service.get(sheet["id"]), sheet)
        self.assertEqual(len(service.revisions(sheet["id"])), 1)
        with connect(self.path) as connection:
            logs = connection.execute("SELECT actor,detail FROM audit_logs WHERE action='批量调整管材单价'").fetchall()
        self.assertEqual(len(logs), 2)
        self.assertTrue(all(actor == "qa" and "0.8" not in detail for actor, detail in logs))
        with self.assertRaises(EditConflict):
            self.costs.apply("", "6", plan["digest"], actor="qa")

    def test_weight_and_price_changes_invalidate_a_pending_form_or_batch(self):
        self.save(self.a)
        saved = self.save(self.b)
        plan = self.costs.preview("", "6")
        self.tubes.save({**self.tubes.get_item(self.b), "weight_kg": "0.3"}, actor="qa")
        with self.assertRaises(EditConflict):
            self.costs.save(self.b, saved, actor="qa")
        with self.assertRaises(EditConflict):
            self.costs.apply("", "6", plan["digest"], actor="qa")
        self.assertEqual(self.costs.get(self.a)["raw_price"], "4.5")
        self.assertEqual(self.lookup("KB21")[0]["unit_price"], "2.15")
        stale = self.costs.get(self.b)
        self.save(self.b, purchase="10")
        with self.assertRaises(EditConflict):
            self.costs.save(self.b, stale, actor="qa")

    def test_ordinary_tube_package_carries_no_prices(self):
        self.save(self.a, raw_price="9.23456789")
        self.save(self.c, purchase="6.547654")
        archive = self.path.parent / "catalog.tar.gz"
        repository = BusinessSyncRepository(self.path, allow_costing=False)
        repository.export(output_path=archive, selected=("tubes",), actor="test")
        manifest, payload = repository.read(archive)
        self.assertEqual(manifest["datasets"], ["tubes"])
        for secret in ("9.23456789", "6.547654", "raw_price", "unit_price", "processing_fee", "purchase_price"):
            self.assertNotIn(secret, str(payload))
