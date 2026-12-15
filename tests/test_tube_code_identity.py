import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from openpyxl import Workbook, load_workbook

from app.database import connect
from app.modules.costing.domain import CostingValidationError
from app.modules.costing.service import CostingService
from app.modules.materials.bom_query import MaterialBOM
from app.modules.materials.bom_store import update_bom
from app.modules.tubes.repository import TubeUnitOfWork
from app.modules.tubes.service import TubeService
from tests.workbook_fixture import write_fixture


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
        costs = CostingService(self.path)
        for code in ("ke1001", "Ke1001", "KE1001"):
            with self.assertRaisesRegex(CostingValidationError, "大小写"):
                costs.lookup_prices(code)
            with self.assertRaisesRegex(ValueError, "大小写"):
                self.tubes.costing_candidates(code)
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

    def tube_workbook(self, *records):
        book = Workbook()
        page = book.worksheets[0]
        page.title = "2026"
        for index, (code, weight, note, count) in enumerate(records, 3):
            page.cell(index, 4, code)
            page.cell(index, 5, "Ø40×32")
            page.cell(index, 12, note)
            for col, value in enumerate((40, 32, .1, 0, 0, count, weight), 13):
                page.cell(index, col, value)
        path = self.root / "test.xlsx"
        book.save(path)
        book.close()
        return path

    def test_workbook_rejects_unclear_numeric_grouping_before_any_rows_are_written(self):
        for amount in ("0,75", "1,2,3", "0,750", "1,23.40"):
            path = self.tube_workbook(("OK", "0.50", "", 1), ("KE7001", amount, "", 1))
            with self.subTest(amount=amount), self.assertRaisesRegex(ValueError, "第 4 行.*KE7001.*S 列"):
                self.tubes.import_workbook(path, actor="test")
            self.assertIsNone(self.tubes.bom_detail("OK"))
        path = self.tube_workbook(("OK", "0.50", "", 1), ("KE7001", "1,234.50", "", 1))
        self.assertEqual(self.tubes.import_workbook(path, actor="test"), 2)
        self.assertEqual(self.detail("KE7001")["weight_kg"], 1234.5)
        self.assertEqual(self.detail("OK")["weight_kg"], .5)

    def test_workbook_rejects_direct_and_normalized_duplicates_before_writing(self):
        for a, b, weight in (("KE6111", "KE6111", .2), ("KE6111", "KE6111", .9),
                             ("KE6444(A)", "KE6444(B)", .8), ("KE6511", "ke6511", .4)):
            path = self.tube_workbook(("NEW", .5, "", 1), (a, .2, "", 1), (b, weight, "", 1))
            with self.subTest(a=a, b=b, weight=weight), self.assertRaisesRegex(ValueError, "第 4 行.*第 5 行"):
                self.tubes.import_workbook(path, actor="test")
            self.assertEqual(self.tubes.bom_catalog(), [])

    def test_workbook_fallback_is_per_tube_and_does_not_overwrite_special_manual_weight(self):
        path = self.tube_workbook(("KE3001", "=M3*N3", "一只产品用2个管", 2), ("KE3002", None, "", 1))
        self.tubes.import_workbook(path, actor="test")
        for code in ("KE3001", "KE3002"):
            self.assertEqual(self.tubes.costing_candidates(code)[0]["gross_weight"], "0.355104")
        self.tubes.save(self.tube | {"code": "KG6028", "weight_kg": "0.75"}, actor="test")
        for weight in (None, "=M4*N4", .9):
            path = self.tube_workbook(("NEW", .1, "", 1), ("KG6028", weight, "", 1))
            with self.subTest(weight=weight), self.assertRaisesRegex(ValueError, "第 4 行.*KG6028.*手工"):
                self.tubes.import_workbook(path, actor="test")
            self.assertEqual(self.detail("KG6028")["weight_kg"], .75)
            self.assertIsNone(self.tubes.bom_detail("NEW"))

    def test_missing_weight_and_incomplete_dimensions_cannot_erase_existing_weight(self):
        self.tubes.save(self.tube, actor="test")
        path = self.tube_workbook(("KE1001", "=M3*N3", "", 1))
        with self.assertRaisesRegex(ValueError, "第 3 行.*KE1001.*手工重量"):
            self.tubes.import_workbook(path, actor="test")
        self.assertEqual(self.detail("KE1001")["weight_kg"], .5)
        book = load_workbook(path)
        book["2026"]["O3"] = None
        book.save(path)
        book.close()
        with self.assertRaisesRegex(ValueError, "第 3 行.*KE1001.*重量"):
            self.tubes.import_workbook(path, actor="test")
        self.assertEqual(self.detail("KE1001")["weight_kg"], .5)

    def test_cached_group_weight_is_verified_against_single_weight_before_import(self):
        single = "=(M3^2-N3^2)/4*0.02466*(O3+P3+Q3)"
        for formula, result in ((single + "*R3", .710208), (single, .355104), (single, .9)):
            path = self.tube_workbook(("KE7001", formula, "一只产品用2个管", 2))
            book = load_workbook(path)
            write_fixture(path, book, {"2026": {"S3": result}})
            book.close()
            if result == .9:
                with self.assertRaisesRegex(ValueError, "第 3 行.*KE7001.*单根"):
                    self.tubes.import_workbook(path, actor="test")
            else:
                self.tubes.import_workbook(path, actor="test")
            self.assertEqual(self.detail("KE7001")["weight_kg"], .355104)

    def test_borrowed_source_preserves_suffix_and_requires_unambiguous_shorthand(self):
        path = self.tube_workbook(("KE2001", .2, "", 1), ("KE2001A", .9, "", 1),
                                  ("KE2002", None, "借用KE2001A", 1), ("KE2003", .3, "", 1),
                                  ("KE2004", None, "借用2003", 1), ("KE2001-B", .8, "", 1),
                                  ("KE2005", None, "借用KE2001-B，已核对", 1))
        self.tubes.import_workbook(path, actor="test")
        for alias, source, weight in (("KE2002", "KE2001A", .9), ("KE2004", "KE2003", .3),
                                      ("KE2005", "KE2001-B", .8)):
            self.assertEqual(self.detail(alias)["source_code"], source)
            self.assertEqual(self.detail(alias)["weight_kg"], weight)
        for note in ("借用2001", "借用2001管", "借用KE2001A/KE2001", "借用KE2001A、借用KE2001", "借用KE2001C", "=L2"):
            path = self.tube_workbook(("KE2002", None, note, 1))
            with self.subTest(note=note), self.assertRaisesRegex(ValueError, "第 3 行.*借用"):
                self.tubes.import_workbook(path, actor="test")
            self.assertEqual(self.detail("KE2002")["source_code"], "KE2001A")
            self.assertEqual(self.detail("KE2002")["weight_kg"], .9)
