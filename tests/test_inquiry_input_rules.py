from __future__ import annotations

import json
from io import BytesIO
from struct import pack
from unittest.mock import patch
from uuid import uuid4

from openpyxl import Workbook, load_workbook
import xlwt

from tests.test_web_inquiry_headerless import FormFields, exported_rows, source_workbook
from tests.web_app_test_base import WebAppTestBase

JSON = {"Accept": "application/json"}


def numbered_workbook(suffix: str, *, code_format: str = "0000000", history: bool = False) -> bytes:
    rows = [("客户编码", "BLD号" if history else "OE号", "含税单价"), (123, 12345, 8.5)]
    formats = ("000000", code_format, "000000.00")
    output = BytesIO()
    if suffix == ".xlsx":
        book = Workbook()
        for row in rows:
            book.active.append(row)
        for cell, fmt in zip(book.active[2], formats, strict=True):
            cell.number_format = fmt
    else:
        book = xlwt.Workbook()
        sheet = book.add_sheet("询价")
        for r, row in enumerate(rows):
            for c, value in enumerate(row):
                sheet.write(r, c, value, xlwt.easyxf(num_format_str=formats[c] if r else "General"))
    book.save(output)
    return output.getvalue()


class TestInquiryInputRules(WebAppTestBase):
    def setUp(self):
        from app.modules.customers.factory import get_customer_service
        from app.modules.products.factory import get_product_service
        from app.modules.quotes.factory import get_quote_service

        self.login()
        self.products = get_product_service()
        self.quotes = get_quote_service()
        if not get_customer_service().find_by_name("号码核对"):
            get_customer_service().create("号码核对", actor="tester")

    def product(self, bld, oe, price):
        return self.products.save({"bld_no": bld, "oe_no_1": oe, "price_cny": price, "active": "1"}, actor="tester")

    def select(self, content, suffix=".xlsx", columns=("0",), customer_column="", error=None):
        response = self.client.post("/match", data={"inquiry": (BytesIO(content), "source" + suffix)})
        raw = FormFields(response.text).forms["/match/column"]
        selection = {**raw, "match_columns": list(columns), "customer_code_column": customer_column}
        preview = self.client.post("/match/column", data=selection)
        if error:
            self.assertIn(error, preview.text)
            self.assertNotIn("/match/write-quotes", FormFields(preview.text).forms)
            rejected = self.write(selection)
            self.assertEqual(rejected.status_code, 400)
            self.assertIn(error, rejected.json["error"])
            return
        result = FormFields(preview.text).forms["/match/write-quotes"]
        return {**result, "match_columns": list(columns), "customer_code_column": customer_column}

    def write(self, form):
        return self.client.post("/match/write-quotes", data={
            **form, "customer_name": "号码核对", "price_mode": "tax",
        }, headers=JSON)

    def written(self, form):
        response = self.write(form)
        self.assertEqual(response.status_code, 200, response.text)
        receipt = response.json
        records = self.quotes.records_by_quote_no(receipt["quote_no"])
        with self.client.get(receipt["download_url"]) as download:
            return records, download.data

    def api(self, action="analyze", **input_data):
        token = self.create_internal_api_token(scopes=["inquiries:run", "artifacts:read"])
        auth = {"Authorization": "Bearer " + token, "Idempotency-Key": uuid4().hex}
        if action == "export":
            input_data["source_name"] = "test"
        response = self.client.post(
            "/api/v1/inquiries/" + action, headers=auth,
            json={**input_data, "price_mode": "tax", "rows_limit": 30},
        )
        self.assertIn(response.status_code, {200, 201}, response.text)
        payload = response.json["data"]
        data = [(r["original_number"], r["bld_no"], r["export_price"]) for r in payload["rows"]]
        if action == "export":
            with self.client.get(payload["artifact"]["download_url"], headers=auth) as download:
                book = load_workbook(BytesIO(download.data), data_only=True)
                self.assertEqual([row[:3] for row in list(book.active.values)[1:]], data)
                book.close()
        return data

    def test_fixed_width_identifiers_in_preview_export_and_quote_history(self):
        from app.modules.inquiry.excel.preview import preview_inquiry_columns, preview_inquiry_rows

        self.product("K9851LA", "0012345", 80)
        self.product("K9851RA", "12345", 180)

        for suffix in (".xlsx", ".xls"):
            with self.subTest(suffix=suffix):
                path = self.root / ("numbers" + suffix)
                content = numbered_workbook(suffix)
                path.write_bytes(content)
                self.assertEqual(preview_inquiry_columns(path)["rows"][1][:2], ["000123", "0012345"])
                self.assertEqual(preview_inquiry_rows(path, 1, 2, 2)["rows"][0]["cells"][1], "0012345")
                form = self.select(content, suffix, ("1",), "0")
                self.assertEqual(json.loads(form["preview_rows"])["sheet:1:row:2"], ["K9851LA", 80, "000123"])
                (quote,), attachment = self.written(form)
                self.assertEqual((quote.bld_no, quote.customer_product_code, quote.tax_price), ("K9851LA", "000123", 80))
                row = next(iter(exported_rows(attachment, suffix).values()))[1]
                self.assertEqual(tuple(row[3:5]), ("K9851LA", 80))
                self.select(numbered_workbook(suffix, code_format="000-000"), suffix, ("1",), "0", "B2 号码显示格式")

    def test_history_identifiers_preserve_padding_without_formatting_prices(self):
        self.product("0012345", "HISTORY-WIDE", 10)
        self.product("12345", "HISTORY-SHORT", 20)
        self.addCleanup(self.products.delete, self.products.find_by_bld("0012345").id, actor="tester")
        self.addCleanup(self.products.delete, self.products.find_by_bld("12345").id, actor="tester")
        for suffix in (".xlsx", ".xls"):
            with self.subTest(suffix=suffix):
                path = self.root / ("history" + suffix)
                path.write_bytes(numbered_workbook(suffix, history=True))
                entry, = self.quotes.preview_import(path, customer_name="号码核对", currency="CNY")["rows"]
                self.assertEqual((entry["bld_no"], entry["customer_product_code"], entry["tax_price"]),
                                 ("0012345", "000123", 8.5))
                self.assertEqual(entry["status"], "valid")
                path.write_bytes(numbered_workbook(suffix, code_format="000-000", history=True))
                bad, = self.quotes.preview_import(path, customer_name="号码核对", currency="CNY")["rows"]
                self.assertIn("B2 号码显示格式", bad["error"])

    def test_selected_biff_formula_or_error_cannot_vanish_as_blank(self):
        self.product("K8009LA", "OE-9001", 80)
        self.product("K8009RA", "OE-9002", 180)
        header = ("客户编码", "OE号", "原始号")
        blank = xlwt.Formula("C2")
        for row, cell in [(("C1", blank, "OE-9001"), "B2"), ((blank, "OE-9001", "C1"), "A2")]:
            src = source_workbook(".xls", {"询价": [header, row, ("C2", "OE-9002")]})
            self.select(src, ".xls", ("1",), "0", cell + " 公式缺少计算结果")
            error = src.replace(pack("<Q", 0xFFFF000000000003), pack("<Q", 0xFFFF0000002A0002), 1)
            self.select(error, ".xls", ("1",), "0", cell + " 包含 Excel 错误值")
        src = source_workbook(".xls", {"询价": [(blank,)]})
        self.select(src, ".xls", ("0",), "", "A1 公式缺少计算结果")
        src = source_workbook(".xls", {"询价": [header, ("", "OE-9001", blank)]})
        (record,), _ = self.written(self.select(src, ".xls", ("1",), "0"))
        self.assertEqual((record.bld_no, record.customer_product_code), ("K8009LA", ""))

    def test_manual_mapping_does_not_join_two_numbers_or_replace_bld(self):
        self.product("K7731LA", "ABC123", 80)
        self.product("K7731RA", "DEF456", 90)
        self.product("K7731-A-SET", "THIRD", 180)
        for code, target in (("ABC123DEF456", "K7731-A-SET"), ("K7731LA", "K7731RA"), ("K7731ASET", "K7731RA")):
            self.client.post("/manual-map", data={"source_code": code, "bld_no": target}, headers=JSON)
        for row in [("ABC123", "DEF456"), ("ABC123;DEF456",), ("ABC123\nDEF456",), ("K7731LA;DEF456",)]:
            src = source_workbook(".xlsx", {"询价": [("OE号", "品牌号"), row]})
            form = self.select(src, columns=tuple(str(i) for i in range(len(row))))
            self.assertEqual(json.loads(form["preview_rows"])["sheet:1:row:2"][:2], ["K7731LA / K7731RA", None])
            self.assertEqual(self.write(form).status_code, 400)
        self.assertEqual(self.products.catalog().match("K7731LA", "").bld_no, "K7731LA")
        self.assertEqual(self.api(numbers=["K7731LA", "K7731-A-SET"]), [
            ("K7731LA", "K7731LA", 80), ("K7731-A-SET", "K7731-A-SET", 180),
        ])

    def test_suffix_and_bidirectional_character_substitution(self):
        self.product("K9911LA", "ABO12345999", 160)
        self.product("K9911RA", "AB012345A", 80)
        self.product("K9912L", "ABO1257", 90)
        self.product("K9912R", "AB01256", 95)
        self.assertEqual(self.api("export", numbers=["ABO12345A", "AB01257", "ABO1256"]), [
            ("ABO12345A", "K9911RA", 80), ("AB01257", "K9912L", 90), ("ABO1256", "K9912R", 95),
        ])
        src = source_workbook(".xlsx", {"询价": [("OE号",), ("ABO12345A;AB012345A",)]})
        (record,), _ = self.written(self.select(src))
        self.assertEqual((record.bld_no, record.tax_price), ("K9911RA", 80))
        self.product("K9913R", "ZOO56789", 60)
        self.product("K9913L", "ZO056789", 70)
        catalog = self.products.catalog()
        self.assertIsNone(catalog.match("", "ABO1234Z"))
        self.assertIsNone(catalog.match("", "ABO1234Z;UNRELATED"))
        self.assertEqual(catalog.match("", "ABO12345A;AB012345A").bld_no, "K9911RA")
        self.assertEqual(catalog.match("", "ZOO56789").bld_no, "K9913R")
        self.assertEqual(len(catalog.match("", "Z0056789").candidate_rows), 2)
        self.assertEqual(len(catalog.match("", "Z0056789;ZO056789").candidate_rows), 2)

    def test_mixed_text_delimiters_keep_array_item_semantics(self):
        for code, oe, price in (("K12L", "QAB123", 80), ("K12R", "QDE456", 90),
                                ("K13L", "QGH789", 110), ("K13R", "QAB123QDE456", 180)):
            self.product(code, oe, price)
        expected = [("QAB123", "K12L", 80), ("QDE456", "K12R", 90), ("QGH789", "K13L", 110)]
        for action in ["analyze", "export"]:
            self.assertEqual(self.api(action, text="QAB123 QDE456\nQGH789"), expected)
            self.assertEqual(self.api(action, text="QAB123；QDE456 QGH789"), expected)
            self.assertEqual(self.api(action, numbers=["QAB123 QDE456"]), [("QAB123 QDE456", "K13R", 180)])

    def test_legacy_mapping_loses_to_current_or_removed_alias_after_rebuild(self):
        import app.modules.products.factory as factory

        self.product("K1131L", "FIRST-1", 80)
        right = self.product("K1131R", "SECOND-1", 180)
        legacy = self.root / "legacy-map.json"
        legacy.write_text(json.dumps({"XYZ78901": "K1131L", "OLDONLY": "K1131L"}))
        with patch.object(factory, "MANUAL_MAP_PATH", legacy):
            self.assertEqual(self.products.catalog().manual_map["XYZ78901"], "K1131L")
            self.client.post("/manual-map", data={"source_code": "XYZ78901", "bld_no": right.bld_no}, headers=JSON)
            self.assertEqual(self.api(numbers=["XYZ78901"]), [("XYZ78901", right.bld_no, 180)])
            self.assertIn("旧映射 K1131L，当前映射 K1131R", self.client.get("/").text)
            self.products.rename_bld_no(right.bld_no, "K1131RA", actor="tester", backup_path=self.root / "backup.db")
            self.products.invalidate_catalog()
            self.assertEqual(self.products.catalog().manual_map["XYZ78901"], "K1131RA")
            for code in ("OLDONLY", "XYZ78901"):
                self.client.post("/manual-map/delete", data={"source_code": code})
                self.products.invalidate_catalog()
                self.assertNotIn(code, self.products.catalog().manual_map)
            self.assertIn("旧映射 K1131L，当前已停用", self.client.get("/").text)
            self.assertEqual(json.loads(legacy.read_text())["XYZ78901"], "K1131L")

    def test_literal_set_and_ambiguous_pair_with_same_text_stay_distinct(self):
        kit = "K900L / K900R"
        self.product(kit, "K900PAIR", 123)
        self.product("K900L", "K900-LEFT", 60)
        self.product("K900R", "K900-RIGHT", 90)
        for suffix in [".xls", ".xlsx"]:
            src = source_workbook(suffix, {"询价": [("OE号",), ("K900PAIR",), ("K900-LEFT;K900-RIGHT",)]})
            form = self.select(src, suffix)
            preview = json.loads(form["preview_rows"])
            self.assertEqual(preview["sheet:1:row:2"][:2], [kit, 123])
            self.assertEqual(preview["sheet:1:row:3"][:2], [kit, None])
            (quote,), attachment = self.written(form)
            self.assertEqual((quote.bld_no, quote.tax_price), (kit, 123))
            self.assertEqual(exported_rows(attachment, suffix)["询价"][1][2], 123)
        response = self.client.post("/match", data={"quick_oe": kit})
        form = FormFields(response.text).forms["/match/write-quotes"]
        (quote,), _ = self.written(form)
        self.assertEqual((quote.bld_no, quote.tax_price), (kit, 123))
        response = self.client.post("/match", data={"quick_oe": kit + ";K900L"})
        form = FormFields(response.text).forms["/match/write-quotes"]
        records, _ = self.written(form)
        self.assertCountEqual([(r.bld_no, r.tax_price) for r in records], [(kit, 123), ("K900L", 60)])
