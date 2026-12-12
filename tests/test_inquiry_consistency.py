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

    def test_single_k_number_resolves_exact_product_and_brand_before_fragments(self):
        self.save("AK9901LA", "ALT-1", 101)
        self.p.save({"bld_no": "K9901LA", "oe_no_2": "Moog: RK623344", "price_cny": 160}, actor="tester")
        token = self.create_internal_api_token(scopes=["inquiries:run", "artifacts:read"])
        auth = {"Authorization": "Bearer " + token}
        for query in ("K9901LA", "K623344"):
            with self.subTest(query=query):
                response = self.client.post(
                    "/api/v1/inquiries/export",
                    json={"numbers": [query], "price_mode": "tax", "rows_limit": 1, "source_name": "exact"},
                    headers={**auth, "Idempotency-Key": "exact-number-" + query},
                )
                self.assertEqual(response.status_code, 201, response.text)
                data = response.json["data"]
                row, = data["rows"]
                self.assertEqual((row["bld_no"], row["export_price"]), ("K9901LA", 160))
                self.assertFalse(data["summary"]["rows_truncated"])
                with self.client.get(data["artifact"]["download_url"], headers=auth) as download:
                    book = load_workbook(BytesIO(download.data), data_only=True)
                    self.assertEqual([r[:3] for r in list(book.active.values)[1:]], [(query, "K9901LA", 160)])
                    book.close()

    def test_quick_search_shows_separate_psa_and_other_brand_cards(self):
        for bld, series, code, price in (("K9962LA", "PEUGEOT", "3521.23", 80), ("K9962RA", "GM", "352123", 170)):
            self.p.save({"bld_no": bld, "series": series, "oe_no_1": code, "price_cny": price}, actor="tester")

        def cards(query):
            response = self.client.get("/inquiry/quick-search", query_string={"quick_oe": query})
            self.assertEqual(response.status_code, 200)
            return [chunk.partition("</article>")[0] for chunk in response.text.split("<article ")[1:]]

        results = cards("352123")
        self.assertEqual(len(results), 2)
        for bld, series, price in (("K9962LA", "PEUGEOT", "80.00"), ("K9962RA", "GM", "170.00")):
            card, = [card for card in results if bld in card]
            self.assertIn(series, card)
            self.assertIn("¥" + price, card)
            self.assertIn('data-match-type="oe"', card)
        psa, = cards("3521.23")
        self.assertIn("K9962LA", psa)
        self.assertNotIn("K9962RA", psa)
        # Reverse the brand order, including catalog sort order, for the other PSA prefix.
        for bld, series, code, price in (("K9963LA", "GM", "352045", 160), ("K9963RA", "CITROEN", "3520.45", 75)):
            self.p.save({"bld_no": bld, "series": series, "oe_no_1": code, "price_cny": price}, actor="tester")
        results = cards("352045")
        self.assertEqual(len(results), 2)
        for bld, code, price in (("K9963LA", "352045", "160.00"), ("K9963RA", "3520.45", "75.00")):
            card, = [card for card in results if bld in card]
            self.assertIn(f"<b>{code}</b>", card)
            self.assertIn("¥" + price, card)
        psa, = cards("3520.45")
        self.assertIn("K9963RA", psa)
        self.assertNotIn("K9963LA", psa)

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

    def test_history_import_requires_saved_formula_results_in_mapped_columns(self):
        from tests.test_inquiry_quote_prices import cached_formulas

        self.save("KLEGACY", "OLD-1", 105)
        self.save("KEMPTYDATE", "OLD-2", 105)
        self.q.create({"customer_name": "Example", "bld_no": "KLEGACY", "tax_price": 105,
                       "quote_date": "2026-07-29"}, actor="tester")
        src = self.root / "formula-history.xlsx"
        original = source_workbook(".xlsx", {"历史": [
            ("BLD号", "报价日期", "客户编码", "含税单价", "不含税单价", "无关列"),
            ("KLEGACY", "=DATE(2021,1,1)", '=CONCATENATE("ABC","-001")', 55, "=D2/1.1"),
            ("KLEGACY", '=TEXT(B2,"yyyy-mm-dd")', "=C2", 44, "=D3/1.1"),
            ("KLEGACY", "2022-01-01", "=1/0", 60),
            ("KEMPTYDATE", None, "ACTUAL", 45, None, "=1/2"),
            ("=A2", None, None, "=D2"),
        ]})
        src.write_bytes(cached_formulas(BytesIO(original), {
            "B3": ("str", "2021-01-01"), "C3": ("str", "ABC-001"), "E3": ("n", "40"), "C4": ("e", "#DIV/0!"),
        }).getvalue())
        preview = self.q.preview_import(src, customer_name="Example", currency="CNY")
        self.assertEqual(preview["counts"], {"total": 5, "valid": 2, "invalid": 3})
        bad, good, error, blank, only_formulas = preview["rows"]
        for coordinate in ("B2", "C2", "E2"):
            self.assertIn(coordinate, bad["error"])
        self.assertIn("C4", error["error"])
        self.assertIn("A6", only_formulas["error"])
        self.assertEqual((good["quote_date"], good["customer_product_code"], good["net_price"]),
                         ("2021-01-01", "ABC-001", 40))
        self.assertEqual(blank["quote_date"], dt.date.today().isoformat())
        self.assertEqual(self.q.apply_import_payload(self.q.encode_import_rows(preview["rows"]), actor="tester"), (2, 3))
        self.assertEqual(self.q.latest(customer_name="Example", bld_no="KLEGACY").tax_price, 105)

    def test_xls_history_distinguishes_empty_formula_results_from_blank_cells(self):
        from struct import pack

        import xlwt

        self.save("KBIFF", "BIFF-1", 105)
        self.save("KBIFFBLANK", "BIFF-2", 105)
        self.q.create({"customer_name": "Example", "bld_no": "KBIFF", "tax_price": 105,
                       "quote_date": "2026-07-29"}, actor="tester")
        book = xlwt.Workbook()
        sheet = book.add_sheet("历史")
        for r, row in enumerate((
            ("BLD号", "报价日期", "客户编码", "含税单价", "不含税单价", "无关列"),
            ("KBIFF", "2020-01-01", "OK", xlwt.Formula("22+22")),
            ("KBIFF", xlwt.Formula("DATE(2020,1,1)"), xlwt.Formula('CONCATENATE("ABC","-001")'),
             55, xlwt.Formula("D3/1.1")),
            ("KBIFFBLANK", None, "", 46, None, xlwt.Formula("1+1")),
            (xlwt.Formula("A3"),),
        )):
            for c, value in enumerate(row):
                sheet.write(r, c, value)
        source = BytesIO()
        book.save(source)
        # xlwt writes the BIFF empty-result marker. Give the first formula a numeric cache.
        path = self.root / "formula-history.xls"
        path.write_bytes(source.getvalue().replace(pack("<Q", 0xFFFF000000000003), pack("<d", 44), 1))
        preview = self.q.preview_import(path, customer_name="Example", currency="CNY")
        self.assertEqual(preview["counts"], {"total": 4, "valid": 2, "invalid": 2})
        cached, bad, blank, only_formula = preview["rows"]
        self.assertEqual(cached["tax_price"], 44)
        for cell in ("B3", "C3", "E3"):
            self.assertIn(cell, bad["error"])
        self.assertIn("A5", only_formula["error"])
        self.assertEqual(blank["quote_date"], dt.date.today().isoformat())
        self.assertEqual(self.q.apply_import_payload(self.q.encode_import_rows(preview["rows"]), actor="tester"), (2, 2))
        self.assertEqual(self.q.latest(customer_name="Example", bld_no="KBIFF").tax_price, 105)

    def test_quote_replay_requires_the_same_if_match(self):
        self.save("KETAG", "", 10)
        quote = self.q.create({"customer_name": "Example", "bld_no": "KETAG", "tax_price": 10}, actor="tester")
        token = self.create_internal_api_token(scopes=["quotes:write"])

        def update(key, version, price):
            return self.client.patch(f"/api/v1/quotes/{quote.id}", json={"tax_price": price}, headers={
                "Authorization": "Bearer " + token, "Idempotency-Key": key, "If-Match": f'"{version}"',
            })

        self.assertEqual(update("first-price", 1, 25).headers["ETag"], '"2"')
        self.assertEqual(update("second-price", 2, 31).headers["ETag"], '"3"')
        replay = update("first-price", 1, 25)
        self.assertEqual(replay.headers["Idempotency-Replayed"], "true")
        self.assertEqual(replay.headers["ETag"], '"2"')
        conflict = update("first-price", 3, 25)
        self.assertEqual(conflict.status_code, 409)
        self.assertEqual(conflict.json["error"]["code"], "idempotency.conflict")
        self.assertNotIn("Idempotency-Replayed", conflict.headers)
        self.assertEqual(update("first-price", 1, 27).status_code, 409)
        # Simulate a key saved before If-Match was part of the request hash.
        body = self.web.app.json.dumps({"tax_price": 25}).encode()
        digest = hashlib.sha256(b"PATCH\0" + f"/api/v1/quotes/{quote.id}?".encode() + b"\0" + body).hexdigest()
        with self.web.connect(self.web.DB_PATH) as conn:
            conn.execute("UPDATE api_idempotency_keys SET request_hash=? WHERE idempotency_key='first-price'", (digest,))
        self.assertEqual(update("first-price", 1, 25).headers.get("Idempotency-Replayed"), "true")
        self.assertEqual(update("first-price", 3, 25).status_code, 409)
        self.assertEqual(update("first-price", 1, 27).status_code, 409)
        with self.web.connect(self.web.DB_PATH) as conn:
            conn.execute("UPDATE api_idempotency_keys SET response_headers='{}' WHERE idempotency_key='first-price'")
        self.assertEqual(update("first-price", 1, 25).status_code, 409)
        current = self.q.latest(customer_name="Example", bld_no="KETAG")
        self.assertEqual((current.tax_price, current.version), (31, 3))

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
