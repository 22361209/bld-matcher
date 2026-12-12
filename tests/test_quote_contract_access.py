from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from flask import Flask, g

from app.modules.contracts import web as contracts_web
from app.modules.quotes import web as quotes_web
from app.security import can


class QuoteContractAccessTests(unittest.TestCase):
    quote_contract_permissions = {"view_customer_prices", "view_contracts", "generate_contract"}
    draft = {"source_quote_no": "Q001", "quote_id": "1", "language": "zh-CN"}
    submission = {"source_quote_no": "Q001", "source_quote_token": "test-selection"}
    headers = {"Accept": "application/json"}

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.permissions = {"view_customer_prices"}
        app = Flask(__name__, template_folder=Path(__file__).resolve().parents[1] / "templates")
        app.config.update(TESTING=True, SECRET_KEY="test")
        app.jinja_env.globals["can"] = can

        @app.before_request
        def load_user():
            g.user = {"id": 1, "username": "tester", "role": "viewer", "permissions": self.permissions}

        app.register_blueprint(quotes_web.quote_web)
        contracts_web.register(app)
        self.client = app.test_client()
        self.quotes = Mock()
        self.contracts = Mock()
        self.enterContext(patch.object(quotes_web, "OUTPUT_DIR", self.root))
        self.enterContext(patch.object(quotes_web, "get_quote_service", return_value=self.quotes))
        self.enterContext(patch.object(contracts_web, "get_contract_service", return_value=self.contracts))
        self.enterContext(patch.object(contracts_web, "user_output_dir", return_value=self.root))
        self.enterContext(patch.object(contracts_web, "render_template", return_value="contract page"))
        self.contracts.page_context.return_value = {}
        self.contracts.generate.return_value = self.root / "contract.pdf"
        (self.root / "contract.pdf").write_bytes(b"%PDF-test")
        (self.root / "quote.xlsx").write_bytes(b"quote")
        self.quotes.records_by_quote_no.return_value = [
            SimpleNamespace(id=1, bld_no="TEST-001", attachment_path="quote.xlsx", tax_price=20, net_price=None)
        ]
        self.quotes.records_with_drawings.return_value = (self.quotes.records_by_quote_no.return_value, {})
        self.quotes.contract_documents_by_quote_no.return_value = [
            {"id": 31, "contract_no": "XS-031", "language_label": "中文", "currency": "USD"}
        ]

    def test_quote_only_preserves_attachment_without_querying_contracts(self):
        response = self.client.get("/quotes/number/Q001")
        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        self.assertIn("TEST-001", html)
        self.assertIn("quote.xlsx", html)
        self.assertNotIn("已生成销售合同", html)
        self.assertNotIn("XS-031", html)
        self.assertNotIn("/contracts/documents/", html)
        self.quotes.contract_documents_by_quote_no.assert_not_called()

    def test_contract_links_follow_current_permission_after_downgrade(self):
        self.permissions.add("view_contracts")
        url = "/contracts/documents/31/download"
        response = self.client.get("/quotes/number/Q001")
        self.assertEqual(response.status_code, 200)
        self.assertIn("XS-031", response.get_data(as_text=True))
        self.assertIn(url, response.get_data(as_text=True))
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.permissions.remove("view_contracts")
        refreshed = self.client.get("/quotes/number/Q001")
        self.assertEqual(refreshed.status_code, 200)
        self.assertNotIn("XS-031", refreshed.get_data(as_text=True))
        self.quotes.contract_documents_by_quote_no.assert_called_once_with("Q001")
        self.assertEqual(self.client.get(url, headers=self.headers).status_code, 403)
        self.contracts.document_path.assert_not_called()

    def test_quote_conversion_requires_all_three_permissions_and_rechecks_after_draft(self):
        for missing in sorted(self.quote_contract_permissions):
            with self.subTest(missing=missing):
                self.permissions = self.quote_contract_permissions.copy()
                detail = self.client.get("/quotes/number/Q001")
                self.assertIn("data-quote-contract-form", detail.get_data(as_text=True))
                self.assertIn('name="quote_id"', detail.get_data(as_text=True))
                self.assertEqual(self.client.get("/contracts/sales", query_string=self.draft).status_code, 200)
                self.assertEqual(self.contracts.page_context.call_args.kwargs["source_quote_no"], "Q001")
                self.contracts.reset_mock()
                self.permissions.remove(missing)
                detail = self.client.get("/quotes/number/Q001", headers=self.headers)
                self.assertEqual(detail.status_code, 403 if missing == "view_customer_prices" else 200)
                self.assertNotIn("data-quote-contract-form", detail.get_data(as_text=True))
                self.assertNotIn('name="quote_id"', detail.get_data(as_text=True))
                draft = self.client.get("/contracts/sales", query_string=self.draft, headers=self.headers)
                self.assertEqual(draft.status_code, 403)
                response = self.client.post("/sales-contracts/generate", data=self.submission, headers=self.headers)
                self.assertEqual(response.status_code, 403)
                self.contracts.page_context.assert_not_called()
                self.contracts.generate.assert_not_called()

    def test_quote_submission_preserves_source_selection_when_authorized(self):
        self.permissions = self.quote_contract_permissions.copy()
        with self.client.post("/sales-contracts/generate", data=self.submission) as response:
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.data, b"%PDF-test")
        self.contracts.generate.assert_called_once()
        self.assertEqual(dict(self.contracts.generate.call_args.args[1]), self.submission)

    def test_manual_contracts_keep_independent_view_and_generate_permissions(self):
        self.permissions = {"view_contracts"}
        self.assertEqual(self.client.get("/contracts/sales").status_code, 200)
        self.assertEqual(self.client.get("/purchase-contracts").status_code, 200)
        self.assertEqual(self.client.post("/sales-contracts/generate", headers=self.headers).status_code, 403)
        self.contracts.generate.assert_not_called()
        self.permissions = {"generate_contract"}
        for path in ("/sales-contracts/generate", "/purchase-contracts/generate"):
            with self.client.post(path, data={"source_quote_no": ""}) as response:
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.data, b"%PDF-test")
        self.assertEqual([call.args[0] for call in self.contracts.generate.call_args_list], ["sales", "purchase"])
