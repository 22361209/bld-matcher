from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from openpyxl import Workbook, load_workbook

from app.database import connect
from app.material_sheet import PLAN_HEADERS
from app.modules.business_sync.infrastructure import BusinessSyncRepository
from app.modules.materials.bom_query import MaterialBOM
from app.modules.materials.bom_store import migrate_rows, update_bom, validate_graph
from app.modules.materials.infrastructure import MaterialFileAdapter
from app.modules.materials.item_store import upsert_material_item
from app.modules.materials.repository import SQLiteMaterialUnitOfWork
from app.modules.materials.service import MaterialService
from app.modules.tubes.repository import TubeUnitOfWork
from app.modules.tubes.service import TubeService


class MaterialReferenceIntegrityTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.path = self.root / "source.sqlite3"
        self.tubes = TubeService(lambda: TubeUnitOfWork(self.path))
        self.materials = self.material_service(self.path)
        self.tube = dict(code="KE1001", tube_type="普通管", spec_text="Ø35×30", weight_kg="0.5")
        self.stamp = dict(action="create", code="S", kind="冲压件", name="主板", spec="2×100×100", pieces=1)

    def material_service(self, path):
        files = MaterialFileAdapter(data_dir=self.root, material_data_path=self.root / "material.xlsx",
                                    template_path=self.root / "plan.xlsx", drawing_dir=self.root / "drawings")
        return MaterialService(lambda: SQLiteMaterialUnitOfWork(path), lambda: None, files)

    def add_tube(self, code="KE1001"):
        self.materials.change_bom(dict(action="assembly_save", code="W", name="母件", child_code=[code],
                                       child_qty=["3"], new_kind=["焊接管"], new_name=["管件"]), "test")

    def test_tube_reference_added_after_opening_form_blocks_rename_and_deactivation(self):
        item_id = self.tubes.save(self.tube, actor="test")
        previous = self.tubes.get_item(item_id, for_edit=True)
        assert previous is not None and isinstance(previous["revision"], str)
        self.add_tube()
        for change in ({"code": "KE1002"}, {"active": "0"}, {"active": 0}):
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, "KE1001.*生产 BOM"):
                self.tubes.save(previous | change, actor="test", expected_revision=previous["revision"])
            self.assertEqual(self.tubes.get_item(item_id, for_edit=True), previous)
        self.tubes.save(previous | {"spec_text": "Ø40×32"}, actor="test", expected_revision=previous["revision"])
        detail = self.tubes.bom_detail("KE1001")
        assert detail is not None
        self.assertEqual(detail["spec_text"], "Ø40×32")
        with connect(self.path) as conn:
            revision = MaterialBOM(conn).delete_revision("KE1001")
        self.materials.change_bom(dict(action="delete", code="KE1001", revision=revision), "test")
        self.tubes.save(previous | {"code": "KE1002"}, actor="test")
        renamed = self.tubes.get_item(item_id)
        assert renamed is not None
        self.assertEqual(renamed["code"], "KE1002")

    def test_borrowed_tube_protects_source_and_requires_it_at_production(self):
        source_id = self.tubes.save(self.tube | {"borrowed_codes": "ALIAS"}, actor="test")
        self.add_tube("ALIAS")
        source = self.tubes.get_item(source_id)
        assert source is not None
        with self.assertRaisesRegex(ValueError, "ALIAS.*生产 BOM"):
            self.tubes.save(source | {"active": "0"}, actor="test")
        with connect(self.path) as conn:
            conn.execute("UPDATE tube_items SET active=0 WHERE code='KE1001'")
            with self.assertRaisesRegex(ValueError, "ALIAS.*借用来源"):
                MaterialBOM(conn).production()
        self.assertEqual(self.tubes.bom_catalog(), [])

    def test_date_tube_import_cannot_disable_a_referenced_tube_or_its_source(self):
        self.tubes.save(self.tube | {"borrowed_codes": "ALIAS"}, actor="test")
        self.add_tube("ALIAS")
        remote_path = self.root / "remote.sqlite3"
        remote = TubeService(lambda: TubeUnitOfWork(remote_path))
        remote.save(self.tube | {"code": "EXTRA"}, actor="test")
        remote.save(self.tube | {"active": "0"}, actor="test")
        today = date.today().isoformat()
        package = BusinessSyncRepository(remote_path).export(
            output_path=self.root / "date.tar.gz", selected=("tubes",), actor="test", date_range=(today, today),
        )
        local = BusinessSyncRepository(self.path)
        token = local.preview(package)["token"]

        def apply():
            return local.apply(package, backup_path=self.root / "backup.sqlite3", actor="test",
                               expected_token=str(token), selected_conflicts={})

        # Local BOM edits after a tubes-only preview must still be checked under the writer lock.
        for code in ("ALIAS", "KE1001"):
            with self.subTest(code=code), self.assertRaisesRegex(ValueError, f"{code}.*生产 BOM"):
                apply()
            with connect(self.path) as conn:
                self.assertEqual(conn.execute("SELECT active FROM tube_items WHERE code='KE1001'").fetchone()[0], 1)
                self.assertIsNone(conn.execute("SELECT 1 FROM tube_items WHERE code='EXTRA'").fetchone())
                if code == "ALIAS":
                    update_bom(conn, dict(action="delete", code=code, revision=MaterialBOM(conn).parts[code]["updated_at"]))
                    update_bom(conn, dict(action="attach", parent="W", code="KE1001", tube_kind="焊接管", qty="3"))

        # An already unresolved reference must not prevent importing unrelated rows.
        with connect(self.path) as conn:
            conn.execute("UPDATE tube_items SET active=0 WHERE code='KE1001'")
        token = local.preview(package)["token"]
        self.assertEqual(apply()["tubes"]["new"], 1)

    def test_assembly_save_rechecks_existing_active_tube_even_at_the_same_quantity(self):
        self.tubes.save(self.tube, actor="test")
        self.add_tube()

        def edit():
            page = self.materials.bom_page("", "active", 1, "tree", "W")
            return dict(action="assembly_save", code="W", name="新名称", child_code=["KE1001"], child_qty=["3"],
                        revision=page["detail"]["updated_at"], structure_revision=page["structure_revision"])

        data = edit()
        with connect(self.path) as conn:
            conn.execute("UPDATE tube_items SET active=0")
        with self.assertRaisesRegex(ValueError, "KE1001"):
            self.materials.change_bom(data, "test")
        with connect(self.path) as conn:
            self.assertEqual(MaterialBOM(conn).parts["W"]["name"], "母件")
            update_bom(conn, dict(action="usage", parent="W", code="KE1001", qty="3", active="0"))
        self.materials.change_bom(edit(), "test")

    def test_inactive_tube_cannot_be_added_copied_enabled_or_restored(self):
        self.tubes.save(self.tube, actor="test")
        self.add_tube()
        with connect(self.path) as conn:
            conn.execute("UPDATE tube_items SET active=0 WHERE code='KE1001'")
        for action in (
            dict(action="assembly_save", code="W2", name="新母件", child_code=["KE1001"], child_qty=["4"]),
            dict(action="assembly_save", code="W2", name="新母件", child_code=["W"], child_qty=["2"]),
            dict(action="copy", source="W", code="W2", name="复制母件", kind="焊接件", copy_children="1",
                 structure_revision=self.materials.bom_page("", "active", 1, "tree", "W")["structure_revision"]),
        ):
            with self.subTest(action=action), self.assertRaisesRegex(ValueError, "KE1001"):
                self.materials.change_bom(action, "test")
        with connect(self.path) as conn:
            self.assertNotIn("W2", MaterialBOM(conn).parts)
            link = dict(parent="W", code="KE1001", qty=2)
            update_bom(conn, dict(link, action="remove"))
            with self.assertRaisesRegex(ValueError, "KE1001"):
                update_bom(conn, dict(link, action="restore"))
            conn.execute("UPDATE tube_items SET active=1")
            update_bom(conn, dict(link, action="restore"))
            conn.execute("UPDATE tube_items SET active=0")
            update_bom(conn, dict(link, action="usage", active="0"))
            with self.assertRaisesRegex(ValueError, "KE1001"):
                update_bom(conn, dict(link, action="usage", active="1"))
            self.assertEqual(MaterialBOM(conn).production()["W"], [])

    def test_material_only_sync_allows_unrelated_plans_until_tubes_arrive(self):
        self.tubes.save(self.tube, actor="test")
        self.add_tube()
        self.materials.change_bom(dict(action="assembly_save", code="TOP", name="上层母件",
                                       child_code=["W"], child_qty=["2"]), "test")
        self.materials.change_bom(dict(action="assembly_save", code="GOOD", name="普通母件"), "test")
        self.materials.change_bom(self.stamp | {"parent": "GOOD", "qty": "1"}, "test")
        target_path = self.root / "target.sqlite3"
        target = self.material_service(target_path)
        source, dest = BusinessSyncRepository(self.path), BusinessSyncRepository(target_path)

        def sync(dataset):
            package = source.export(output_path=self.root / f"{dataset}.tar.gz", selected=(dataset,), actor="test")
            dest.apply(package, backup_path=self.root / f"backup-{dataset}.sqlite3", actor="test",
                       expected_token=str(dest.preview(package)["token"]), selected_conflicts={})

        def sheet(model):
            plan = self.root / "plan.xlsx"
            book = Workbook()
            page = book.active
            assert page is not None
            page.append(["测试计划"])
            page.append(PLAN_HEADERS)
            page.append([model, "", 100])
            book.save(plan)
            book.close()
            return target.generate_sheet(plan, self.root / "outputs", filename_prefix="test-", actor="test")

        sync("materials")
        self.assertEqual(target.bom_page("", "active", 1, "tree", "W")["detail"]["name"], "母件")
        with self.assertRaisesRegex(ValueError, "KE1001"):
            sheet("TOP")
        self.assertFalse((self.root / "outputs").exists())
        self.assertEqual(sheet("GOOD")[1]["total_qty"], 100)
        sync("tubes")
        book = load_workbook(sheet("TOP")[0], read_only=True)
        try:
            self.assertEqual(book["焊接子件需求"]["F2"].value, 600)
        finally:
            book.close()

    def test_reserved_plate_codes_cannot_become_parts_or_reference_themselves(self):
        for code in ("SPHC/2×100×100", "sphc/2×100×100", "SAPH440/2×100×100", "板料/SPHC/2×100×100"):
            for kind in ("焊接件", "冲压件"):
                with self.subTest(code=code, kind=kind), self.assertRaisesRegex(ValueError, "板料编码"):
                    self.materials.change_bom(self.stamp | {"code": code, "kind": kind}, "test")
        with connect(self.path) as conn:
            self.assertFalse(MaterialBOM(conn).parts)

    def test_existing_non_plate_is_not_reused_or_overwritten_by_a_new_stamp_or_migration(self):
        with connect(self.path) as conn:
            conn.execute("""INSERT INTO bom_parts(code,name,kind,updated_at)
                VALUES ('SPHC/2×100×100','历史母件','焊接件','2026-01-01')""")
        with self.assertRaisesRegex(ValueError, "板料编码.*冲突"):
            self.materials.change_bom(self.stamp, "test")
        with connect(self.path) as conn:
            for model, code in (("W", "S"), ("SPHC/3×100×100", "S2"), ("W3", "SPHC/2×100×100")):
                upsert_material_item(conn, dict(model=model, code=code, part="主板", pieces=1, spec_text="2×100×100"))
            migrate_rows(conn)
            graph = MaterialBOM(conn)
            self.assertEqual(len(graph.legacy), 3)
            self.assertEqual(list(graph.parts), ["SPHC/2×100×100"])
            self.assertEqual(graph.parts["SPHC/2×100×100"]["name"], "历史母件")

    def test_corrupt_historical_reference_remains_editable_and_blocks_only_affected_calculations(self):
        with connect(self.path) as conn:
            update_bom(conn, dict(action="create", code="W", kind="焊接件", name="母件"))
            update_bom(conn, self.stamp | {"parent": "W", "qty": "1"})
            conn.execute("UPDATE bom_parts SET plate='W' WHERE code='S'")
            graph = MaterialBOM(conn)
            page = graph.page("", "active", 1, "library", "S")
            self.assertIn("冲压件 S", page["reference_warning"])
            self.assertEqual(graph.costing("S"), [])
            with self.assertRaisesRegex(ValueError, "冲压件 S"):
                graph.production()
            update_bom(conn, self.stamp | {"action": "edit"})
            validate_graph(conn)
            self.assertEqual(MaterialBOM(conn).production()["W"][0]["code"], "S")
