from io import BytesIO
import json

from tests.test_web_inquiry_headerless import FormFields, exported_rows, source_workbook
from tests.web_app_test_base import WebAppTestBase


class TestWebInquirySameOE(WebAppTestBase):
    def test_copy_same_oe_requires_selection_and_exports_either_product(self):
        self.register_customer_and_product("同 OE 验收客户", "KOTHERQA")
        self.login()
        oe = "OE-105550"
        product = {"series": "TEST", "item": "Control arm with ball joint", "oe_no_1": oe,
                   "models": "Example vehicle", "price_cny": "83", "product_status": "1个球头", "active": "1"}
        self.assertEqual(self.client.post("/products/save", data={**product, "bld_no": "K105550LA"}).status_code, 302)
        with self.web.connect(self.web.DB_PATH) as conn:
            row_id = conn.execute("SELECT id FROM products WHERE bld_no='K105550LA'").fetchone()["id"]
        data = source_workbook(".xlsx", {"询价": [("OE NO.",), (oe,)]})

        def upload():
            html = self.client.post("/match", data={"inquiry": (BytesIO(data), "same-oe.xlsx")}).get_data(as_text=True)
            form = FormFields(html).forms["/match/column"]
            return {**form, "match_columns": ["0"]}

        def query(form):
            reply = self.client.post("/match/column", data=form)
            self.assertEqual(reply.status_code, 200, reply.get_json(silent=True))
            return reply.get_data(as_text=True)

        first = query(upload())
        self.assertIn('data-default-bld="K105550LA"', first)
        self.assertNotIn("K205550L", first)
        rerun = FormFields(first).forms["/match/column"]
        self.assertEqual(self.client.post("/products/save", data={
            **product, "bld_no": "K205550L", "item": "Control arm without ball joint", "price_cny": "59.5",
            "product_status": "2个衬套", "copy_source_product_id": str(row_id),
            "copy_source_revision": self.edit_revision(f"/products/{row_id}/edit"),
        }).status_code, 302)

        for result in (query(rerun), query(upload())):
            self.assertIn('data-default-bld="K105550LA / K205550L"', result)
            self.assertIn('data-inquiry-conflict-select', result)
            self.assertIn('value="K205550L"', result)
            form = FormFields(result).forms["/match/download"]
            for code, price in (("K105550LA", 83), ("K205550L", 59.5)):
                selected = {
                    **form, "preview_rows": json.dumps({"sheet:1:row:2": [code, price, ""]}),
                    "price_mode": "tax", "include_price": "1", "include_product_status": "1",
                    "inquiry_adjustments": json.dumps({"sheet:1:row:2": {
                        "expected_bld_no": "K105550LA / K205550L", "target_bld_no": code,
                    }}),
                }
                reply = self.client.post("/match/download", headers={"Accept": "application/json"}, data=selected)
                self.assertEqual(reply.status_code, 200, reply.get_json(silent=True))
                output = self.client.get(reply.get_json()["download_url"], buffered=True)
                self.assertEqual(output.status_code, 200)
                lines = list(exported_rows(output.data, ".xlsx").values())[0]
                output.close()
                self.assertIn(code, lines[1])
                self.assertIn(price, lines[1])
        for code, price in (("K105550LA", 83), ("K205550L", 59.5)):
            reply = self.client.post("/match/write-quotes", headers={"Accept": "application/json"}, data={
                **form, "customer_name": "同 OE 验收客户", "price_mode": "tax",
                "preview_rows": json.dumps({"sheet:1:row:2": [code, price, ""]}),
                "inquiry_adjustments": json.dumps({"sheet:1:row:2": {
                    "expected_bld_no": "K105550LA / K205550L", "target_bld_no": code,
                }}),
            })
            self.assertEqual(reply.status_code, 200, reply.get_json())
            self.assertEqual(reply.get_json()["written"], 1)
        with self.web.connect(self.web.DB_PATH) as conn:
            self.assertEqual([tuple(row) for row in conn.execute(
                "SELECT bld_no, tax_price FROM quote_records ORDER BY bld_no"
            )], [("K105550LA", 83), ("K205550L", 59.5)])


    def test_dotted_number_added_to_catalog_matches_on_requery_and_reupload(self):
        self.login()
        self.register_customer_and_product("点号验收客户", "KQA-REF-CLIENT")
        from app.modules.products.factory import get_product_service

        service = get_product_service()
        bld = "K-QA-352123"
        service.save({"bld_no": bld, "series": "GM", "item": "QA", "oe_no_1": "ORIGINAL-339",
                      "price_cny": "59.50", "active": "1"}, actor="qa")
        code = "3521.23"
        book = source_workbook(".xlsx", {"询价": [("OE NO.",), (code,)]})

        def upload():
            response = self.client.post("/match", data={"inquiry": (BytesIO(book), "dotted.xlsx")})
            return {**FormFields(response.text).forms["/match/column"], "match_columns": ["0"]}

        initial = upload()
        first = self.client.post("/match/column", data=initial)
        self.assertIn(f'data-map-oe-code="{code}"', first.text)
        options = self.client.get("/products/lookup", query_string={
            "q": bld, "active_only": "1", "add_code": "1",
        }).json
        added = self.client.post("/products/catalog-code", headers={"Accept": "application/json"}, data={
            "bld_no": bld, "source_code": code, "code_kind": "brand_code", "product_revision": options[0]["revision"],
        })
        self.assertTrue(added.json["appended"])
        for fields in (initial, upload()):
            result = self.client.post("/match/column", data=fields)
            self.assertIn(f'data-default-bld="{bld}"', result.text)
            self.assertNotIn(f'data-map-oe-code="{code}"', result.text)
        quick = self.client.get("/inquiry/quick-search", query_string={"quick_oe": code})
        self.assertIn(bld, quick.text)
        self.assertIn('data-match-type="brand"', quick.text)
        form = FormFields(result.text).forms["/match/download"]
        reply = self.client.post("/match/download", headers={"Accept": "application/json"},
                                 data={**form, "price_mode": "tax", "include_price": "1"})
        self.assertEqual(reply.status_code, 200, reply.get_json(silent=True))
        with self.client.get(reply.json["download_url"]) as output:
            lines = list(exported_rows(output.data, ".xlsx").values())[0]
            self.assertIn(bld, lines[1])
            self.assertIn(59.5, lines[1])

        # Do not reclassify the numeric spelling as only one brand, nor hide
        # another product that explicitly stores the identical dotted number.
        service.save({"bld_no": "K-QA-PSA", "series": "PEUGEOT", "oe_no_1": code,
                      "price_cny": "77", "active": "1"}, actor="qa")
        service.save({"bld_no": "K-QA-UNDOTTED", "series": "GM", "oe_no_1": "352123",
                      "price_cny": "83", "active": "1"}, actor="qa")
        for query, expected, missing in (
            (code, ("K-QA-352123", "K-QA-PSA"), ("K-QA-UNDOTTED",)),
            ("352123", ("K-QA-352123", "K-QA-PSA", "K-QA-UNDOTTED"), ()),
        ):
            with self.subTest(query=query):
                found = service.catalog().match("", query)
                self.assertEqual({row["BLD NO."] for row in found.candidate_rows}, set(expected))
                cards = self.client.get("/inquiry/quick-search", query_string={"quick_oe": query}).text
                for candidate in expected:
                    self.assertIn(candidate, cards)
                for candidate in missing:
                    self.assertNotIn(candidate, cards)

    def test_multiple_oe_candidates_include_both_products_from_the_shared_number(self):
        self.register_customer_and_product("候选核对客户", "K-QA-CANDIDATE-123")
        self.login()
        matched = (("K21000LA", "XREF-21000", 83), ("K21000LB", "XREF-21000", 59.50),
                   ("K22000L", "XREF-22000", 77))
        for code, number, price in matched:
            self.assertEqual(self.client.post("/products/save", data={
                "bld_no": code, "oe_no_1": number, "series": "TEST", "item": "Control Arm",
                "active": "1", "price_cny": str(price),
            }).status_code, 302)
        all_blds = "K21000LA / K21000LB / K22000L"
        for rows, columns, default in (
            ([("OE NO.",), ("XREF-21000 / XREF-22000",)], ["0"], all_blds),
            ([("OE NO.", "品牌号"), ("XREF-21000", "XREF-22000")], ["0", "1"], all_blds),
            ([("OE NO.",), ("XREF-21O00",)], ["0"], "K21000LA / K21000LB"),
            ([("OE NO.",), ("XREF-21O00 / XREF-22000",)], ["0"], all_blds),
            ([("OE NO.", "品牌号"), ("XREF-21O00", "XREF-22000")], ["0", "1"], all_blds),
        ):
            book = source_workbook(".xlsx", {"询价": rows})
            uploaded = self.client.post("/match", data={"inquiry": (BytesIO(book), "multi-oe.xlsx")})
            initial = FormFields(uploaded.text).forms["/match/column"]
            page = self.client.post("/match/column", data={**initial, "match_columns": columns})
            self.assertIn(f'data-default-bld="{default}"', page.text)
            self.assertIn("data-inquiry-conflict-select", page.text)
            form = FormFields(page.text).forms["/match/download"]
            data = {
                **form, "match_columns": columns, "price_mode": "tax", "include_price": "1",
                "preview_rows": json.dumps({"sheet:1:row:2": ["K21000LB", 59.5, ""]}),
                "inquiry_adjustments": json.dumps({"sheet:1:row:2": {
                    "expected_bld_no": default, "target_bld_no": "K21000LB",
                }}),
            }
            reply = self.client.post("/match/download", headers={"Accept": "application/json"}, data=data)
            self.assertEqual(reply.status_code, 200, reply.get_json(silent=True))
            with self.client.get(reply.json["download_url"]) as output:
                lines = list(exported_rows(output.data, ".xlsx").values())[0]
                self.assertIn("K21000LB", lines[1])
                self.assertIn(59.5, lines[1])
            written = self.client.post("/match/write-quotes", headers={"Accept": "application/json"},
                                       data={**data, "customer_name": "候选核对客户"})
            self.assertEqual(written.status_code, 200, written.get_json(silent=True))
            self.assertEqual(written.json["written"], 1)
            with self.web.connect(self.web.DB_PATH) as conn:
                quote = conn.execute("SELECT bld_no, tax_price FROM quote_records ORDER BY id DESC LIMIT 1").fetchone()
                self.assertEqual(tuple(quote), ("K21000LB", 59.5))
