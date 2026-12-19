from __future__ import annotations

import json
from io import BytesIO
from struct import pack
from uuid import uuid4

from openpyxl import Workbook, load_workbook
import xlrd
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


def yellow_result_rows(content, suffix):
    """Inspect the generated BLD cells, not any formatting in the source columns."""
    yellow = {}
    if suffix == ".xls":
        with xlrd.open_workbook(file_contents=content, formatting_info=True) as book:
            for sheet in book.sheets():
                yellow[sheet.name] = set()
                col = next((i for row in range(sheet.nrows) for i, value in enumerate(sheet.row_values(row))
                            if value == "BLD NO."), None)
                if col is None:
                    continue
                for row in range(sheet.nrows):
                    fill = book.xf_list[sheet.cell_xf_index(row, col)].background
                    if fill.fill_pattern == 1 and book.colour_map[fill.pattern_colour_index] == (255, 255, 0):
                        yellow[sheet.name].add(row + 1)
    else:
        with BytesIO(content) as stream:
            book = load_workbook(stream, data_only=True)
            try:
                for sheet in book.worksheets:
                    col = next((cell.column for row in sheet for cell in row if cell.value == "BLD NO."), None)
                    yellow[sheet.title] = {
                        cell.row for (row, column), cell in sheet._cells.items()
                        if column == col and cell.fill.patternType == "solid" and cell.fill.fgColor.rgb == "FFFFFF00"
                    }
            finally:
                book.close()
    return yellow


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

    def selected_target(self, bld):
        options = self.client.get("/products/lookup", query_string={"q": bld, "add_code": "1", "active_only": "1"}).json
        record = next(row for row in options if row["bld_no"] == bld)
        return {"bld_no": bld, "product_revision": record["revision"]}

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

    def test_xls_skips_empty_text_and_unavailable_formulas_per_cell(self):
        self.product("K8009LA", "OE-9001", 80)
        self.product("K8009RA", "9002", 180)
        book = xlwt.Workbook()
        sheet = book.add_sheet("询价")
        sheet.row(0).set_cell_error(1, 42)
        sheet.write(1, 1, "OE号")
        sheet.write(2, 1, xlwt.Formula("9000+2"))
        sheet.row(3).set_cell_text(1, "")  # LABELSST empty text, not a BLANK record.
        sheet.write(4, 1, xlwt.Formula("D5"))
        sheet.row(5).set_cell_error(0, 42)
        sheet.row(5).set_cell_error(1, 42)
        sheet.write(5, 2, "OE-9001")
        sheet.row(5).set_cell_error(3, 42)
        output = BytesIO()
        book.save(output)
        src = output.getvalue().replace(pack("<Q", 0xFFFF000000000003), pack("<d", 9002), 1)
        form = self.select(src, ".xls", ("1", "2"), "0")
        self.assertEqual(json.loads(form["preview_rows"]), {
            "sheet:1:row:3": ["K8009RA", 180, ""], "sheet:1:row:6": ["K8009LA", 80, ""],
        })
        page = self.client.post("/match/column", data=form).text
        self.assertIn("共 2 行，命中 2 行", page)
        self.assertNotIn("data-input-supplement", page)
        self.assertNotIn('data-source-key="sheet:1:row:4"', page)
        records, attachment = self.written(form)
        self.assertCountEqual([(r.bld_no, r.customer_product_code) for r in records], [("K8009LA", ""), ("K8009RA", "")])
        rows = exported_rows(attachment, ".xls")["询价"]
        self.assertEqual([row[4] for row in rows[2:]], ["K8009RA", "", "", "K8009LA"])
        self.assertEqual(yellow_result_rows(attachment, ".xls"), {"询价": {5, 6}})

    def test_catalog_codes_do_not_join_two_numbers_or_replace_bld(self):
        self.product("K7731LA", "ABC123", 80)
        self.product("K7731RA", "DEF456", 90)
        self.product("K7731-A-SET", "THIRD", 180)
        for code, target in (("ABC123DEF456", "K7731-A-SET"), ("K7731LA", "K7731RA"), ("K7731ASET", "K7731RA")):
            self.client.post("/products/catalog-code", data={"source_code": code, "code_kind": "oe", **self.selected_target(target)}, headers=JSON)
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

    def test_legacy_mapping_does_not_override_catalog_or_supply_missing_codes(self):
        self.product("K1131L", "FIRST-1", 80)
        right = self.product("K1131R", "XYZ78901", 180)
        with self.web.connect(self.web.DB_PATH) as connection:
            connection.executemany(
                """INSERT INTO aliases(source_code,bld_no,active,created_at,updated_at)
                   VALUES (?, 'K1131L', 1, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)""",
                [("XYZ78901",), ("OLDONLY",)],
            )
        self.assertEqual(self.api(numbers=["XYZ78901", "OLDONLY"]),
                         [("XYZ78901", right.bld_no, 180), ("OLDONLY", "", None)])
        self.assertNotIn("旧映射", self.client.get("/", query_string={"quick_oe": "XYZ78901"}).text)
        for route in ("/manual-map", "/manual-map/delete"):
            self.assertEqual(self.client.post(route).status_code, 404)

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

    def test_xlsx_skips_errors_but_keeps_literal_text_and_other_match_columns(self):
        self.product("K7041R", "REF", 38)
        header = ("客户编码", "OE号", "说明")
        book = Workbook()
        book.active.append(header)
        book.active.append(["#N/A", "#REF!", "#REF!"])
        for cell in ("A2", "B2"):
            book.active[cell].data_type = "s"
        book.active.append(["C1", "#REF!", "=D3"])
        book.active.append(["#N/A", "#REF!", "REF"])
        buf = BytesIO()
        book.save(buf)
        form = self.select(buf.getvalue(), ".xlsx", ("1", "2"), "0")
        self.assertEqual(json.loads(form["preview_rows"]), {
            "sheet:1:row:2": ["K7041R", 38, "#N/A"], "sheet:1:row:4": ["K7041R", 38, ""],
        })
        records, attachment = self.written(form)
        self.assertEqual(len(records), 2)
        self.assertEqual(yellow_result_rows(attachment, ".xlsx"), {"Sheet": {2, 3, 4}})

    def test_headerless_formula_only_sheet_exports_yellow_without_quote(self):
        for suffix in (".xls", ".xlsx"):
            with self.subTest(suffix=suffix):
                formula = xlwt.Formula("B1") if suffix == ".xls" else "=B1"
                content = source_workbook(suffix, {"询价": [(formula,)]})
                upload = self.client.post("/match", data={"inquiry": (BytesIO(content), "empty" + suffix)})
                self.assertIn('data-column-label="A"', upload.text)
                data = FormFields(upload.text).forms["/match/column"]
                page = self.client.post("/match/column", data=data).text
                self.assertNotIn("data-input-supplement", page)
                self.assertIn("共 0 行，命中 0 行，未找到 0 行", page)
                form = FormFields(page).forms["/match/download"]
                link = self.client.post("/match/download", data=form, headers=JSON)
                self.assertEqual(link.status_code, 200, link.text)
                with self.client.get(link.json["download_url"]) as download:
                    self.assertEqual(download.status_code, 200)
                    self.assertEqual(yellow_result_rows(download.data, suffix), {"询价": {2}})
                    self.assertFalse(exported_rows(download.data, suffix)["询价"][1][1])

    def test_only_unavailable_business_inputs_mark_download_and_quote(self):
        from tests.test_inquiry_quote_prices import cached_formulas

        self.product("K8820LA", "KNOWN-X8820", 83)
        for suffix in (".xls", ".xlsx"):
            with self.subTest(suffix=suffix):
                def formula(cell):
                    return xlwt.Formula(cell) if suffix == ".xls" else f"={cell}"
                source = source_workbook(suffix, {
                    "Alpha": [
                        ("客户编码", "OE号", "参考号", "备注"),
                        ("A2", "KNOWN-X8820", formula("D2"), None),
                        ("A3", None, formula("D3") if suffix == ".xlsx" else "", None),
                        ("A4", "KNOWN-X8820", None, formula("E4")),
                        ("A5", None, formula("D5"), None),
                    ],
                    "Beta": [
                        ("客户编码", "OE号", "参考号", "备注"),
                        ("B2", "KNOWN-X8820", "", None),
                        ("B3", "KNOWN-X8820", None, None),
                    ],
                })
                if suffix == ".xlsx":
                    source = cached_formulas(BytesIO(source), {"C3": ("str", "")}).getvalue()
                form = self.select(source, suffix, ("1", "2"), "0")
                self.assertEqual(set(json.loads(form["preview_rows"])), {
                    "sheet:1:row:2", "sheet:1:row:4", "sheet:2:row:2", "sheet:2:row:3",
                })
                link = self.client.post("/match/download", data=form, headers=JSON)
                self.assertEqual(link.status_code, 200, link.text)
                with self.client.get(link.json["download_url"]) as download:
                    self.assertEqual(download.status_code, 200)
                    self.assertEqual(yellow_result_rows(download.data, suffix), {"Alpha": {2, 5}, "Beta": set()})
                records, attachment = self.written(form)
                self.assertCountEqual([r.customer_product_code for r in records], ["A2", "A4", "B2", "B3"])
                self.assertEqual(yellow_result_rows(attachment, suffix), {"Alpha": {2, 5}, "Beta": set()})
                rows = exported_rows(attachment, suffix)["Alpha"]
                self.assertEqual(tuple(rows[1][4:6]), ("K8820LA", 83))
                self.assertFalse(rows[4][4])
                self.assertEqual(self.root.joinpath(form["upload_path"]).read_bytes(), source)

    def test_automatic_file_match_keeps_name_only_unmatched_rows(self):
        self.product("K8821L", "KNOWN-X8821", 83)
        token = self.create_internal_api_token(scopes=["inquiries:run", "artifacts:read"])
        for suffix in (".xls", ".xlsx"):
            with self.subTest(suffix=suffix):
                path = self.root / "uploads" / ("automatic" + suffix)
                path.parent.mkdir(exist_ok=True, parents=True)
                path.write_bytes(source_workbook(suffix, {"询价": [
                    ("产品名称", "OE号"),
                    ("目录中不存在的品名", None),
                    ("已有号码", "KNOWN-X8821"),
                ]}))
                response = self.client.post("/api/internal/inquiry/file",
                    headers={"Authorization": f"Bearer {token}"},
                    json={"file_path": str(path), "price_mode": "tax", "export": False})
                self.assertEqual(response.status_code, 200, response.text)
                result = response.json
                summary = result["summary"]
                self.assertEqual((summary["total_rows"], summary["matched_count"], summary["unmatched_count"]), (2, 1, 1))
                self.assertEqual([row["bld_no"] for row in result["rows"]], ["", "K8821L"])

    def test_legacy_api_requires_explicit_duplicate_columns(self):
        self.product("K7042R", "ABC7042", 80)
        self.product("K7042L", "DEF7042", 180)
        token = self.create_internal_api_token(scopes=["inquiries:run"])
        for suffix in (".xls", ".xlsx"):
            path = self.root / "uploads" / ("multiple" + suffix)
            path.parent.mkdir(exist_ok=True, parents=True)
            path.write_bytes(source_workbook(suffix, {
                "询价": [("OE号", "OE NO."), ("ABC7042", "DEF7042"), ("ABC7042", "")],
            }))
            for col, prices in [(None, None), ("A", [80, 80]), ("B", [180])]:
                response = self.client.post("/api/internal/inquiry/file", headers={"Authorization": f"Bearer {token}"},
                    json={"file_path": str(path), "match_column": col, "price_mode": "tax", "export": False})
                if prices is None:
                    self.assertEqual(response.status_code, 400)
                    self.assertIn("A、B", response.json["error"])
                else:
                    self.assertEqual(response.status_code, 200, response.text)
                    self.assertEqual([r["export_price"] for r in response.json["rows"]], prices)

    def test_short_oe_number_survives_both_api_paths_and_repeated_header(self):
        self.product("K7043R", "OE12", 180)
        self.product("K7043L", "ABC7043", 80)
        numbers = ["ABC7043", "OE12", "OE-12"]
        for action in ("analyze", "export"):
            self.assertEqual(self.api(action, numbers=numbers),
                             [("ABC7043", "K7043L", 80), ("OE12", "K7043R", 180), ("OE-12", "K7043R", 180)])
        for suffix in (".xls", ".xlsx"):
            data = source_workbook(suffix, {"询价": [("OE号",), ("OE12",), ("OE号",), ("OE-12",)]})
            form = self.select(data, suffix)
            self.assertEqual(json.loads(form["preview_rows"]), {
                "sheet:1:row:2": ["K7043R", 180, ""], "sheet:1:row:4": ["K7043R", 180, ""],
            })

    def test_variants_are_selectable_and_written_in_both_formats(self):
        self.product("K7044LA", "SHARED7044", 80)
        self.product("K7044LB", "SHARED7044", 180)
        for suffix in (".xls", ".xlsx"):
            data = source_workbook(suffix, {"询价": [("OE号",), ("SHARED7044",)]})
            form = self.select(data, suffix)
            page = self.client.post("/match/column", data=form)
            self.assertIn("data-inquiry-conflict-select", page.text)
            form["inquiry_adjustments"] = json.dumps({
                "sheet:1:row:2": {"expected_bld_no": "K7044LA / K7044LB", "target_bld_no": "K7044LB"},
            })
            form["preview_rows"] = json.dumps({"sheet:1:row:2": ["K7044LB", 180, ""]})
            (quote,), content = self.written(form)
            self.assertEqual((quote.bld_no, quote.tax_price), ("K7044LB", 180))
            self.assertEqual(tuple(exported_rows(content, suffix)["询价"][1][1:3]), ("K7044LB", 180))

    def test_inactive_catalog_code_does_not_select_similar_active_bld(self):
        old = self.product("K8801-A", "OLDOE8801", 80)
        self.product("K8801A", "OTHER8801", 180)
        saved = self.client.post("/products/catalog-code", headers=JSON,
                                 data={"source_code": "XYZ555777", "code_kind": "oe", **self.selected_target("K8801-A")})
        self.assertTrue(saved.json["ok"])
        self.products.deactivate(old.id, actor="tester")
        for query in ("K8801-A", "XYZ555777"):
            self.assertEqual(self.api(numbers=[query]), [(query, "", None)])
        self.assertIn("请核对", self.client.get("/", query_string={"quick_oe": "K8801-A"}).text)
        self.assertEqual(self.api(numbers=["K8801A"]), [("K8801A", "K8801A", 180)])
        for suffix in (".xls", ".xlsx"):
            content = source_workbook(suffix, {"询价": [("OE号",), ("K8801-A",), ("XYZ555777",), ("K8801A",)]})
            (quote,), data = self.written(self.select(content, suffix))
            self.assertEqual((quote.bld_no, quote.tax_price), ("K8801A", 180))
            for i, row in enumerate(exported_rows(data, suffix)["询价"][1:3]):
                self.assertFalse(row[1])
                self.assertIsNone(row[2] or None)
                if i == 0:
                    self.assertIn("请核对", row[-1])
        self.products.save({"id": old.id, "bld_no": old.bld_no, "active": "1", "oe_no_1": "OLDOE8801\nXYZ555777", "price_cny": 80}, actor="tester")
        self.assertEqual(self.api(numbers=["XYZ555777"]), [("XYZ555777", "K8801-A", 80)])

    def test_old_revision_cannot_append_to_reused_bld(self):
        self.product("K6611L", "ORIGINAL1", 81)
        target = self.selected_target("K6611L")
        self.products.rename_bld_no("K6611L", "K6612L", actor="tester", backup_path=self.root / "alias-backup.db")
        self.product("K6611L", "NEW1", 181)
        for fields in (target, {"bld_no": "K6611L"}):
            reply = self.client.post("/products/catalog-code", data={"source_code": "ABC123456", "code_kind": "oe", **fields}, headers=JSON)
            self.assertEqual(reply.status_code, 409)
        self.assertEqual(self.products.find_by_bld("K6612L").oe_no_1, "ORIGINAL1")
        self.assertEqual(self.products.find_by_bld("K6611L").oe_no_1, "NEW1")
        self.assertIsNone(self.products.catalog().match("", "ABC123456"))

    def test_retired_codes_never_join_separate_cells_or_split_a_retired_kit(self):
        from app.matcher import ProductCatalog
        from app.modules.inquiry.domain import pasted_inquiry_codes

        catalog = ProductCatalog([
            {"BLD NO.": "K8801A", "OE NO.1": "ABC123"},
            {"BLD NO.": "K8802A", "OE NO.1": "DEF456"},
        ], inactive_blds={"k8801a", "ABC123DEF456", "ABC123 / DEF456"})
        self.assertIsNone(catalog.match("", "ORIGINAL"))
        self.assertIsNone(catalog.match("", "ABC123 / DEF456"))
        self.assertEqual(pasted_inquiry_codes("ABC123 / DEF456", catalog), ["ABC123 / DEF456"])
        self.assertEqual(len(catalog.match("", "ABC123\nDEF456").candidate_rows), 2)
