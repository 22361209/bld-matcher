from __future__ import annotations

import io
import json
import re
from pathlib import Path
from unittest.mock import patch
from xml.etree import ElementTree
from zipfile import ZipFile

import xlrd
import xlwt
from openpyxl import Workbook, load_workbook

from tests.test_web_inquiry_headerless import FormFields
from tests.web_app_test_base import WebAppTestBase


def cached_formulas(source, results):
    """Add the saved formula results Excel supplies but openpyxl does not calculate."""
    target = io.BytesIO()
    with ZipFile(source) as original, ZipFile(target, "w") as output:
        for name in original.namelist():
            data = original.read(name)
            if name == "xl/worksheets/sheet1.xml":
                sheet = ElementTree.fromstring(data)
                for address, (kind, value) in results.items():
                    cell = sheet.find(f".//{{*}}c[@r='{address}']")
                    cell.set("t", kind)
                    cell.find("{*}v").text = value
                data = ElementTree.tostring(sheet)
            output.writestr(name, data)
    return target


class TestInquiryQuotePrices(WebAppTestBase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        from app.modules.customers.factory import get_customer_service
        from app.modules.products.factory import get_product_service
        from app.modules.quotes.factory import get_quote_service

        get_customer_service().create("报价确认客户", actor="tester")
        cls.quotes = get_quote_service()
        for code, price in [("KWQ01", "80"), ("KWQ02", "88"), ("KWQ03", "80.19"), ("KWQ04", "1.10")]:
            get_product_service().save({
                "bld_no": code, "oe_no_1": "OE-" + code, "price_cny": price, "active": "1",
            }, actor="tester")

    def upload(self, rows, *, suffix="xlsx", cached=None, expected_error=None):
        self.login()
        source = io.BytesIO()
        values = [["客户编码", "参考号"], *rows]
        if suffix == "xls":
            book = xlwt.Workbook()
            sheet = book.add_sheet("询价")
            for i, row in enumerate(values):
                for j, cell in enumerate(row):
                    sheet.write(i, j, cell)
        else:
            book = Workbook()
            for row in values:
                book.active.append(row)
        book.save(source)
        if cached:
            source = cached_formulas(source, cached)
        source.seek(0)
        filename = "询价." + suffix
        page = self.client.post("/match", data={"inquiry": (source, filename)})
        self.assertEqual(page.status_code, 200)
        html = page.get_data(as_text=True)
        selection = {
            "upload_path": re.search(r'name="upload_path" value="([^"]+)"', html).group(1),
            "original_filename": filename,
            "output_name": re.search(r'name="output_name" value="([^"]+)"', html).group(1),
            "match_columns": ["1"],
            "customer_code_column": "0",
        }
        result = self.client.post("/match/column", data=selection)
        self.assertEqual(result.status_code, 200)
        if expected_error:
            self.assertIn(expected_error, result.get_data(as_text=True))
            self.assertNotIn('id="inquiry-quote-prices"', result.get_data(as_text=True))
        else:
            self.assertIn('id="inquiry-quote-prices"', result.get_data(as_text=True))
            selection["preview_rows"] = FormFields(result.text).forms["/match/write-quotes"]["preview_rows"]
        return {**selection, "customer_name": "报价确认客户", "price_mode": "tax"}

    def write(self, form, *, choices=None, status=200):
        data = dict(form)
        if choices is not None:
            data["quote_price_choices"] = json.dumps(choices)
        response = self.client.post("/match/write-quotes", data=data, headers={"Accept": "application/json"})
        self.assertEqual(response.status_code, status, response.get_data(as_text=True))
        return response.get_json()

    def attachment(self, receipt):
        with self.client.get(receipt["download_url"]) as response:
            self.assertEqual(response.status_code, 200)
            data = response.get_data()
        if receipt["download_filename"].endswith(".xls"):
            sheet = xlrd.open_workbook(file_contents=data).sheet_by_index(0)
            return [sheet.row_values(row) for row in range(1, sheet.nrows)]
        book = load_workbook(io.BytesIO(data), data_only=True)
        try:
            return list(book.active.values)[1:]
        finally:
            book.close()

    def state(self):
        outputs = {path for path in (self.root / "outputs").rglob("*") if path.is_file()}
        return self.quotes.stats().total, outputs

    def test_formula_inputs_match_preview_quotes_and_attachment_without_replacing_formulas(self):
        form = self.upload([
            ["=D2", "=C2", "OE-KWQ01", "CUSTOM-001", "=1+1"],
            ["=D3", "OE-KWQ01", "", 0],
        ], cached={"A2": ("str", "CUSTOM-001"), "B2": ("str", "OE-KWQ01"), "A3": ("n", "0")})
        source = Path(form["upload_path"]).read_bytes()
        preview = self.client.post("/match/column", data=form).get_data(as_text=True)
        self.assertIn("共 2 行，命中 2 行", preview)
        self.assertIn('data-col="customer-code">CUSTOM-001', preview)
        form["inquiry_adjustments"] = json.dumps({
            "sheet:1:row:2": {"expected_bld_no": "KWQ01", "tax_price": "88.33"},
        })
        receipt = self.write(form)
        self.assertEqual((receipt["written"], receipt["skipped"]), (2, 0))
        records = self.quotes.records_by_quote_no(receipt["quote_no"])
        self.assertCountEqual([(r.customer_product_code, r.tax_price) for r in records], [
            ("CUSTOM-001", 88.33), ("0", 80),
        ])
        with self.client.get(receipt["download_url"]) as response:
            book = load_workbook(io.BytesIO(response.get_data()))
        try:
            rows = list(book.active.values)
            self.assertEqual(rows[1][:7], ("=D2", "=C2", "OE-KWQ01", "CUSTOM-001", "=1+1", "KWQ01", 88.33))
            self.assertEqual(rows[2][5:7], ("KWQ01", 80))
        finally:
            book.close()
        self.assertEqual(Path(form["upload_path"]).read_bytes(), source)

    def test_missing_or_failed_input_formulas_stop_before_publishing(self):
        for row, cached, cell in [
            (["C", "=C2", "OE-KWQ01"], None, "B2"),
            (["=D2", "OE-KWQ01"], None, "A2"),
            (["=D2", "OE-KWQ01"], {"A2": ("e", "#REF!")}, "A2"),
        ]:
            with self.subTest(cell=cell, cached=cached):
                message = f"{cell} 公式没有可用的计算结果"
                form = self.upload([row, ["D", "OE-KWQ02"]], cached=cached, expected_error=message)
                before = self.state()
                self.assertIn(message, self.write(form, status=400)["error"])
                self.assertEqual(self.state(), before)

    def test_different_choices_per_group_preserve_rows_and_product_corrections(self):
        form = self.upload([
            ["A", "OE-KWQ01"], ["A", "OE-KWQ02"], ["A", "OE-KWQ01"],
            ["B", "OE-KWQ01"], ["B", "OE-KWQ01"], ["B", "OE-KWQ01"],
            ["B", "OE-KWQ02"], ["B", "unmatched-oe"],
        ])
        form["inquiry_adjustments"] = json.dumps({
            "sheet:1:row:3": {"expected_bld_no": "KWQ02", "target_bld_no": "KWQ01", "tax_price": "90.35"},
            "sheet:1:row:6": {"expected_bld_no": "KWQ01", "tax_price": "0"},
        })
        before = self.state()
        groups = self.write(form, status=409)["price_conflicts"]
        self.assertEqual(self.state(), before)
        self.assertEqual([group["customer_product_code"] for group in groups], ["A", "B"])
        self.assertEqual(groups[0]["options"][0]["sources"], ["sheet:1:row:2", "sheet:1:row:4"])
        self.assertEqual(groups[0]["options"][1]["label"], "含税单价 90.35")
        choices = {groups[0]["key"]: groups[0]["options"][1]["value"], groups[1]["key"]: "all"}
        receipt = self.write(form, choices=choices)
        self.assertEqual((receipt["written"], receipt["skipped"]), (4, 1))
        records = self.quotes.records_by_quote_no(receipt["quote_no"])
        self.assertCountEqual([(r.customer_product_code, r.bld_no, r.tax_price) for r in records], [
            ("A", "KWQ01", 90.35), ("B", "KWQ01", 80), ("B", "KWQ01", 0), ("B", "KWQ02", 88),
        ])
        rows = self.attachment(receipt)
        self.assertEqual([r[3] for r in rows], [90.35, 90.35, 90.35, 80, 0, 80, 88, None])
        self.assertIn("KWQ02 → KWQ01", rows[1][-1])

    def test_deduplicate_by_exported_price_after_net_rounding(self):
        form = self.upload([["C", "OE-KWQ01"], ["C", "OE-KWQ01"]])
        form.update(price_mode="net", inquiry_adjustments=json.dumps({
            "sheet:1:row:3": {"expected_bld_no": "KWQ01", "tax_price": "80.01"},
        }))
        receipt = self.write(form)
        self.assertEqual(receipt["written"], 1)
        record, = self.quotes.records_by_quote_no(receipt["quote_no"])
        self.assertIsNone(record.tax_price)
        self.assertEqual(record.net_price, 73)
        self.assertEqual([row[3] for row in self.attachment(receipt)], [73, 73])

    def test_xls_usd_choice_with_blank_customer_code_hides_tax_price_note(self):
        form = self.upload([["", "OE-KWQ01"], ["", "OE-KWQ01"]], suffix="xls")
        form.update(price_mode="usd", exchange_rate="7.2", inquiry_adjustments=json.dumps({
            "sheet:1:row:3": {"expected_bld_no": "KWQ01", "tax_price": "90"},
        }))
        group, = self.write(form, status=409)["price_conflicts"]
        self.assertEqual(group["customer_product_code"], "")
        self.assertEqual(group["options"][0]["label"], "美金价 10.10")
        receipt = self.write(form, choices={group["key"]: group["options"][0]["value"]})
        record, = self.quotes.records_by_quote_no(receipt["quote_no"])
        self.assertEqual((record.tax_price, record.currency), (10.1, "USD"))
        rows = self.attachment(receipt)
        self.assertEqual([row[3] for row in rows], [10.1, 10.1])
        self.assertNotIn("80.00", str(rows))
        self.assertNotIn("90.00", str(rows))
        self.assertNotIn("含税单价", str(rows))

    def test_half_up_price_matches_api_export_and_persisted_quote(self):
        form = self.upload([["A", "OE-KWQ03"]])
        form.update(price_mode="usd", exchange_rate="7.2")
        receipt = self.write(form)
        record, = self.quotes.records_by_quote_no(receipt["quote_no"])
        self.assertEqual((record.tax_price, record.currency), (10.13, "USD"))
        self.assertEqual(self.attachment(receipt)[0][3], 10.13)
        token = self.create_internal_api_token(scopes=["inquiries:run", "artifacts:read"])
        auth = {"Authorization": f"Bearer {token}"}
        payload = {"numbers": ["OE-KWQ03"], "price_mode": "usd", "exchange_rate": 7.2}
        legacy = self.client.post("/api/internal/inquiry/numbers", json=payload, headers=auth)
        self.assertEqual(legacy.status_code, 200)
        self.assertEqual(legacy.get_json()["rows"][0]["export_price"], 10.13)
        exported = self.client.post(
            "/api/v1/inquiries/export", json={**payload, "source_name": "half-up"},
            headers={**auth, "Idempotency-Key": "usd-half-up-export"},
        )
        self.assertEqual(exported.status_code, 201)
        data = exported.get_json()["data"]
        self.assertEqual(data["rows"][0]["export_price"], 10.13)
        with self.client.get(data["artifact"]["download_url"], headers=auth) as response:
            self.assertEqual(response.status_code, 200)
            book = load_workbook(io.BytesIO(response.get_data()), data_only=True)
            self.assertEqual(book.active.cell(2, 3).value, 10.13)
            book.close()

    def test_rate_beyond_float_precision_agrees_across_workbooks_web_and_both_apis(self):
        for suffix in ("xls", "xlsx"):
            with self.subTest(suffix=suffix):
                form = self.upload([["A", "OE-KWQ03"]], suffix=suffix)
                form.update(price_mode="usd", exchange_rate="7.2000000000000001")
                receipt = self.write(form)
                record, = self.quotes.records_by_quote_no(receipt["quote_no"])
                self.assertEqual((record.tax_price, record.currency), (10.12, "USD"))
                self.assertEqual(self.attachment(receipt)[0][3], 10.12)
        token = self.create_internal_api_token(scopes=["inquiries:run"])
        headers = {"Authorization": f"Bearer {token}", "Idempotency-Key": "exact-usd"}
        raw = '{"numbers":["OE-KWQ03"],"price_mode":"usd","exchange_rate":7.2000000000000001}'
        for path in ("/api/internal/inquiry/numbers", "/api/v1/inquiries/analyze"):
            response = self.client.post(path, data=raw, content_type="application/json", headers=headers)
            self.assertEqual(response.status_code, 200)
            payload = response.get_json()
            self.assertEqual(payload.get("data", payload)["rows"][0]["export_price"], 10.12)

    def test_xlsx_exports_reject_lossy_numeric_cells_before_publishing(self):
        form = self.upload([["A", "OE-KWQ04"]])
        token = self.create_internal_api_token(scopes=["inquiries:run", "artifacts:read"])
        auth = {"Authorization": f"Bearer {token}"}

        def number_export(rate):
            return self.client.post(
                "/api/v1/inquiries/export",
                json={"numbers": ["OE-KWQ04"], "price_mode": "usd", "exchange_rate": rate, "source_name": "precise"},
                headers={**auth, "Idempotency-Key": f"xlsx-precision-{rate}"},
            )

        # The settled value 555555555555555.56 fits a Python float round trip.
        # XLSX would publish 555555555555555.6 instead.
        before = self.state()
        rate = "1.8e-15"
        response = number_export(rate)
        self.assertEqual(response.status_code, 422)
        self.assertEqual(response.get_json()["error"]["code"], "inquiry.xlsx_price_precision")
        form.update(price_mode="usd", exchange_rate=rate)
        response = self.client.post("/match/download", data=form, headers={"Accept": "application/json"})
        self.assertEqual(response.status_code, 400)
        self.assertIn("XLSX 无法精确保存", response.get_json()["error"])
        self.assertIn("XLSX 无法精确保存", self.write(form, status=400)["error"])
        self.assertEqual(self.state(), before)

        # 0.07 must still read back as a numeric cell in both workbooks.
        response = number_export("14")
        self.assertEqual(response.status_code, 201)
        data = response.get_json()["data"]
        self.assertEqual(data["rows"][0]["export_price"], 0.07)
        with self.client.get(data["artifact"]["download_url"], headers=auth) as download:
            self.assertEqual(download.status_code, 200)
            book = load_workbook(io.BytesIO(download.get_data()), data_only=True)
            try:
                self.assertEqual(book.active["C2"].value, 0.07)
            finally:
                book.close()
        receipt = self.write({**form, "exchange_rate": "14"})
        self.assertEqual(self.attachment(receipt)[0][3], 0.07)

    def test_exchange_rate_errors_do_not_create_quotes_or_exports(self):
        form = self.upload([["A", "OE-KWQ03"]])
        token = self.create_internal_api_token(scopes=["inquiries:run"])
        auth = {"Authorization": f"Bearer {token}"}
        before = self.state()
        for index, rate in enumerate(("", "NaN", "Infinity", "-Infinity", "1e999", "1e-999", "abc", 0, -1, True)):
            with self.subTest(rate=rate):
                options = {"price_mode": "usd", "exchange_rate": rate}
                rejected = self.write({**form, **options}, status=400)
                self.assertIn("汇率", rejected["error"])
                download = self.client.post("/match/download", data={**form, **options},
                                            headers={"Accept": "application/json"})
                self.assertEqual(download.status_code, 400)
                payload = {**options, "numbers": ["OE-KWQ03"]}
                legacy = self.client.post("/api/internal/inquiry/analyze", json=payload, headers=auth)
                self.assertEqual(legacy.status_code, 400)
                modern = self.client.post("/api/v1/inquiries/analyze", json=payload,
                                          headers={**auth, "Idempotency-Key": f"rate-validation-{index}"})
                self.assertEqual(modern.status_code, 422)
        self.assertEqual(self.state(), before)

    def test_invalid_partial_or_stale_choices_never_publish_files_or_quotes(self):
        form = self.upload([[code, "OE-KWQ01"] for code in ("C", "C", "D", "D")])
        adjustments = {key: {"expected_bld_no": "KWQ01", "tax_price": "90"}
                       for key in ("sheet:1:row:3", "sheet:1:row:5")}
        form["inquiry_adjustments"] = json.dumps(adjustments)
        before = self.state()
        a, b = self.write(form, status=409)["price_conflicts"]
        self.write(form, choices={a["key"]: "all"}, status=409)
        self.write(form, choices={a["key"]: "999.99", b["key"]: "all"}, status=409)
        self.write(form, choices={a["key"]: "sheet:1:row:5", b["key"]: "all"}, status=409)
        self.write(form, choices=[a["key"]], status=400)
        adjustments["sheet:1:row:3"]["tax_price"] = "92"
        form["inquiry_adjustments"] = json.dumps(adjustments)
        stale = {a["key"]: "all", b["key"]: "all"}
        new_a, _ = self.write(form, choices=stale, status=409)["price_conflicts"]
        self.assertNotEqual(a["key"], new_a["key"])
        form.pop("inquiry_adjustments")
        self.write(form, choices=stale, status=400)
        self.assertEqual(self.state(), before)

    def test_invalid_second_quote_rolls_back_the_batch_and_removes_attachment(self):
        from app.modules.inquiry import download_web
        from app.modules.quotes.domain import QuoteValidationError

        form = self.upload([["A", "OE-KWQ01"], ["B", "OE-KWQ02"]])
        before = self.state()
        error = QuoteValidationError("quote.product_unknown", "产品已停用")
        with patch.object(download_web, "get_quote_service", return_value=self.quotes), \
                patch.object(self.quotes, "_validate_product", side_effect=[None, error]):
            failure = self.write(form, status=400)
        self.assertIn("产品已停用", failure["error"])
        self.assertEqual(self.state(), before)

    def test_price_changes_during_attachment_generation_abort_the_write(self):
        from app.modules.inquiry import download_web

        form = self.upload([["A", "OE-KWQ01"], ["A", "OE-KWQ01"]])
        form["inquiry_adjustments"] = json.dumps({
            "sheet:1:row:3": {"expected_bld_no": "KWQ01", "tax_price": "95"},
        })
        group, = self.write(form, status=409)["price_conflicts"]
        before = self.state()
        service = download_web.get_inquiry_service()
        analyze = service.analyze_workbook

        def change_catalog_price(*args, **kwargs):
            summary = analyze(*args, **kwargs)
            if kwargs["adjustments"]["sheet:1:row:3"].tax_price == 80:
                summary["rows"][0]["price_cny"] = 81
            return summary

        with patch.object(download_web, "get_inquiry_service", return_value=service), \
                patch.object(service, "analyze_workbook", side_effect=change_catalog_price):
            failure = self.write(form, choices={group["key"]: "sheet:1:row:2"}, status=400)
        self.assertIn("单价已变化", failure["error"])
        self.assertEqual(self.state(), before)
