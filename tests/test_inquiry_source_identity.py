from __future__ import annotations

from datetime import datetime
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

from tests.test_web_inquiry_headerless import FormFields, exported_rows, source_workbook
from tests.web_app_test_base import WebAppTestBase


FIRST = ("客户甲", "K54500L", 79.20)
SECOND = ("客户乙", "K54501L", 39.60)
JSON = {"Accept": "application/json"}


class FixedSecond(datetime):
    @classmethod
    def now(cls, tz=None):
        return cls(2026, 12, 12, 10, 11, 12, tzinfo=tz)


class TestInquirySourceIdentity(WebAppTestBase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        from app.modules.customers.factory import get_customer_service
        from app.modules.products.factory import get_product_service
        from app.modules.quotes.factory import get_quote_service

        cls.quotes = get_quote_service()
        for customer, code, price in (FIRST, SECOND):
            get_customer_service().create(customer, actor="tester")
            get_product_service().save({
                "bld_no": code, "oe_no_1": "OE-" + code, "price_cny": str(price), "active": "1",
            }, actor="tester")

    def setUp(self):
        self.login()
        self.enterContext(patch("app.helpers.datetime", FixedSecond))

    def preview(self, case, *, pasted):
        customer, code, price = case
        if pasted:
            result = self.client.post("/match", data={"quick_oe": f"OE-{code}\n{code}"})
            filename = "粘贴号码询价.xlsx"
        else:
            filename = f"{customer}.xlsx"
            content = source_workbook(".xlsx", {"询价": [("OE号",), ("OE-" + code,)]})
            page = self.client.post("/match", data={"inquiry": (BytesIO(content), filename)})
            self.assertEqual(page.status_code, 200)
            fields = FormFields(page.get_data(as_text=True)).forms["/match/column"]
            result = self.client.post("/match/column", data={**fields, "match_columns": "0"})
        self.assertEqual(result.status_code, 200)
        html = result.get_data(as_text=True)
        self.assertIn(f'data-default-bld="{code}"', html)
        self.assertIn(f'data-default-price="{price}"', html)
        form = FormFields(html).forms["/match/write-quotes"]
        self.assertEqual(form["original_filename"], filename)
        return {**form, "price_mode": "tax", "customer_name": customer}

    def assert_workbook(self, data, case, *, pasted):
        _, code, price = case
        rows, = exported_rows(data, ".xlsx").values()
        expected = [("OE-" + code, code, price)]
        if pasted:
            expected.append((code, code, price))
        self.assertEqual([tuple(row[:3]) for row in rows[1:]], expected)

    def test_same_second_previews_keep_separate_downloads_quotes_and_attachments(self):
        for pasted in (False, True):
            with self.subTest(pasted=pasted):
                forms = {case: self.preview(case, pasted=pasted) for case in (FIRST, SECOND)}
                self.assertNotEqual(forms[FIRST]["upload_path"], forms[SECOND]["upload_path"])
                links = {}
                for case in (FIRST, SECOND):
                    response = self.client.post("/match/download", data=forms[case], headers=JSON)
                    self.assertEqual(response.status_code, 200)
                    links[case] = response.get_json()["download_url"]
                self.assertNotEqual(links[FIRST], links[SECOND])
                for case in (SECOND, FIRST):
                    with self.client.get(links[case]) as download:
                        self.assertEqual(download.status_code, 200)
                        self.assert_workbook(download.get_data(), case, pasted=pasted)
                    response = self.client.post("/match/write-quotes", data=forms[case], headers=JSON)
                    self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
                    receipt = response.get_json()
                    self.assertEqual((receipt["written"], receipt["skipped"]), (1, 0))
                    quote, = self.quotes.records_by_quote_no(receipt["quote_no"])
                    self.assertEqual((quote.customer_name, quote.bld_no, quote.tax_price), case)
                    self.assertEqual(quote.source_text, forms[case]["original_filename"])
                    with self.client.get(receipt["download_url"]) as attachment:
                        self.assertEqual(attachment.status_code, 200)
                        self.assert_workbook(attachment.get_data(), case, pasted=pasted)

    def test_same_display_name_cannot_change_an_open_download(self):
        # Exceed the first buffered chunk so the second export runs while the
        # client is still reading the first workbook.
        def large_preview(code):
            reply = self.client.post("/match", data={"quick_oe": "\n".join([code] * 350)})
            self.assertEqual(reply.status_code, 200)
            return FormFields(reply.get_data(as_text=True)).forms["/match/download"]

        first = large_preview(FIRST[1])
        second = large_preview(SECOND[1])
        self.assertEqual(first["output_name"], second["output_name"])
        with self.client.post("/match/download", data=first, buffered=False) as earlier:
            self.assertGreater(earlier.content_length, 8192)
            with self.client.post("/match/download", data=second, buffered=False) as later:
                for download, (_, code, price) in ((later, SECOND), (earlier, FIRST)):
                    rows, = exported_rows(download.get_data(), ".xlsx").values()
                    self.assertEqual([tuple(row[:3]) for row in rows[1:]], [(code, code, price)] * 350)

    def test_replaced_preview_source_stops_before_quote_or_download(self):
        for pasted in (False, True):
            with self.subTest(pasted=pasted):
                first = self.preview(FIRST, pasted=pasted)
                second = self.preview(SECOND, pasted=pasted)
                # These are disposable WebAppTestBase files. Simulate replacement after preview.
                source = Path(first["upload_path"])
                self.assertTrue(source.resolve().is_relative_to((self.root / "uploads").resolve()))
                source.write_bytes(Path(second["upload_path"]).read_bytes())
                count = self.quotes.stats().total
                outputs = set((self.root / "outputs").rglob("*"))
                for action in ("/match/download", "/match/write-quotes"):
                    reply = self.client.post(action, data=first, headers=JSON)
                    self.assertEqual(reply.status_code, 400)
                    self.assertIn("重新上传", reply.get_json()["error"])
                self.assertEqual(self.quotes.stats().total, count)
                self.assertEqual(set((self.root / "outputs").rglob("*")), outputs)
