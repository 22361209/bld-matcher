from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
import unittest
from unittest.mock import patch

from openpyxl import Workbook, load_workbook
from openpyxl.chart import BarChart, Reference

from app import material_sheet as sheets
from tests.test_costing_import import write_fixture


class MaterialSheetTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.plan = self.root / "plan.xlsx"
        self.materials = self.root / "materials.xlsx"

    @staticmethod
    def _row(model: str, *, pieces: str | None = "4", width: str | int | None = "312", length: int | date = 1260):
        return [model, "KA", "冲压件", "", "主板", "旧规格", pieces, "", "2.5", width, length]

    def _write_materials(self, *rows, merged=False):
        with closing(Workbook()) as book:
            sheet = book.worksheets[0]
            sheet.title = "材料数据"
            sheet.append(["型号", "编码", "类别", "车型", "名称", "规格", "只数", "单重", "厚", "宽", "长"])
            for row in rows:
                sheet.append(row)
            if merged:
                sheet.merge_cells("F2:F3")
            book.save(self.materials)

    def test_template_and_numeric_text_round_trip_preserve_workbook_layout(self):
        sheets.create_plan_template(self.plan)
        with closing(load_workbook(self.plan)) as book:
            sheet = book["生产计划"]
            self.assertIn("A1:G1", sheet.merged_cells)
            self.assertEqual((sheet.freeze_panes, sheet.auto_filter.ref), ("A3", "A2:G9"))
            self.assertEqual([cell.value for cell in sheet[2]], sheets.PLAN_HEADERS)
            sheet["A3"] = 8018
            sheet["C3"] = "1000"
            book.save(self.plan)
        self._write_materials(self._row("8018"), self._row("8060", pieces=None))
        output, result = sheets.generate_material_sheet(self.materials, self.plan, self.root)
        self.assertEqual((result["plan_count"], result["detail_count"], result["total_bars"]), (7, 1, 250))
        self.assertEqual(result["missing"][0], "8060")
        with closing(load_workbook(output)) as book:
            self.assertEqual(book.sheetnames, ["总汇总", "料单明细", "按规格汇总", "生产需求", "检查提醒"])
            total, detail = book["总汇总"], book["料单明细"]
            self.assertIn("A1:D1", total.merged_cells)
            self.assertEqual((total.freeze_panes, total.auto_filter.ref), ("A7", "A6:D7"))
            self.assertEqual((detail.freeze_panes, detail.auto_filter.ref), ("A2", "A1:Q2"))
            self.assertEqual([cell.value for cell in detail[1]], sheets.DETAIL_HEADERS)
            self.assertEqual([detail[pos].value for pos in ("A2", "C2", "H2", "I2", "J2")],
                             ["8018", 1000, "2.5×312×1260", 4, 250])
            self.assertEqual(detail["K2"].number_format, "0.0000")
            self.assertEqual(detail["L2"].number_format, "0.00")

    def test_plan_preserves_displayed_models_and_detects_duplicate_header_groups(self):
        with closing(Workbook()) as book:
            sheet = book.active
            sheet.append(["型号", "计划数/只"])
            sheet.append([123, 100])
            sheet["A2"].number_format = "00000"
            sheet.append(["123", 100])
            book.save(self.plan)
            _, rows = sheets.read_plan(self.plan)
            self.assertEqual([r["model"] for r in rows], ["00123", "123"])
            sheet["C1"], sheet["D1"] = "型号", "计划数/只"
            for model, qty in ((None, None), ("123", 100)):
                sheet["C2"], sheet["D2"] = model, qty
                book.save(self.plan)
                with self.assertRaisesRegex(ValueError, "C1.*重复"):
                    sheets.read_plan(self.plan)

    def test_plan_without_an_active_data_sheet_is_rejected(self):
        with closing(Workbook()) as book:
            sheet = book.worksheets[0]
            sheet.append(["型号", "计划数/只"])
            sheet.append(["KA", 100])
            chart = BarChart()
            chart.add_data(Reference(sheet, min_col=2, min_row=2, max_row=2))
            chartsheet = book.create_chartsheet("图表")
            chartsheet.add_chart(chart)
            book.active = chartsheet
            book.save(self.plan)
        with self.assertRaisesRegex(ValueError, "活动工作表"):
            sheets.read_plan(self.plan)
        empty = Workbook()
        empty.remove(empty.worksheets[0])
        with patch.object(sheets, "load_workbook", return_value=empty), self.assertRaisesRegex(ValueError, "活动工作表"):
            sheets.read_plan(self.plan)

    def test_plan_missing_and_non_numeric_quantities_identify_the_row(self):
        for value, expected in ((None, "缺少 计划数/只"), (date(2026, 12, 1), "计划数/只 不是数字")):
            with self.subTest(value=value), closing(Workbook()) as book:
                sheet = book.worksheets[0]
                sheet.append(["型号", "计划数/只"])
                sheet.append(["KA", value])
                book.save(self.plan)
                with self.assertRaisesRegex(ValueError, f"生产计划第 2 行.*{expected}"):
                    sheets.read_plan(self.plan)

    def test_invalid_plan_rows_cannot_disappear_or_offset_other_requirements(self):
        for code, quantity, coordinate in (
            ("=8000+57", 200, "A4"), (None, 200, "A4"), ("#N/A", 200, "A4"), ("=8000+57", "=200", "A4"),
            ("8057", "=200", "C4"), ("8057", -100, "C4"), ("8057", "NaN", "C4"),
            ("8057", "Infinity", "C4"), ("8057", True, "C4"),
        ):
            with self.subTest(code=code, quantity=quantity), closing(Workbook()) as book:
                sheet = book.worksheets[0]
                sheet.append(sheets.PLAN_HEADERS)
                sheet.append(["8057", "", 100])
                sheet.append([])
                sheet.append([code, "", quantity])
                book.save(self.plan)
                with self.assertRaisesRegex(ValueError, coordinate):
                    sheets.read_plan(self.plan)
        with closing(Workbook()) as book:
            sheet = book.worksheets[0]
            sheet.append(sheets.PLAN_HEADERS)
            sheet.append([])
            sheet.append(["=8000+57", "", "=2*100"])
            write_fixture(self.plan, book, {sheet.title: {"A3": 8057, "C3": 200}})
        _, plans = sheets.read_plan(self.plan)
        self.assertEqual([(row["model"], row["qty"]) for row in plans], [("8057", 200)])

    def test_concurrent_exports_publish_complete_different_files_and_remove_staging_on_failure(self):
        self._write_materials(self._row("8057"))
        data = sheets.read_materials(self.materials)
        outputs = self.root / "out"
        ready = Barrier(2, timeout=5)
        write = sheets.write_output

        def together(*args):
            ready.wait()
            return write(*args)

        def generate(qty):
            return sheets.generate_material_sheet_from_rows(data, "同名", [dict(model="8057", qty=qty)], outputs)

        with patch.object(sheets, "write_output", together), ThreadPoolExecutor(2) as pool:
            results = list(pool.map(generate, (100, 200)))
        for path, summary in results:
            with closing(load_workbook(path, data_only=True)) as book:
                self.assertEqual(book["总汇总"]["B2"].value, summary["total_qty"])
        with patch.object(sheets, "write_output", side_effect=OSError), self.assertRaises(OSError):
            generate(300)
        with self.assertRaisesRegex(ValueError, "超出计算范围"):
            generate(1e308)
        self.assertEqual({p.name for p in outputs.iterdir()}, {"同名料单.xlsx", "同名料单_2.xlsx"})

    def test_sync_preserves_incomplete_or_invalid_rows_but_reader_reports_invalid_numbers(self):
        self._write_materials(
            self._row("A"), self._row("B", width=None), self._row("C", pieces=None),
            self._row("D", length=date(2026, 12, 1)), self._row("E", width="invalid"),
        )
        self.assertEqual(sheets.sync_material_specs_from_dimensions(self.materials), 1)
        self.assertEqual(sheets.sync_material_specs_from_dimensions(self.materials), 0)
        with closing(load_workbook(self.materials)) as book:
            self.assertEqual([cell.value for cell in book["材料数据"]["F"][1:]], ["2.5×312×1260"] + ["旧规格"] * 4)
        with self.assertRaisesRegex(ValueError, "材料数据第 5 行的 长度 不是数字"):
            sheets.read_materials(self.materials)
        self._write_materials(self._row("A", pieces="invalid"))
        with self.assertRaisesRegex(ValueError, "材料数据第 2 行的 下料只数 不是数字"):
            sheets.read_materials(self.materials)

    def test_merged_spec_cell_rejects_refresh_before_any_change_is_saved(self):
        self._write_materials(self._row("A"), self._row("B", width=217), merged=True)
        before = self.materials.read_bytes()
        with self.assertRaisesRegex(ValueError, "第 3 行.*合并单元格"):
            sheets.sync_material_specs_from_dimensions(self.materials)
        self.assertEqual(self.materials.read_bytes(), before)
