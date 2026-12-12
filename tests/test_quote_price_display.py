from __future__ import annotations

import json
import re
from html import unescape

from tests.web_app_test_base import WebAppTestBase


class QuotePriceDisplayTests(WebAppTestBase):
    def test_history_list_details_filters_and_contract_agree_without_rounding_saved_value(self):
        from app.modules.quotes.factory import get_quote_service

        self.login()
        service = get_quote_service()
        for field, label in (("tax_price", "含税"), ("net_price", "不含税")):
            with self.subTest(field=field):
                code = f"K-LEGACY-{field}"
                self.register_customer_and_product("Price Test", code)
                query = {"customer_name": "Price Test", "bld_no": code}
                original = service.create({**query, "quote_date": "2026-01-02", field: 20}, actor="tester")
                with self.web.connect(self.web.DB_PATH) as db:
                    db.execute(f"UPDATE quote_records SET {field}=? WHERE id=?", (123.45675, original.id))
                service.update(original.id, {"remark": "包装"}, expected_version=original.version, actor="tester")
                for price in ("123.4568", "123.4567", "0"):
                    service.create({**query, "quote_date": "2026-01-01", field: price}, actor="tester")
                draft = service.sales_contract_draft(original.quote_no, [original.id], "zh-CN")
                self.assertEqual(draft["items"][0]["unit_price"], "123.4568")
                page = self.client.get("/quotes", query_string=query).text
                self.assertIn(f"<strong>{label} CNY 123.4568</strong>", page)
                prices = service.filter_options(query)[field]
                self.assertEqual({row["value"]: row["count"] for row in prices},
                                 {"123.4568": 2, "123.4567": 1, "0.0000": 1})
                fragment = self.client.get("/quotes/fragment", query_string={**query, f"qf_{field}": "123.4568"}).text
                self.assertEqual(fragment.count(f'data-col="{field.replace("_", "-")}">123.4568</td>'), 2)
                self.assertIn(f'data-quote-number="{original.quote_no}"', fragment)
                edits = [json.loads(unescape(raw)) for raw in re.findall(r"data-quote-edit-record='([^']+)'", fragment)]
                self.assertEqual(next(row[field] for row in edits if row["id"] == original.id), 123.45675)
                details = self.client.get(f"/quotes/number/{original.quote_no}").text
                self.assertIn("<td>123.4568</td>", details)
                self.assertNotIn("<td>123.4567</td>", details)
                self.assertEqual(getattr(service.get_record(original.id), field), 123.45675)
