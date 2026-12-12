from io import BytesIO
from zipfile import ZipFile

from openpyxl import Workbook

from tests.test_inquiry_quote_prices import cached_formulas
from tests.test_web_inquiry_headerless import source_workbook
from tests.web_app_test_base import WebAppTestBase


class TestQuoteSheetRules(WebAppTestBase):
    def setUp(self):
        from app.modules.customers.factory import get_customer_service
        from app.modules.products.factory import get_product_service
        from app.modules.quotes.factory import get_quote_service

        self.login()
        self.quotes = get_quote_service()
        if not get_customer_service().find_by_name("批量报价"):
            get_customer_service().create("批量报价", actor="tester")
        for code in ("KQQ1", "KQQ2"):
            get_product_service().save({"bld_no": code, "active": "1"}, actor="tester")

    def import_preview(self, content, suffix=".xlsx"):
        return self.client.post("/quotes/import/preview", data={
            "quote_file": (BytesIO(content), "quotation" + suffix), "customer_name": "批量报价", "currency": "CNY",
        }, follow_redirects=True)

    def test_use_physical_coordinates_for_short_or_oversized_declared_area(self):
        book = Workbook()
        sheet = book.active
        sheet.append(("BLD号", "含税单价", "客户编码"))
        sheet.append(("KQQ1", 50, "A"))
        sheet["A10"], sheet["B10"], sheet["C10"] = "KQQ2", "=30+30", "B"
        sheet["A12"], sheet["B12"] = "KQQ2", "=1+2"
        sheet["XFD12"].number_format = "0.00"
        buf = BytesIO()
        book.save(buf)
        cached = cached_formulas(buf, {"B10": ("n", "60")})
        for bounds in (b"A1:B2", b"A1:XFD1048576"):
            with self.subTest(bounds=bounds):
                path = self.root / "history.xlsx"
                with ZipFile(cached) as source, ZipFile(path, "w") as target:
                    for name in source.namelist():
                        data = source.read(name)
                        if name == "xl/worksheets/sheet1.xml":
                            self.assertIn(b"A1:XFD12", data)
                            data = data.replace(b"A1:XFD12", bounds)
                        target.writestr(name, data)
                preview = self.quotes.preview_import(path, customer_name="批量报价", currency="CNY")
                self.assertEqual(preview["counts"], {"total": 3, "valid": 2, "invalid": 1})
                first, second, bad = preview["rows"]
                self.assertEqual((first["customer_product_code"], first["tax_price"]), ("A", 50))
                self.assertEqual((second["row"], second["customer_product_code"], second["tax_price"]), (10, "B", 60))
                self.assertIn("B12 公式缺少计算结果", bad["error"])
                payload = self.quotes.encode_import_rows(preview["rows"])
                self.assertEqual(self.quotes.apply_import_payload(payload, actor="tester"), (2, 1))

    def test_repeated_aliases_stop_before_offering_apply(self):
        for suffix in (".xls", ".xlsx"):
            for headers, coordinates in (
                (("BLD号", "含税单价", "日期", "BLD NO.", "TAX PRICE", "DATE"), "A、D 列；B、E 列；C、F 列"),
                (("BLD号", "含税单价", "含税价格"), "B、C 列"),
                (("BLD", "NET PRICE", "报价日期", "DATE"), "C、D 列"),
                (("BLD", "NET PRICE", "BLD NO."), "A、C 列"),
            ):
                with self.subTest(suffix=suffix, headers=headers):
                    data = source_workbook(suffix, {"报价": [("历史价格",), headers, ("KQQ1", 80, 99)]})
                    response = self.import_preview(data, suffix)
                    self.assertIn(f"第 2 行表头重复（{coordinates}）", response.text)
                    self.assertNotIn("确认导入报价记录", response.text)

    def test_real_cells_beyond_import_area_require_review(self):
        for coordinate in ("IW2", "A100001"):
            book = Workbook()
            sheet = book.active
            sheet.append(("BLD号", "含税单价"))
            sheet.append(("KQQ1", 50))
            sheet[coordinate] = "KQQ2"
            buf = BytesIO()
            book.save(buf)
            response = self.import_preview(buf.getvalue())
            self.assertIn("列超出范围", response.text)
            self.assertNotIn("确认导入报价记录", response.text)
