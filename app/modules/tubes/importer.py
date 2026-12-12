from __future__ import annotations

from contextlib import closing
from pathlib import Path

from openpyxl import load_workbook
from openpyxl.cell.cell import ERROR_CODES

from .domain import TubeImportRow, row_from_2026


def load_tube_rows(workbook_path: Path) -> list[TubeImportRow]:
    with (closing(load_workbook(workbook_path, read_only=True, data_only=True)) as workbook,
          closing(load_workbook(workbook_path, read_only=True)) as original):
        if "2026" not in workbook.sheetnames:
            raise ValueError("未找到“2026”明细表。")
        sheet = workbook["2026"]
        raw = original["2026"]
        # The legacy file declares A1 as its entire range. Scan actual rows in both views.
        sheet.reset_dimensions()
        raw.reset_dimensions()
        rows: list[TubeImportRow] = []
        pairs = zip(raw.iter_rows(min_row=3, max_col=19),
                    sheet.iter_rows(min_row=3, max_col=19, values_only=True), strict=True)
        for row_number, (formulas, cells) in enumerate(pairs, start=3):
            if formulas[3].value is None:
                continue
            for index, label in ((3, "管件编号"), (11, "借用说明"), (17, "数量")):
                if cells[index] in ERROR_CODES or (formulas[index].data_type == "f" and cells[index] in (None, "")):
                    raise ValueError(f"2026 第 {row_number} 行{label}没有有效结果，请核对并用 Excel 重算保存。")
            row = row_from_2026(cells, row_number)
            if row is not None:
                rows.append(row)
        if not rows:
            raise ValueError("“2026”明细表没有可导入的管件行。")
        return rows
