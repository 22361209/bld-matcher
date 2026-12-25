from __future__ import annotations

from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

from app.modules.costing.price_trial import compare_prices
from app.modules.costing.transfer_service import CostingTransferService
from tests.web_app_test_base import WebAppTestBase


TRIAL = "/costs/price-trial"
HEADERS = {"Accept": "application/json"}


class PriceTrialMathTests(TestCase):
    def test_two_formulas_and_exact_rounding(self):
        basis = {"code": "A", "net_cost": "58", "scrap_credit": "2"}
        self.assertEqual(compare_prices(basis), {
            "code": "A", "subtotal": "60", "scrap_credit": "2", "before": "79.75", "after": "80.5",
        })
        # The rounded 18-place decimal would put the result above a cent boundary.
        exact = compare_prices({"code": "A", "net_cost": "0.007272727272727273",
                                "net_cost_fraction": "2/275", "scrap_credit": "0"})
        self.assertEqual((exact["before"], exact["after"]), ("0.01", "0.01"))
        self.assertIsNone(compare_prices({"code": "A", "net_cost": "-1", "scrap_credit": "2"})["after"])

    def test_unknown_cost_unknown_credit_and_explicit_zero_are_distinct(self):
        self.assertIsNone(compare_prices({"code": "A", "net_cost": None, "scrap_credit": None})["before"])
        result = compare_prices({"code": "A", "net_cost": "50", "scrap_credit": None})
        self.assertEqual((result["scrap_credit"], result["before"], result["after"]), (None, "68.75", "68.75"))
        zero = compare_prices({"code": "A", "net_cost": None, "scrap_credit": "0",
                               "_amounts": [{"line_total": "0"}, {"line_total": None}]})
        self.assertEqual((zero["subtotal"], zero["scrap_credit"], zero["before"]), ("0", "0", "0"))


