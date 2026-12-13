from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from app.matcher import ProductCatalog
from app.modules.inquiry.domain import PriceOptions
from app.modules.inquiry.infrastructure import WorkbookInquiryEngine
from app.modules.inquiry.service import InquiryService


class InquiryNumberAnalysisTest(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.engine = WorkbookInquiryEngine(
            base_dir=self.root, upload_dir=self.root / "uploads", output_dir=self.root / "outputs",
        )
        self.catalog = ProductCatalog([
            {"BLD NO.": "K1234A", "OE NO.1": "0012345", "price_cny": 80.19, "product_status": "2个衬套"},
            {"BLD NO.": "K1234B", "OE NO.1": "OE-002", "price_cny": 55},
        ])
        provider = Mock()
        provider.catalog.return_value = self.catalog
        self.service = InquiryService(provider, self.engine, Mock(), Mock())

    def test_no_export_matches_workbook_for_all_price_modes_without_writing_xlsx(self) -> None:
        numbers = ["0012345", "OE", "OE-002", "0012345;OE-002", "1234", "NO-HIT", "0012345", "+++"]
        for mode in ("none", "tax", "net", "usd"):
            with self.subTest(mode=mode):
                payload = {"numbers": numbers, "price_mode": mode, "exchange_rate": "7.2"}
                with patch("app.modules.inquiry.infrastructure._plain_number_cells", return_value=False):
                    reference = self.service.run_numbers(payload, export=False, actor="test")
                with patch.object(self.engine, "write_numbers_workbook", side_effect=AssertionError("unexpected XLSX")):
                    actual = self.service.run_numbers(payload, export=False, actor="test")
                self.assertEqual(actual.summary, reference.summary)
                self.assertEqual(actual.api_payload(), reference.api_payload())
                self.assertEqual(actual.legacy_payload(), reference.legacy_payload())
                self.assertEqual(actual.summary["rows"][0]["oe"], "0012345")
                self.assertEqual(actual.summary["rows"][1]["oe"], "OE")
                self.assertEqual(actual.summary["rows"][1]["adjustment_key"], "sheet:1:row:3")
                self.assertEqual(actual.summary["rows"][2]["adjustment_key"], "sheet:1:row:4")

    def test_special_cells_use_real_workbook_and_keep_source_row_numbers(self) -> None:
        for special in ("=12345", "#N/A", "OE-002\n0012345", "参考002", "X" * 32768):
            with self.subTest(special=special[:12]):
                numbers = ["0012345", special, "OE-002"]
                with patch.object(self.engine, "write_numbers_workbook", wraps=self.engine.write_numbers_workbook) as write:
                    summary, source = self.engine.analyze_numbers(numbers, self.catalog, PriceOptions("tax"))
                write.assert_called_once()
                self.assertIsNone(source)
                self.assertEqual(summary["rows"][-1]["adjustment_key"], "sheet:1:row:4")
                if special.startswith("="):
                    self.assertEqual([row["row"] for row in summary["rows"]], [2, 4])

    def test_editable_preview_and_download_keep_real_workbooks(self) -> None:
        for export in (False, True):
            with self.subTest(export=export):
                source = self.root / f"source-{export}.xlsx"
                output = self.root / "result.xlsx" if export else None
                summary, recorded = self.engine.analyze_numbers(
                    ["0012345", "OE-002"], self.catalog, PriceOptions("usd", 7.2),
                    persistent_source_path=source, output_path=output,
                )
                self.assertEqual(recorded, source)
                self.assertTrue(source.is_file())
                self.assertEqual(summary["matched"], 2)
                if output is not None:
                    self.assertTrue(output.is_file())
