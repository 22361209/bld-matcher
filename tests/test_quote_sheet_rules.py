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

    def test_import_preserves_fractional_digits_until_quote_settlement(self):
        for suffix in (".xls", ".xlsx"):
            with self.subTest(suffix=suffix):
                path = self.root / ("exact-quotes" + suffix)
                path.write_bytes(source_workbook(suffix, {"报价": [
                    ("BLD号", "含税单价"),
                    ("KQQ1", "2.675049999999999999999"),
                    ("KQQ2", "2.67505"),
                    ("UNKNOWN", "12.3"),
                ]}))
                preview = self.quotes.preview_import(path, customer_name="批量报价", currency="CNY")
                self.assertEqual(preview["counts"], {"total": 3, "valid": 2, "invalid": 1})
                payload = self.quotes.encode_import_rows(preview["rows"])
                number, _, _, _ = self.quotes.confirm_import(payload, actor="tester")
                rows = self.quotes.records_by_quote_no(number)
                self.assertEqual([row.tax_price for row in rows], [2.675, 2.6751])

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

    def preview_form(self, rows):
        from tests.test_web_inquiry_headerless import FormFields

        data = source_workbook(".xlsx", {"历史": [("BLD号", "含税单价"), *rows]})
        page = self.import_preview(data)
        return FormFields(page.text).forms["/quotes/import/apply"]

    def test_reusing_bld_or_renaming_customer_cancels_entire_confirmation(self):
        from app.modules.products.factory import get_product_service

        product = get_product_service()
        form = self.preview_form([("KQQ1", 80), ("KQQ2", 90)])
        count = self.quotes.stats().total
        product.rename_bld_no("KQQ2", "KQQ3", actor="tester", backup_path=self.root / "qq-backup.db")
        product.save({"bld_no": "KQQ2", "active": "1", "price_cny": 200}, actor="tester")
        reply = self.client.post("/quotes/import/apply", data=form, follow_redirects=True)
        self.assertIn("重新预览", reply.text)
        self.assertEqual(self.quotes.stats().total, count)
        form = self.preview_form([("KQQ1", 80)])
        with self.web.connect(self.web.DB_PATH) as conn:
            conn.execute("UPDATE customers SET sync_id='new-customer' WHERE name='批量报价'")
        reply = self.client.post("/quotes/import/apply", data=form, follow_redirects=True)
        self.assertIn("重新预览", reply.text)
        self.assertEqual(self.quotes.stats().total, count)

    def test_large_preview_retries_once_and_keeps_first_and_last_price(self):
        from unittest.mock import patch
        from urllib.parse import urlencode

        count = self.quotes.stats().total
        form = self.preview_form([("KQQ1", i) for i in range(1, 1251)])
        self.assertLess(len(urlencode(form)), 1024)
        with patch.dict(self.web.app.config, TESTING=False):
            for _ in range(2):
                reply = self.client.post("/quotes/import/apply", data=form)
                self.assertEqual(reply.status_code, 302)
        self.assertEqual(self.quotes.stats().total, count + 1250)
        last = self.quotes.latest(customer_name="批量报价", bld_no="KQQ1")
        records = self.quotes.records_by_quote_no(last.quote_no)
        self.assertEqual([r.tax_price for r in records], list(range(1, 1251)))
        new = self.preview_form([("KQQ1", 20)])
        self.client.post("/quotes/import/apply", data=new)
        self.assertEqual(self.quotes.stats().total, count + 1251)

    def test_modified_preview_and_source_are_rejected(self):
        count = self.quotes.stats().total
        form = self.preview_form([("KQQ1", 81)])
        self.client.post("/quotes/import/apply", data={**form, "payload": form["payload"] + "x"})
        newest = max((self.root / "uploads").rglob("quote-records-*.xlsx"), key=lambda p: p.stat().st_mtime_ns)
        newest.write_bytes(b"changed")
        self.client.post("/quotes/import/apply", data=form)
        self.assertEqual(self.quotes.stats().total, count)

    def test_failed_receipt_rolls_back_and_concurrent_retries_return_one_number(self):
        from concurrent.futures import ThreadPoolExecutor
        from time import time
        from unittest.mock import patch

        from app.modules.quotes.repository import SQLiteQuoteRepository
        from app.modules.quotes.service import QuoteImportError

        count = self.quotes.stats().total
        path = self.root / "test-consistency.xlsx"
        path.write_bytes(source_workbook(".xlsx", {"历史": [("BLD号", "含税单价"), ("KQQ1", 80)]}))
        preview = self.quotes.preview_import(path, customer_name="批量报价", currency="CNY")
        payload = self.quotes.encode_import_rows(preview["rows"])
        with patch.object(SQLiteQuoteRepository, "finish_import", side_effect=RuntimeError("no receipt")):
            with self.assertRaisesRegex(RuntimeError, "no receipt"):
                self.quotes.confirm_import(payload, actor="tester")
        self.assertEqual(self.quotes.stats().total, count)
        with ThreadPoolExecutor(2) as executor:
            results = list(executor.map(lambda _: self.quotes.confirm_import(payload, actor="tester"), range(2)))
        self.assertEqual(results[0][:3], results[1][:3])
        self.assertCountEqual([item[3] for item in results], [False, True])
        with patch("app.modules.quotes.import_preview.time", return_value=time() + 3700):
            with self.assertRaises(QuoteImportError):
                self.quotes.confirm_import(payload, actor="tester")
        self.assertEqual(self.quotes.stats().total, count + 1)

    def test_case_variants_across_batches_still_identify_one_product(self):
        path = self.root / "test-case.xlsx"
        path.write_bytes(source_workbook(".xlsx", {"历史": [
            ("BLD号", "含税单价"), ("KQQ1", 80), *((f"KX{i}", 10) for i in range(880)), ("kqq1", 90),
        ]}))
        preview = self.quotes.preview_import(path, customer_name="批量报价", currency="CNY")
        self.assertEqual(preview["counts"]["valid"], 2)