class PriceTrialWebTests(WebAppTestBase):
    def setUp(self):
        self.login()
        self.service = self.web.app.extensions["costing_service"]

    def make_sheet(self, code, amount="60"):
        return self.service.create({"code": code, "scrap_credit_override": "2",
                                    "suggested_tax_price_override": "99",
                                    "items": [{"name": "焊接件", "category": "焊接组件", "amount": amount}]}, actor="007")

    def viewer(self, full: bool):
        from app.modules.admin.factory import get_admin_service

        with self.client.session_transaction() as state:
            admin_id = state["user_id"]
        name = "trial-viewer-" + uuid4().hex[:8]
        get_admin_service().save_user(
            {"username": name, "display_name": name, "password": "viewer-password",
             "role": "viewer", "active": "1",
             "permission_overrides": {"view_costs": "allow", "view_cost_list_full": "allow" if full else "deny",
                                      "view_cost_details": "allow" if full else "deny"}},
            actor="007", actor_user_id=admin_id,
        )
        client = self.web.app.test_client()
        self.assertEqual(client.post("/login", data={"username": name, "password": "viewer-password"}).status_code, 302)
        return client

    def test_fuzzy_search_candidates_can_be_selected_without_filtering_full_trial(self):
        page = self.client.get("/costs").get_data(as_text=True)
        self.assertIn('aria-controls="cost-price-trial-matches"', page)
        self.assertIn('class="combobox-dropdown" role="listbox"', page)
        self.assertNotIn("data-price-trial-show", page)
        left = self.make_sheet("XTRIAL-137-L", "60")
        right = self.make_sheet("XTRIAL-137-R", "70")
        candidates = self.client.get("/costs/plans/models", query_string={"q": "trial-137"}, headers=HEADERS)
        self.assertEqual(candidates.status_code, 200)
        hits = candidates.json["models"]
        self.assertEqual([item["code"] for item in hits], [left["code"], right["code"]])
        self.assertEqual([item["id"] for item in hits], [left["id"], right["id"]])
        chosen = self.client.get(TRIAL, query_string={"record_id": hits[1]["id"]}, headers=HEADERS)
        self.assertEqual(chosen.status_code, 200)
        self.assertEqual(chosen.json["rows"], [{
            "code": right["code"], "subtotal": "70", "scrap_credit": "2", "before": "93.5", "after": "94.25",
        }])
        again = self.client.get(TRIAL, headers=HEADERS)
        self.assertGreaterEqual(again.json["total"], 2)
        last = self.client.get(TRIAL, query_string={"page": again.json["pages"]}, headers=HEADERS)
        self.assertIn(right["code"], [row["code"] for row in last.json["rows"]])

    def test_single_and_preference_never_change_saved_money_history_or_export(self):
        record = self.make_sheet("QA-SALE-ONE")
        saved = self.service.get(record["id"])
        self.assertIn("data-cost-price-trial-open", self.client.get("/costs?q=unmatched").get_data(as_text=True))
        sheet = self.client.get(f"/costs/{record['id']}").get_data(as_text=True)
        self.assertIn(f'data-record-id="{record["id"]}"', sheet)
        self.assertNotIn("data-cost-price-trial-open", self.client.get("/costs/new").get_data(as_text=True))
        history = self.service.revisions(record["id"])
        exporter = CostingTransferService(self.service.db_path)
        snapshot = exporter.export_snapshot()
        own = self.viewer(True)
        single = own.get(TRIAL, query_string={"record_id": record["id"]}, headers=HEADERS)
        self.assertEqual(single.headers["Cache-Control"], "private, no-store")
        self.assertEqual(single.json, {"ok": True, "default_formula": "before", "rows": [
            {"code": "QA-SALE-ONE", "subtotal": "60", "scrap_credit": "2",
             "before": "79.75", "after": "80.5"}], "page": 1, "pages": 1, "total": 1})
        self.assertEqual(self.client.get(TRIAL, query_string={"record_id": "missing"}, headers=HEADERS).status_code, 404)
        self.assertEqual(own.post(TRIAL + "/default", json={"formula": "after"}, headers=HEADERS).status_code, 200)
        self.assertEqual(own.get(TRIAL, headers=HEADERS).json["default_formula"], "after")
        other = self.viewer(True)
        self.assertEqual(other.get(TRIAL, headers=HEADERS).json["default_formula"], "before")
        self.assertEqual(other.post(TRIAL + "/default", json={"formula": "invalid"}, headers=HEADERS).status_code, 422)
        self.assertEqual(other.post(TRIAL + "/default", json={"formula": "before", "user_id": 1},
                                    headers=HEADERS).status_code, 422)
        self.assertEqual(self.service.get(record["id"]), saved)
        self.assertEqual(saved["suggested_tax_price"], "99")
        self.assertEqual(self.service.revisions(record["id"]), history)
        self.assertEqual(exporter.export_snapshot(), snapshot)

    def test_batch_pages_all_models_without_using_page_filters_or_repricing(self):
        initial = self.client.get(TRIAL, headers=HEADERS).json["total"]
        for index in range(51):
            self.make_sheet(f"QA-SALE-{index:02}")
        with patch("app.modules.costing.service.evaluate", side_effect=AssertionError("trial must not recalculate")):
            first = self.client.get(TRIAL, query_string={"q": "NO-MATCH"}, headers=HEADERS)
            self.assertEqual((first.json["total"], first.json["pages"], len(first.json["rows"])), (initial + 51, 2, 50))
            last = self.client.get(TRIAL, query_string={"page": "999"}, headers=HEADERS)
            self.assertEqual((last.json["page"], last.json["rows"][0]["code"]), (2, "QA-SALE-50"))
        self.assertEqual(self.client.get(TRIAL, query_string={"page": "invalid"}, headers=HEADERS).status_code, 422)

    def test_both_access_permissions_and_csrf_required(self):
        viewer = self.viewer(False)
        anonymous = self.web.app.test_client()
        self.assertNotIn("data-cost-price-trial-open", viewer.get("/costs").get_data(as_text=True))
        self.assertEqual(viewer.get("/costs/plans/models?q=trial", headers=HEADERS).status_code, 403)
        for client, status in [(viewer, 403), (anonymous, 401)]:
            self.assertEqual(client.get(TRIAL, headers=HEADERS).status_code, status)
            self.assertEqual(client.post(TRIAL + "/default", json={"formula": "after"}, headers=HEADERS).status_code, status)
        with self.client.session_transaction() as state:
            state["_csrf_token"] = "isolated-test-token"
        with patch.dict(self.web.app.config, {"TESTING": False}):
            self.assertEqual(self.client.post(TRIAL + "/default", json={"formula": "after"}, headers=HEADERS).status_code, 400)
            allowed = self.client.post(TRIAL + "/default", json={"formula": "after"},
                                       headers={**HEADERS, "X-CSRF-Token": "isolated-test-token"})
            self.assertEqual(allowed.status_code, 200)
