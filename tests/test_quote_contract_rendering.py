import json
from unittest.mock import patch

from tests.test_web_inquiry_headerless import FormFields
from tests.web_app_test_base import WebAppTestBase


class TestQuoteContractRendering(WebAppTestBase):
    def setUp(self):
        from app.modules.products.factory import get_product_service
        from app.modules.quotes.factory import get_quote_service

        self.login()
        self.register_customer_and_product("制单客户", "K7743L")
        get_product_service().save({"bld_no": "K7743L", "oe_no_1": "ABC123\nDEF456", "active": "1"}, actor="tester")
        self.quotes = get_quote_service()

    def draft(self, remark):
        quote = self.quotes.create({"bld_no": "K7743L", "customer_name": "制单客户", "tax_price": 80, "remark": remark},
                                   actor="tester")
        page = self.client.get("/contracts/sales", query_string={
            "source_quote_no": quote.quote_no, "quote_id": quote.id, "language": "zh-CN",
        })
        self.assertEqual(page.status_code, 200)
        form = FormFields(page.text).forms["/sales-contracts/generate"]
        form["quantity[]"] = "100"
        form["delivery_date[]"] = "按月供货"
        return quote, form

    def test_multiline_number_display_keeps_original_in_signed_snapshot(self):
        quote, form = self.draft("短备注")
        self.assertEqual(form["oe_no[]"], "ABC123 / DEF456")
        with self.client.post("/sales-contracts/generate", data=form) as response:
            self.assertEqual(response.mimetype, "application/pdf")
        with self.web.connect(self.web.DB_PATH) as conn:
            snapshot, = conn.execute("SELECT source_snapshot_json FROM contract_documents WHERE source_quote_no=?",
                                     (quote.quote_no,)).fetchone()
        self.assertEqual(json.loads(snapshot)["rows"][0]["oe_no"], "ABC123\nDEF456")

    def test_long_multiline_quote_notes_move_intact_to_a_numbered_paragraph(self):
        from app.modules.contracts import sales_pdf

        for remark in ("密封要求" * 125, ("包装说明\n" * 180) + "最终要求"):
            _, form = self.draft(remark)
            with patch.object(sales_pdf, "_p", wraps=sales_pdf._p) as paragraph:
                with self.client.post("/sales-contracts/generate", data=form) as response:
                    self.assertEqual(response.mimetype, "application/pdf")
                    self.assertTrue(response.data.startswith(b"%PDF-"))
                text = [str(call.args[0]) for call in paragraph.call_args_list]
                self.assertIn("第 1 行备注：" + remark, text)
                self.assertIn("见附注", text)

    def test_sales_failure_can_be_shown_without_reloading_the_form(self):
        _, form = self.draft("备注")
        form["quantity[]"] = ""
        reply = self.client.post("/sales-contracts/generate", data=form, headers={"Accept": "application/json"})
        self.assertEqual(reply.status_code, 400)
        self.assertIn("数量", reply.json["error"])
