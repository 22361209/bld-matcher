from pathlib import Path
import tempfile
import unittest

from openpyxl import Workbook

from app.database import connect
from app.modules.materials.excel_import import import_materials_from_excel
from app.modules.materials.item_store import get_material_item, list_material_items, upsert_material_item
from app.modules.materials.repository import SQLiteMaterialRepository


class MaterialWeightsTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.conn = connect(self.root / "test.sqlite3")
        self.addCleanup(self.conn.close)
        self.repo = SQLiteMaterialRepository(self.conn)
        self.row = {"model": "8057", "code": "KA8057", "part": "主板", "spec_text": "2.5×357×1260", "pieces": "4"}

    def test_exact_active_lookup_and_net_weight_edits(self):
        item_id = upsert_material_item(self.conn, self.row | {"net_weight": "0.95"})
        upsert_material_item(self.conn, self.row | {"code": "KA80570"})
        inactive_id = upsert_material_item(self.conn, self.row | {"active": "0"})
        rows = self.repo.costing_candidates("ka8057")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0] | {"scrap_percent": None}, {
            "code": "KA8057", "name": "主板", "model": "8057", "spec": "2.5×357×1260", "pieces": "4.0",
            "sync_id": get_material_item(self.conn, item_id)["sync_id"], "gross_weight": "2.206929375",
            "net_weight": "0.95", "scrap_weight": "1.256929375", "scrap_percent": None,
        })
        self.assertAlmostEqual(float(rows[0]["scrap_percent"]), 56.953764138, places=3)
        lists = list_material_items(self.conn, query="主板", column_filters={"net_weight": ("0.95",)})
        self.assertEqual([(row["code"], row["scrap_weight"], row["scrap_percent"]) for row in lists],
                         [("KA8057", "1.2569", "56.95")])
        upsert_material_item(self.conn, self.row | {"id": item_id})  # Existing editor missing the optional field.
        self.assertEqual(get_material_item(self.conn, item_id)["net_weight"], "0.95")
        for invalid in ("NaN", "-1", "bad", "2.21", "1e-19"):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                upsert_material_item(self.conn, self.row | {"id": item_id, "net_weight": invalid})
        upsert_material_item(self.conn, self.row | {"id": item_id, "net_weight": ""})
        selected, = self.repo.costing_candidates("KA8057")
        self.assertIsNone(selected["net_weight"])
        self.assertIsNone(selected["scrap_weight"])
        self.assertIsNone(selected["scrap_percent"])
        upsert_material_item(self.conn, self.row | {"id": inactive_id, "active": "1"})
        self.assertEqual(len(self.repo.costing_candidates("KA8057")), 2)

    def test_lookup_omits_unusable_legacy_weights_and_missing_material_identity(self):
        valid = upsert_material_item(self.conn, self.row)
        missing = upsert_material_item(self.conn, self.row)
        self.conn.execute("UPDATE material_items SET sync_id = '' WHERE id = ?", (missing,))
        invalid = upsert_material_item(self.conn, self.row)
        self.conn.execute("UPDATE material_items SET thickness=0, spec_text='0×357×1260' WHERE id=?", (invalid,))
        self.assertEqual([row["sync_id"] for row in self.repo.costing_candidates("KA8057")],
                         [get_material_item(self.conn, valid)["sync_id"]])

    def test_material_inputs_reject_real_precision_loss_but_text_net_weight_is_preserved(self):
        item_id = upsert_material_item(self.conn, self.row | {"net_weight": "0.080000000000000001"})
        before = get_material_item(self.conn, item_id)
        self.assertEqual(before["net_weight"], "0.080000000000000001")
        for fields in ({"spec_text": "2.0000000000000001×100×1000"}, {"pieces": "1.0000000000000001"}):
            with self.subTest(fields=fields), self.assertRaisesRegex(ValueError, "精确保存"):
                upsert_material_item(self.conn, self.row | {"id": item_id} | fields)
        with self.assertRaisesRegex(ValueError, "精确保存"):
            import_materials_from_excel(self.conn, self.workbook("100.000000000000001"))
        self.assertEqual(get_material_item(self.conn, item_id), before)

    def test_material_dimensions_and_pieces_must_be_finite_and_positive(self):
        for spec in ("0×100×100", "2×-100×100", "-2×100×100", "2--100-100", "2 -100 100", "NaN×10×1", "2×inf×1"):
            with self.subTest(spec=spec), self.assertRaises(ValueError):
                upsert_material_item(self.conn, self.row | {"spec_text": spec})
        for count in ("NaN", "inf", "0", "-1"):
            with self.subTest(count=count), self.assertRaises(ValueError):
                upsert_material_item(self.conn, self.row | {"pieces": count})
        item = upsert_material_item(self.conn, self.row | {"spec_text": "1.238-100-100"})
        self.assertEqual(get_material_item(self.conn, item)["thickness"], 1.238)
        old = dict(get_material_item(self.conn, item))
        upsert_material_item(self.conn, old | {"car": "A"})
        self.assertEqual(get_material_item(self.conn, item)["thickness"], 1.238)
        upsert_material_item(self.conn, old | {"spec_text": "1.3×100×100"})
        self.assertEqual(get_material_item(self.conn, item)["thickness"], 1.3)

    def workbook(self, width, extra_headers=(), extra_values=(), *, code="KA8057", model="8057"):
        book = Workbook()
        sheet = book.active
        sheet.title = "材料数据"
        sheet.append(["母件", "零件", "类别", "车型", "名称", "", "只数", "单重", "厚", "宽", "长", *extra_headers])
        sheet.append([model, code, "", "", "主板", "", 4, 3.45, 2.5, width, 1260, *extra_values])
        path = self.root / "materials.xlsx"
        book.save(path)
        book.close()
        return path

    def test_excel_grade_uses_only_part_code_with_or_without_legacy_grade_columns(self):
        from app.modules.materials.costing_grades import read_costing_grade_rows

        for code, headers, values, grade in (
            ("KA8057", ["材料牌号"], ["SAPH440"], "SPHC"),
            ("KA440-57", [], [], "SAPH440"),
            ("KA440-57", ["材料牌号", "牌号"], ["SPHC", "旧值"], "SAPH440"),
            ("", [], [], "SPHC"),
        ):
            with self.subTest(code=code, headers=headers):
                import_materials_from_excel(self.conn, self.workbook(357, headers, values, code=code, model="母件440"))
                row, = read_costing_grade_rows(self.conn)
                self.assertEqual((row["material_grade"], row["code"]), (grade, code))

    def test_optional_explicit_net_column_and_old_workbooks_after_spec_change(self):
        import_materials_from_excel(self.conn, self.workbook(357))
        self.assertIsNone(self.repo.costing_candidates("KA8057")[0]["net_weight"])
        import_materials_from_excel(self.conn, self.workbook(357, ["备注", "净重（kg/件）"], ["", "0.954"]))
        import_materials_from_excel(self.conn, self.workbook(358))
        self.assertEqual(self.repo.costing_candidates("KA8057")[0]["net_weight"], "0.954")
        with self.assertRaisesRegex(ValueError, "单件下料重量"):
            import_materials_from_excel(self.conn, self.workbook(1))
        self.assertEqual(self.repo.costing_candidates("KA8057")[0]["spec"], "2.5×358×1260")
        upsert_material_item(self.conn, self.row | {"net_weight": "0.8"})
        with self.assertRaisesRegex(ValueError, "多条记录"):
            import_materials_from_excel(self.conn, self.workbook(359))
        self.assertEqual(len(self.repo.costing_candidates("KA8057")), 2)
