from io import BytesIO
import datetime as dt
import hashlib
import json
from unittest.mock import patch

from openpyxl import load_workbook

from tests.test_web_inquiry_headerless import FormFields, source_workbook
from tests.web_app_test_base import WebAppTestBase

JSON = {"Accept": "application/json"}


class TestInquiryConsistency(WebAppTestBase):
    def setUp(self):
        from app.modules.products.factory import get_product_service
        from app.modules.quotes.factory import get_quote_service
        from app.modules.customers.factory import get_customer_service

        self.login()
        self.p = get_product_service()
        self.q = get_quote_service()
        if not get_customer_service().find_by_name("Example"):
            get_customer_service().create("Example", actor="tester")

    def save(self, code, oe, price):
        self.p.save({"bld_no": code, "oe_no_1": oe, "price_cny": price, "active": "1"}, actor="tester")

    def preview(self, code):
        excel = source_workbook(".xlsx", {"询价": [("OE号",), (code,)]})
        page = self.client.post("/match", data={"inquiry": (BytesIO(excel), "request.xlsx")})
        raw = FormFields(page.text).forms["/match/column"]
        result = self.client.post("/match/column", data={**raw, "match_columns": "0"})
        return {**FormFields(result.text).forms["/match/write-quotes"], "customer_name": "Example", "price_mode": "tax"}

    def write(self, form):
        return self.client.post("/match/write-quotes", data=form, headers=JSON)

    def test_switch_and_reprice_after_preview_require_fresh_selection(self):
        self.save("K54500L", "CAB-54500", 80)
        form = self.preview("CAB-54500")
        self.save("K54500L", "CAB-54500", 81)
        self.assertEqual(self.write(form).status_code, 409)
        newer = self.preview("CAB-54500")
        self.save("K54500L", "OTHER-00", 81)
        self.save("K7553R", "CAB-54500", 166)
        self.assertEqual(self.write(newer).status_code, 409)
        self.assertEqual(self.client.post("/match/download", data=newer, headers=JSON).status_code, 409)
        self.assertEqual(self.client.post("/match/drawings/download", data=newer, headers=JSON).status_code, 409)
        fresh = self.preview("CAB-54500")
        self.save("K0007", "unrelated", 33)
        response = self.write(fresh)
        self.assertEqual(response.status_code, 200, response.text)
        row, = self.q.records_by_quote_no(response.json["quote_no"])
        self.assertEqual((row.bld_no, row.tax_price), ("K7553R", 166))

    def test_pasted_rows_use_visible_line_numbers_and_large_forms_reach_preview_validation(self):
        self.save("KPASTE01", "PASTE01", 16)
        result = self.client.post("/match", data={"quick_oe": "KPASTE01\nKPASTE02"})
        form = {**FormFields(result.text).forms["/match/write-quotes"], "customer_name": "Example", "price_mode": "tax"}
        form["preview_rows"] += " " * 520000
        self.save("KPASTE01", "PASTE01", 17)
        response = self.write(form)
        self.assertEqual(response.status_code, 409)
        self.assertIn("粘贴号码第 1 行", response.json["error"])

    def test_multiple_codes_do_not_collapse_into_a_third_product(self):
        self.save("K8053", "", 11)
        self.save("K4040", "5010", 20)
        self.save("K80535010", "", 200)
        match = self.p.catalog().match("", "K8053,5010")
        self.assertCountEqual([row["BLD NO."] for row in match.candidate_rows], ["K8053", "K4040"])

    def test_distinct_oe_candidates_require_a_choice_including_split_queries(self):
        self.save("K6001L", "54500-2D000", 80)
        self.save("K7554R", "54500-2D000", 160)
        for query in ("54500-2D000", "54500-2D000,other"):
            match = self.p.catalog().match("", query)
            self.assertCountEqual([r["BLD NO."] for r in match.candidate_rows], ["K6001L", "K7554R"])
            form = self.preview(query)
            self.assertEqual(self.write(form).status_code, 400)
            form["inquiry_adjustments"] = json.dumps({
                "sheet:1:row:2": {"expected_bld_no": match.bld_no, "target_bld_no": "K7554R", "tax_price": 159},
            })
            response = self.write(form)
            self.assertEqual(response.status_code, 200, response.text)
            row, = self.q.records_by_quote_no(response.json["quote_no"])
            self.assertEqual((row.bld_no, row.tax_price), ("K7554R", 159))

    def test_punctuation_preserved_and_tolerant_collision_is_ambiguous(self):
        self.save("KW-8001", "DBG01", 21)
        self.save("KW8001", "DBG02", 44)
        for code, price in [("KW-8001", 21), ("KW8001", 44)]:
            response = self.write(self.preview(code))
            self.assertEqual(response.status_code, 200, response.text)
            row, = self.q.records_by_quote_no(response.json["quote_no"])
            self.assertEqual((row.bld_no, row.tax_price), (code, price))
        self.assertEqual(len(self.p.catalog().match("", "KW.8001").candidate_rows), 2)

    def test_latest_and_excel_import_validate_like_the_final_write(self):
        self.save("KOLD", "CUSTOM-OLD", 24)
        for bld, price, date in (("KOLD", 80, "2026-10-12"), ("kold", 175, "2026-11-28")):
            self.q.create({"customer_name": "Example" if price == 80 else "example", "bld_no": bld, "tax_price": price, "quote_date": date}, actor="tester")
        token = self.create_internal_api_token(scopes=["quotes:read"])
        reply = self.client.get("/api/v1/quotes/latest", query_string={"customer_name": "Example", "bld_no": "KOLD"},
                                headers={"Authorization": "Bearer " + token})
        self.assertEqual(reply.json["data"]["quote"]["tax_price"], 175)
        src = self.root / "quote.xlsx"
        src.write_bytes(source_workbook(".xlsx", {"历史": [
            ("BLD号", "含税单价", "报价日期"), ("KOLD", 22.75, dt.date(2026, 11, 12)),
            ("KOLD", 23.75, "2026-11-12"), ("KOLD", -15, "2026-11-12"), ("KOLD", 6, "2026-02-31"),
        ]}))
        preview = self.q.preview_import(src, customer_name="Example", currency="CNY")
        self.assertEqual(preview["counts"], {"total": 4, "valid": 2, "invalid": 2})
        self.assertEqual(preview["rows"][0]["quote_date"], "2026-11-12")
        self.assertEqual(self.q.apply_import_payload(self.q.encode_import_rows(preview["rows"]), actor="tester"), (2, 2))

    def test_historical_import_rejects_malformed_grouping_negative_roundoff_and_excel_error_codes(self):
        import xlwt

        self.save("KIMPORT", "CUSTOM-IMPORT", 24)
        book = xlwt.Workbook()
        sheet = book.add_sheet("报价")
        sheet.write(0, 0, "BLD号")
        sheet.write(0, 1, "含税单价")
        for i, price in enumerate(("12,50", "1,2,5", "-0.00001", True, "1,234.56", "#DIV/0!"), 1):
            sheet.write(i, 0, "KIMPORT")
            if price == "#DIV/0!":
                sheet.row(i).set_cell_error(1, price)
            else:
                sheet.write(i, 1, price)
        src = self.root / "prices.xls"
        book.save(str(src))
        preview = self.q.preview_import(src, customer_name="Example", currency="CNY")
        self.assertEqual(preview["counts"], {"total": 6, "valid": 1, "invalid": 5})
        self.assertEqual(preview["rows"][4]["tax_price"], 1234.56)
        self.assertEqual(self.q.apply_import_payload(self.q.encode_import_rows(preview["rows"]), actor="tester"), (1, 5))

    def test_overlapping_api_exports_with_same_name_keep_distinct_bytes(self):
        from app.modules.inquiry.factory import get_inquiry_service

        self.save("KEX1", "OE-EX01", 80)
        self.save("KEX2", "OE-EX02", 160)
        service = get_inquiry_service()
        token = self.create_internal_api_token(scopes=["inquiries:run", "artifacts:read"])
        auth = {"Authorization": "Bearer " + token}

        def export(code):
            result = self.web.app.test_client().post(
                "/api/v1/inquiries/export", json={"numbers": [code], "price_mode": "tax", "source_name": "same"},
                headers={**auth, "Idempotency-Key": "test-export-" + code},
            )
            self.assertEqual(result.status_code, 201, result.text)
            return result.json["data"]

        other = []
        analyze = service.engine.analyze_numbers

        def interleave(*args, **kwargs):
            if not other:
                other.append(None)
                other[0] = export("KEX2")
            return analyze(*args, **kwargs)

        with patch.object(service.engine, "analyze_numbers", side_effect=interleave):
            first = export("KEX1")
        for data in (first, other[0]):
            artifact = data["artifact"]
            with self.client.get(artifact["download_url"], headers=auth) as response:
                self.assertEqual(response.status_code, 200)
                self.assertEqual(hashlib.sha256(response.data).hexdigest(), artifact["sha256"])
                wb = load_workbook(BytesIO(response.data))
                self.assertEqual(wb.active["B2"].value, data["rows"][0]["bld_no"])
                wb.close()
