import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from openpyxl import Workbook

from app.database import connect
from app.modules.costing.domain import CostingValidationError
from app.modules.costing.weight_lookup import CostWeightLookup
from app.modules.materials.bom_query import MaterialBOM
from app.modules.materials.bom_store import update_bom
from app.modules.tubes.repository import TubeUnitOfWork
from app.modules.tubes.service import TubeService


class TubeCodeIdentityTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.path = self.root / "tubes.sqlite3"
        self.tubes = TubeService(lambda: TubeUnitOfWork(self.path))
        self.tube = dict(code="KE1001", tube_type="普通管", spec_text="Ø35×30", weight_kg="0.5")
        self.lower = self.tube | dict(code="ke1001", spec_text="Ø40×32", weight_kg="")

    def detail(self, code):
        row = self.tubes.bom_detail(code)
        assert row is not None
        return row

    def test_manual_and_excel_writes_do_not_introduce_case_duplicates(self):
        self.tubes.save(self.tube, actor="test")
        with self.assertRaisesRegex(ValueError, "大小写"):
            self.tubes.save(self.lower, actor="test")
        other = self.tubes.save(self.tube | {"code": "OTHER"}, actor="test")
        with self.assertRaisesRegex(ValueError, "大小写"):
            self.tubes.save(self.lower | {"id": other}, actor="test")
        book = Workbook()
        sheet = book.worksheets[0]
        sheet.title = "2026"
        for index, code in enumerate(("NEW", "ke1001"), start=3):
            sheet.cell(index, 4, code)
            sheet.cell(index, 5, "Ø40×32")
            sheet.cell(index, 19, 1.5)
        book.save(self.root / "input.xlsx")
        book.close()
        with self.assertRaisesRegex(ValueError, "大小写"):
            self.tubes.import_workbook(self.root / "input.xlsx", actor="test")
        self.assertEqual([r["code"] for r in self.tubes.bom_catalog()], ["KE1001", "OTHER"])

    def test_historical_case_collision_never_supplies_another_tubes_weight(self):
        original = self.tubes.save(self.tube, actor="test")
        self.assertEqual(self.tubes.costing_candidates("ke1001")[0]["gross_weight"], "0.5")
        with connect(self.path) as conn:
            conn.execute("""INSERT INTO tube_items(code,tube_type,spec_text,created_at,updated_at)
                          VALUES ('ke1001','普通管','Ø40×32','2026-12-01','2026-12-01')""")
            update_bom(conn, dict(action="assembly_save", code="W", name="母件", child_code=["ke1001"],
                                  child_qty=["3"], new_kind=["焊接管"], new_name=["管件"]))
            self.assertTrue(MaterialBOM(conn).page("", "active", 1, "tree", "ke1001")["tube_conflict"])
        lower = self.detail("ke1001")
        self.assertEqual((lower["code"], lower["spec_text"], lower["weight_kg"]), ("ke1001", "Ø40×32", None))
        self.assertEqual(self.detail("KE1001")["weight_kg"], 0.5)
        lookup = CostWeightLookup("fixture", tubes=self.tubes)
        for code in ("ke1001", "Ke1001", "KE1001"):
            with self.assertRaisesRegex(CostingValidationError, "大小写"):
                lookup.candidates(code, "tube")
        for fields in ({"borrowed_codes": "ke1001"}, {"borrowed_from": "ke1001"}):
            with self.assertRaisesRegex(ValueError, "大小写"):
                self.tubes.save(self.tube | {"code": "SECOND"} | fields, actor="test")
        self.tubes.save(self.tube | {"id": original, "code": "NEW"}, actor="test")
        self.assertEqual(self.tubes.costing_candidates("ke1001"), [])

    def test_unique_lowercase_alias_and_source_preserve_their_real_spelling(self):
        self.tubes.save(self.lower | {"weight_kg": "1.5"}, actor="test")
        self.tubes.save(self.tube | {"code": "ALIAS", "borrowed_from": "KE1001"}, actor="test")
        self.assertEqual(self.detail("alias")["source_code"], "ke1001")
        self.tubes.save(self.tube | {"code": "OTHER", "borrowed_codes": "KE1001"}, actor="test")
        self.assertEqual(len(self.tubes.bom_catalog()), 3)
        self.assertEqual(self.detail("ALIAS")["source_code"], "OTHER")
        self.assertEqual(self.detail("ke1001")["source_code"], "OTHER")

    def test_excel_borrow_resolves_a_unique_lowercase_source_in_either_row_order(self):
        book = Workbook()
        page = book.worksheets[0]
        page.title = "2026"
        for index, code in enumerate(("ke1002", "ke1001", "ke1003"), start=3):
            page.cell(index, 4, code)
            page.cell(index, 5, "Ø40×32")
            page.cell(index, 19, 1.5 if index == 4 else 0.5)
            if index != 4:
                page.cell(index, 12, "借用 ke1001")
        path = self.root / "borrow.xlsx"
        book.save(path)
        book.close()
        self.assertEqual(self.tubes.import_workbook(path, actor="test"), 3)
        for alias in ("ke1002", "ke1003"):
            self.assertEqual(self.detail(alias)["source_code"], "ke1001")
            self.assertEqual(self.detail(alias)["weight_kg"], 1.5)
