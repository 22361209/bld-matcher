"""Exercise the same assembly writes and workbook generation as the production page."""
import unittest
from contextlib import closing, nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory

from openpyxl import Workbook, load_workbook

from app.database import connect
from app.material_sheet import PLAN_HEADERS
from app.modules.business_sync.infrastructure import BusinessSyncRepository
from app.modules.materials.bom_common import link_id
from app.modules.materials.bom_pending import pending_overlaps
from app.modules.materials.bom_query import MaterialBOM
from app.modules.materials.bom_store import migrate_rows, update_bom, validate_graph
from app.modules.materials.infrastructure import MaterialFileAdapter
from app.modules.materials.item_store import upsert_material_item
from app.modules.materials.repository import SQLiteMaterialUnitOfWork
from app.modules.materials.service import MaterialService
from tests.test_costing_import import write_fixture


class ProductionBOMConsistencyTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.path = self.root / "test.sqlite3"
        files = MaterialFileAdapter(data_dir=self.root, material_data_path=self.root / "materials.xlsx",
                                    template_path=self.root / "template.xlsx", drawing_dir=self.root / "drawings")
        self.service = MaterialService(lambda: SQLiteMaterialUnitOfWork(self.path), lambda: None, files)
        self.source = dict(model="W", code="S", part="副板", pieces=1, spec_text="2×100×100")

    def change(self, **data):
        self.service.change_bom(data, "test")

    def sheet(self, *plans):
        path = self.root / "plan.xlsx"
        with closing(Workbook()) as workbook:
            page = workbook.worksheets[0]
            page.append(["测试计划"])
            page.append(PLAN_HEADERS)
            for model, quantity in plans:
                page.append([model, "", quantity])
            workbook.save(path)
        return self.service.generate_sheet(path, self.root / "out", filename_prefix="test-", actor="test")

    def mixed(self):
        with connect(self.path) as conn:
            for other in ({"code": "P", "part": "主板"}, {}, {}, {"model": "OTHER"}):
                upsert_material_item(conn, self.source | other)
            migrate_rows(conn)
            self.assertEqual(len(MaterialBOM(conn).legacy), 2)

    def test_material_codes_and_plan_use_excel_format_without_collapsing_models(self):
        from app.modules.materials.excel_import import import_materials_from_excel

        path = self.root / "source.xlsx"
        with closing(Workbook()) as book:
            page = book.worksheets[0]
            page.title = "材料数据"
            page.append(["母件", "子件", "类别", "车型", "名称", "规格", "只数", "净重", "厚", "宽", "长"])
            page.append(["123", "432", "", "", "主板", "", 1, None, 2, 100, 100])
            page.append([123, 432, "", "", "副板", "", 1, None, 4, 100, 100])
            page["A3"].number_format = page["B3"].number_format = "00000"
            book.save(path)
        with connect(self.path) as conn:
            import_materials_from_excel(conn, path)
            migrate_rows(conn)
            self.assertEqual(MaterialBOM(conn).children["00123"][0]["child"], "00432")
        self.assertAlmostEqual(self.sheet(("00123", 100))[1]["total_weight"], 31.4)
        self.assertAlmostEqual(self.sheet(("123", 100))[1]["total_weight"], 15.7)
        with closing(Workbook()) as book:
            page = book.worksheets[0]
            page.append(PLAN_HEADERS)
            page.append([123, "", 100])
            page["A2"].number_format = "00000"
            book.save(path)
        _, summary = self.service.generate_sheet(path, self.root / "out", filename_prefix="test-", actor="test")
        self.assertAlmostEqual(summary["total_weight"], 31.4)

    def test_invalid_historical_material_blocks_its_plan_with_row_information(self):
        with connect(self.path) as conn:
            row = upsert_material_item(conn, self.source)
            conn.execute("UPDATE material_items SET thickness=0, source_row=44 WHERE id=?", (row,))
        with self.assertRaisesRegex(ValueError, "W.*S.*44.*厚度"):
            self.sheet(("W", 100))

    def test_merging_requires_the_reviewed_set_of_sources_to_be_unchanged(self):
        self.mixed()
        form = dict(action="merge", parent="W", code="S", qty="2")
        with self.assertRaisesRegex(ValueError, "重新核对"):
            self.change(**form)
        for mutation in ("insert", "deactivate", "update", "delete"):
            with self.subTest(mutation=mutation):
                rows = self.service.bom_page("", "active", 1, "review", "")["legacy"]
                form["revision"] = rows[0]["merge_revision"]
                with connect(self.path) as conn:
                    if mutation == "insert":
                        upsert_material_item(conn, self.source)
                    elif mutation == "deactivate":
                        conn.execute("UPDATE material_items SET active=0 WHERE id=?", (rows[0]["id"],))
                    elif mutation == "update":
                        conn.execute("UPDATE material_items SET pieces=3 WHERE id=?", (rows[1]["id"],))
                    else:
                        conn.execute("DELETE FROM material_items WHERE id=?", (rows[0]["id"],))
                with self.assertRaisesRegex(ValueError, "重新核对"):
                    self.change(**form)
                with connect(self.path) as conn:
                    self.assertFalse(conn.execute("SELECT * FROM bom_source_aliases").fetchall())

    def test_material_formula_or_incomplete_component_never_disappears_from_preview(self):
        self.service.files.lock_factory = lambda *_: nullcontext()
        path = self.root / "source.xlsx"
        with closing(Workbook()) as book:
            page = book.worksheets[0]
            page.title = "材料数据"
            page.append(["母件", "子件", "类别", "车型", "名称", "规格", "只数", "净重", "厚", "宽", "长"])
            page.append(["W", "P", "", "", "主板", "", 1, None, 2, 100, 100])
            page.append(["W", "S", "", "", "副板", "", 2, None, 2, 100, 100])
            page.append([None] * 11)
            for cell, value in (("A3", ""), ("B3", "=B2"), ("E3", ""), ("G3", "=1+1"),
                                ("H3", "=1/0"), ("I3", None), ("J3", "#REF!"), ("K3", "无")):
                before = page[cell].value
                page[cell].value = value
                book.save(path)
                with self.subTest(cell=cell), self.assertRaisesRegex(ValueError, "材料数据!" + cell):
                    self.service.preview_import(path)
                page[cell].value = before
            page["G3"] = "=1+1"
            write_fixture(path, book, {"材料数据": {"G3": 2}})
        preview = self.service.preview_import(path)
        self.assertEqual([row["code"] for row in preview["new"]], ["P", "S"])
        result = self.service.import_data(path, original_name=path.name, actor="test", digest=preview["digest"])
        self.assertEqual(result.imported, 2)
        source = self.service.source_path()
        assert source is not None
        for cached, expected in ((True, 2), (False, "=1+1")):
            with closing(load_workbook(source, data_only=cached)) as stored:
                self.assertEqual(stored["材料数据"]["G3"].value, expected)
        _, summary = self.sheet(("W", 100))
        self.assertAlmostEqual(summary["total_weight"], 23.55)
        self.assertEqual((summary["detail_count"], summary["missing"]), (2, []))

    def test_empty_nested_assembly_blocks_only_its_own_plans(self):
        self.change(action="assembly_save", code="SUB", name="下级")
        self.change(action="assembly_save", code="TOP", name="成品", child_code=["SUB"], child_qty=["3"])
        self.change(action="create", code="P", name="主板", kind="冲压件", spec="2×100×100",
                    pieces=1, parent="TOP", qty="2")
        self.change(action="assembly_save", code="OK", name="其他", child_code=["P"], child_qty=["1"])
        with self.assertRaisesRegex(ValueError, "TOP.*SUB.*300"):
            self.sheet(("OK", 100), ("TOP", 60), ("TOP", 40))
        self.assertFalse((self.root / "out").exists())
        self.assertEqual(self.sheet(("OK", 100))[1]["total_qty"], 100)
        self.change(action="attach", code="P", parent="SUB", qty=1)
        self.assertEqual(self.sheet(("TOP", 100))[1]["total_qty"], 500)
        with connect(self.path) as conn:
            update_bom(conn, dict(action="usage", code="P", parent="SUB", active="0", qty=1))
        with self.assertRaisesRegex(ValueError, "TOP.*SUB.*300"):
            self.sheet(("TOP", 100))
        with self.assertRaisesRegex(ValueError, "SUB.*25"):
            self.sheet(("OK", 100), ("SUB", 25))

    def test_pending_material_cannot_be_linked_again_or_partially_copied(self):
        self.mixed()
        page = self.service.bom_page("", "active", 1, "tree", "W")
        copy = dict(action="copy", source="W", code="W2", name="新母件", kind="焊接件", copy_children="1")
        for action in (
            dict(action="attach", parent="W", code="S", qty="2"),
            dict(action="assembly_save", code="W", name="新名称", child_code=["P", "S"], child_qty=["1", "2"],
                 revision=page["detail"]["updated_at"], structure_revision=page["structure_revision"]),
            copy,
        ):
            with self.subTest(action=action), self.assertRaisesRegex(ValueError, "W.*S.*核对"):
                self.change(**action)
        with connect(self.path) as conn:
            graph = MaterialBOM(conn)
            self.assertNotIn("W2", graph.parts)
            self.assertEqual(graph.parts["W"]["name"], page["detail"]["name"])
            self.assertEqual([r["child"] for r in graph.children["W"]], ["P"])
        path, summary = self.sheet(("W", 100))
        self.assertEqual((summary["total_qty"], summary["detail_count"], summary["spec_count"]), (300, 3, 1))
        with closing(load_workbook(path, read_only=True)) as book:
            parts = list(book["焊接子件需求"].values)[1:]
            self.assertEqual([row[5] for row in parts if row[1] == "S"], [100, 100])
            for sheet in ("焊接子件需求", "料单明细", "按规格汇总", "总汇总", "检查提醒"):
                self.assertIn("待核对", str(list(book[sheet].values)), sheet)
        self.change(action="merge", parent="W", code="S", qty="2", revision=page["legacy"][0]["merge_revision"])
        self.change(**copy, structure_revision=self.service.bom_page("", "active", 1, "tree", "W")["structure_revision"])
        for model in ("W", "W2"):
            path, summary = self.sheet((model, 100))
            self.assertEqual((summary["total_qty"], summary["detail_count"]), (300, 2))
            with closing(load_workbook(path, read_only=True)) as book:
                self.assertNotIn("检查提醒", book.sheetnames)
                self.assertEqual({r[1]: r[5] for r in list(book["焊接子件需求"].values)[1:]}, {"P": 100, "S": 200})

    def test_existing_overlap_is_rejected_for_sync_production_restore_and_reactivation(self):
        self.mixed()
        with connect(self.path) as conn:
            conn.execute("INSERT INTO bom_links VALUES (?,?,?,?,?,?,?)",
                         (link_id("W", "S"), "W", "S", 2, 1, None, "2026-12-01"))
            with self.assertRaisesRegex(ValueError, "W.*S.*核对"):
                validate_graph(conn)
            with self.assertRaisesRegex(ValueError, "W.*S.*核对"):
                update_bom(conn, dict(action="usage", code="S", parent="W", qty=3, active="1"))
        with self.assertRaisesRegex(ValueError, "W.*S.*核对"):
            self.sheet(("W", 100))
        self.assertEqual(self.sheet(("OTHER", 100))[1]["total_qty"], 100)
        with connect(self.path) as conn:
            update_bom(conn, dict(action="remove", code="S", parent="W"))
            with self.assertRaisesRegex(ValueError, "W.*S.*核对"):
                update_bom(conn, dict(action="restore", code="S", parent="W"))
        self.assertEqual(self.sheet(("W", 100))[1]["total_qty"], 300)

    def test_pending_edit_cannot_overlap_another_parent_and_inactive_rows_do_not_add_demand(self):
        self.mixed()
        with connect(self.path) as conn:
            ids = [r["id"] for r in MaterialBOM(conn).legacy]
        with self.assertRaisesRegex(ValueError, "OTHER.*S.*核对"):
            self.service.save_item(self.source | {"id": ids[0], "model": "OTHER"}, actor="test")
        for item_id in ids:
            self.service.deactivate_item(item_id, actor="test")
        self.change(action="attach", parent="W", code="S", qty="2")
        self.assertEqual(self.sheet(("W", 100))[1]["total_qty"], 300)
        with self.assertRaisesRegex(ValueError, "W.*S.*核对"):
            self.service.save_item(self.source | {"id": ids[0], "active": "1"}, actor="test")

    def test_remote_link_over_local_pending_material_rolls_back_the_import(self):
        self.mixed()
        other = self.root / "other.sqlite3"
        with connect(other) as conn:
            update_bom(conn, dict(action="assembly_save", code="W", name="焊接件"))
            update_bom(conn, dict(action="create", kind="冲压件", name="副板", parent="W", qty=2, code="S",
                                  spec="2×100×100", pieces=1))
        source, target = BusinessSyncRepository(other), BusinessSyncRepository(self.path)
        package = source.export(output_path=self.root / "pack.tar.gz", selected=("materials",), actor="test")
        preview = target.preview(package)
        with self.assertRaisesRegex(ValueError, "W.*S.*核对"):
            target.apply(package, backup_path=self.root / "before.sqlite3", actor="test",
                         expected_token=str(preview["token"]), selected_conflicts={})
        self.assertEqual(self.sheet(("W", 100))[1]["total_qty"], 300)

    def test_legacy_and_formal_parent_spellings_cannot_split_the_same_plan(self):
        with connect(self.path) as conn:
            for other in ({"code": "P", "part": "主板"}, {"model": "w"}, {"model": "w"}, {"model": "OTHER"}):
                upsert_material_item(conn, self.source | other)
            migrate_rows(conn)
        self.change(action="assembly_save", code="TOP", name="成品", child_code=["W"], child_qty=["3"])
        for model in ("W", "w", "TOP"):
            with self.subTest(model=model), self.assertRaisesRegex(ValueError, "大小写.*W.*w"):
                self.sheet((model, 100))
        self.assertEqual(self.sheet(("OTHER", 100))[1]["total_qty"], 100)

    def test_existing_overlap_does_not_block_unrelated_import_or_allow_quantity_changes(self):
        self.mixed()
        with connect(self.path) as conn:
            conn.execute("INSERT INTO bom_links VALUES (?,?,?,?,?,?,?)",
                         (link_id("W", "S"), "W", "S", 2, 1, None, "2026-12-01"))
        other = self.root / "other.sqlite3"
        with connect(other) as conn:
            update_bom(conn, dict(action="assembly_save", code="B", name="其他"))
            update_bom(conn, dict(action="create", kind="冲压件", name="副板", parent="B", qty=3, code="B1",
                                  spec="2×100×100", pieces=1))
        source, target = BusinessSyncRepository(other), BusinessSyncRepository(self.path)
        package = source.export(output_path=self.root / "pack.tar.gz", selected=("materials",), actor="test")
        target.apply(package, backup_path=self.root / "before.sqlite3", actor="test",
                     expected_token=str(target.preview(package)["token"]), selected_conflicts={})
        self.assertEqual(self.sheet(("B", 100))[1]["total_qty"], 300)
        with self.assertRaisesRegex(ValueError, "W.*S.*核对"):
            self.sheet(("W", 100))
        with connect(self.path) as conn:
            previous = pending_overlaps(conn)
            conn.execute("UPDATE bom_links SET qty=3 WHERE parent='W' AND child='S'")
            with self.assertRaisesRegex(ValueError, "W.*S.*核对"):
                validate_graph(conn, previous_overlaps=previous)
