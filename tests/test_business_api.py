"""End-to-end business contracts, isolated from both deployments."""

import base64
import io
import json
from contextlib import redirect_stdout
from datetime import datetime, timedelta
from unittest.mock import patch
from uuid import uuid4

from openpyxl import Workbook

from tests.web_app_test_base import WebAppTestBase


class BusinessApiTests(WebAppTestBase):
    def setUp(self):
        from app.platform.api_principal import ALL_API_SCOPES

        self.client = self.web.app.test_client()
        self.token = self.create_internal_api_token(scopes=ALL_API_SCOPES)

    def request(self, path, data=None, *, status=200, key=None, token=None):
        response = self.client.open(
            "/api/v1/" + path,
            method="GET" if data is None else "POST",
            json=data,
            headers={"Authorization": "Bearer " + (token or self.token), "Idempotency-Key": key or uuid4().hex},
        )
        self.assertEqual(response.status_code, status, (path, response.get_json()))
        if status == 200:
            from app.platform.openapi import _OPERATIONS

            with self.web.app.test_request_context("/api/v1/" + path, method=response.request.method):
                from flask import request

                rule = request.url_rule
                schema_path = rule.rule
                for name, converter in rule._converters.items():
                    tag = "int" if converter.__class__.__name__ == "IntegerConverter" else "string"
                    schema_path = schema_path.replace(f"<{tag}:{name}>", "{" + name + "}")
                operation = _OPERATIONS[schema_path, request.method.lower()]
                operation.response_model.model_validate(response.get_json())
        return response.get_json().get("data")

    def test_runtime_v1_permissions_match_published_contract(self):
        import re

        from app.platform.api_principal import ALL_API_SCOPES

        paths = self.request_document()
        used = set()
        seen = set()
        for rule in self.web.app.url_map.iter_rules():
            if not rule.rule.startswith("/api/v1"):
                continue
            view = self.web.app.view_functions[rule.endpoint]
            path = re.sub(r"<(?:\w+:)?(\w+)>", r"{\1}", rule.rule)
            for method in rule.methods - {"HEAD", "OPTIONS"}:
                operation = paths[path][method.lower()]
                self.assertEqual(set(operation["x-required-scopes"]), view.__api_scopes__, path)
                used.update(view.__api_scopes__)
                seen.add((path, method.lower()))
                if method != "GET":
                    self.assertTrue(view.__idempotency_required__)
                    self.assertIn("requestBody", operation)
        self.assertEqual(used, ALL_API_SCOPES)
        self.assertEqual(seen, {(path, method) for path in paths for method in paths[path]})

    def request_document(self):
        response = self.client.get("/api/v1/openapi.json", headers={"Authorization": "Bearer " + self.token})
        self.assertEqual(response.status_code, 200)
        return response.get_json()["paths"]

    def test_new_scopes_require_explicit_authorization(self):
        from app.platform.api_principal import LEGACY_COMPATIBILITY_SCOPES

        old = self.create_internal_api_token(scopes=LEGACY_COMPATIBILITY_SCOPES)
        for path in (
            "costs",
            "costs/parts",
            "costs/suppliers",
            "tube-costs",
            "product-options",
            "products/1/packaging",
        ):
            self.request(path, token=old, status=403)
        self.request("contracts/generate", {}, token=old, status=403)
        read = self.create_internal_api_token(scopes=["costs:read"])
        self.request("costs", token=read)
        self.request("costs", {}, token=read, status=403)
        self.request("costs/suppliers", token=read, status=403)
        self.request("costs", {"actor": "admin"}, status=422)

    def test_packaging_codes_and_options(self):
        self.register_customer_and_product("测试厂", "B079")
        product = self.request("products/search?bld=B079")["products"][0]
        self.assertNotIn("carton_quantity", product)
        path = f"products/{product['id']}/packaging"
        data = dict(revision=self.request(path)["revision"], fields={"carton_quantity": "8"})
        saved = self.request(path, data, key="packaging-079")
        self.assertEqual(saved["fields"]["carton_quantity"], "8")
        self.assertEqual(saved, self.request(path, data, key="packaging-079"))
        self.request(path, data, status=409)
        self.request(path, dict(data, fields={"price_cny": "7"}), status=422)
        code = self.request(f"products/{product['id']}/codes")
        change = dict(bld_no="B079", revision=code["revision"], kind="oe", code="NEW079")
        self.assertTrue(self.request("products/codes", change)["appended"])
        self.request("products/codes", change, status=409)
        self.assertEqual(self.request(path)["fields"]["carton_quantity"], "8")
        snapshot = self.request("product-options")
        rows = [
            {k: row[k] for k in ("id", "active", "en", "zh")}
            for row in snapshot["rows"]
            if row["kind"] == "item" and not row["merged_into"]
        ]
        rows.append(dict(id=None, en="New Arm 079", zh="新控制臂", active=True))
        batch = dict(kind="item", revision=snapshot["revision"], rows=rows)
        self.assertIn("新控制臂", [r["zh"] for r in self.request("product-options", batch)["rows"]])
        self.request("product-options", batch, status=409)

    def test_costs_and_refresh(self):
        data = dict(code="API079", kind="ball", items=[dict(category="球头组件", name="球销", amount="10")])
        self.request("costs/preview", data)
        self.assertEqual(self.request("costs?q=API079")["total"], 0)
        sheet = self.request("costs", data, key="cost-079")
        self.assertEqual(sheet["source"], "api")
        self.assertEqual(self.request("costs", data, key="cost-079"), sheet)
        path = "costs/" + sheet["id"]
        self.assertEqual(self.request(path)["version"], 1)
        change = dict(data, version=1, items=[dict(data["items"][0], id=sheet["items"][0]["id"], amount="12")])
        self.request("costs/preview", dict(change, id=sheet["id"]))
        self.request("costs/preview", dict(data, items=[{"weight_source": {"kind": "stamping"}}]), status=422)
        self.request("costs/preview", dict(data, items=[{"weight_choice": "invalid"}]), status=422)
        self.request("costs/weights?q=TEST079")
        self.assertEqual(self.request(path, change)["version"], 2)
        self.request(path, change, status=409)
        args = dict(scope="sheet", id=sheet["id"], version=2)
        plan = self.request("costs/refresh/preview", args)
        self.request("costs/refresh/confirm", dict(args, token="stale"), status=409)
        self.request("costs/refresh/confirm", dict(args, token=plan["token"]))
        self.assertTrue(self.request("costs/categories")["categories"])

    def test_parts_and_supplier_privacy(self):
        path = "costs/suppliers"
        data = dict(name="零件测试厂", phone="123456789")
        saved = self.request(path, data)["saved"]
        self.request(path, dict(data, id=saved["id"], version=2), status=409)
        read = self.create_internal_api_token(scopes=["parts:read"])
        self.request(path, token=read, status=403)
        choices = self.request("costs/parts/supplier-choices", token=read)
        self.assertNotIn("phone", choices["records"][0])
        part = dict(code="PART079", name="螺栓", price=dict(supplier_id=saved["id"], unit_price="0.125"))
        record = self.request("costs/parts", part)["saved"]
        self.assertEqual(self.request(f"costs/parts/{record['id']}")["unit_price"], "0.1250")
        self.assertEqual(self.request("costs/parts?q=PART079")["total"], 1)
        self.request("costs/parts/categories", {"name": "单独分类079"})

    def test_tubes(self):
        from app.modules.tubes.factory import get_tube_service

        identifier = get_tube_service().save(
            dict(code="T079", tube_type="普通管", spec_text="18×2×50", weight_kg=".2", weight_mode="manual"),
            actor="fixture",
        )
        path = f"tube-costs/{identifier}"
        change = dict(revision=self.request(path)["revision"], material_attribute="外购", purchase_price="2.5")
        self.assertEqual(self.request(path, change)["unit_price"], "2.5")
        self.request(path, change, status=409)
        self.assertEqual(self.request("tube-costs?q=T079")["total"], 1)

        second = dict(
            revision=self.request(path)["revision"], material_attribute="委外加工", raw_price="4", processing_fee=".3"
        )
        self.request(path, second)
        plan = dict(q="T079", raw_price="6.5")
        digest = self.request("tube-costs/preview", plan)["digest"]
        self.request("tube-costs/confirm", dict(plan, digest="expired"), status=409)
        self.assertEqual(self.request("tube-costs/confirm", dict(plan, digest=digest))["updated"], 1)

    def test_material_price_confirmation(self):
        self.request("costs/references?q=ANY")
        path = "costs/material-prices"
        change = dict(grade="SPHC", price="4.56")
        plan = self.request(path + "/preview", change)
        self.request(path + "/confirm", dict(change, digest="stale"), status=409)
        self.request(path + "/confirm", dict(change, digest=plan["digest"]))
        self.assertEqual(self.request(path)["rates"]["SPHC"], "4.56")

    def test_contract_ownership_replay_and_failure_compensation(self):
        from app.config import OUTPUT_DIR

        for kind, party in (("purchase", "supplier_name"), ("sales", "customer_name")):
            payload = {
                "kind": kind,
                party: "测试工厂",
                "contract_no": "C079-" + kind,
                "items": [dict(product_code="X079", quantity="2", unit_price="12.345")],
            }
            path = "contracts/generate"
            with patch("app.platform.idempotency._complete", side_effect=RuntimeError("failure")):
                self.request(path, payload, status=500)
            self.assertFalse(list(OUTPUT_DIR.rglob(f"C079-{kind}*.pdf")))
            artifact = self.request(path, payload, key="contract-" + kind)["artifact"]
            self.assertEqual(artifact, self.request(path, payload, key="contract-" + kind)["artifact"])
            for token, status in [
                (self.token, 200),
                (self.create_internal_api_token(scopes=["artifacts:read"]), 404),
            ]:
                response = self.client.get(artifact["download_url"], headers={"Authorization": "Bearer " + token})
                self.assertEqual(response.status_code, status)
                if status == 200:
                    self.assertTrue(response.data.startswith(b"%PDF"))
                response.close()
            self.request(path, dict(payload, source_quote_no="FORGED"), status=422)
            from app.platform.runtime_factory import get_runtime_retention_service

            original, = OUTPUT_DIR.rglob(f"C079-{kind}*.pdf")
            plan = get_runtime_retention_service().build_plan(now=datetime.now() + timedelta(hours=25))
            self.assertIn(artifact["id"], plan.artifact_ids)
            self.assertNotIn(original.resolve(), plan.files["outputs"])

    def test_full_cli_export_with_authenticated_download(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from tools import openclaw_inquiry_api as cli

        self.register_customer_and_product("客户端测试", "CLI079")

        def transport(req, timeout):
            response = self.client.open(
                req.selector, method=req.get_method(), data=req.data, headers=dict(req.header_items())
            )
            self.assertLess(response.status_code, 300, response.get_json())
            stream = io.BytesIO(response.data)
            response.close()
            return stream

        with (
            TemporaryDirectory() as root,
            patch.object(cli, "read_api_key", return_value=self.token),
            patch.object(cli.urllib.request, "build_opener") as opener,
            redirect_stdout(io.StringIO()) as output,
        ):
            opener.return_value.open.side_effect = transport
            args = [
                "export-text",
                "--number",
                "CLI079",
                "--source-name",
                "demo",
                "--idempotency-key",
                "client-export",
                "--download-dir",
                root,
            ]
            self.assertEqual(cli.main(args), 0)
            result = json.loads(output.getvalue())
            filename = Path(result["local_file"])
            self.assertTrue(filename.read_bytes().startswith(b"PK"))
            self.assertEqual(result["idempotency_key"], "client-export")
            self.assertEqual(cli.main(args), 1)
            self.assertEqual(len(list(Path(root).iterdir())), 1)

    @staticmethod
    def workbook_payload():
        workbook = Workbook()
        workbook.active.append(["编号", "数量"])
        workbook.active.append(["W079", 2])
        stream = io.BytesIO()
        workbook.save(stream)
        return dict(
            filename="input.xlsx",
            match_column="A",
            export=True,
            content_base64=base64.b64encode(stream.getvalue()).decode(),
        )

    def test_workbook(self):
        self.register_customer_and_product("测试厂", "W079")
        data = self.workbook_payload()
        result = self.request("inquiries/workbook", data)
        self.assertEqual(result["summary"]["matched_count"], 1)
        self.assertTrue(result["artifact"]["download_url"].startswith("/api/v1/artifacts/"))
        self.assertNotIn("output_path", result)
        self.request("inquiries/workbook", dict(data, filename="../test.xlsx"), status=422)

    def test_export_rollback_and_immediate_retry(self):
        from app.config import OUTPUT_DIR

        self.register_customer_and_product("重试厂", "RETRY079")
        for path, data, success in (
            ("inquiries/workbook", self.workbook_payload(), 200),
            ("inquiries/export", {"numbers": ["RETRY079"]}, 201),
        ):
            for failure in ("artifacts.SQLiteArtifactStore.register", "idempotency._complete"):
                with self.subTest(path=path, failure=failure):
                    key = uuid4().hex
                    data["source_name"] = key
                    with patch("app.platform." + failure, side_effect=RuntimeError("failure")):
                        self.request(path, data, status=500, key=key)
                    self.assertFalse(list(OUTPUT_DIR.rglob(f"*{key}*.xlsx")))
                    with self.web.connect(self.web.DB_PATH) as conn:
                        for table, column in (("audit_logs", "target_key"), ("api_artifacts", "filename"),
                                              ("api_idempotency_keys", "idempotency_key")):
                            self.assertIsNone(conn.execute(
                                f"SELECT 1 FROM {table} WHERE {column} LIKE ?", (f"%{key}%",),
                            ).fetchone())
                    result = self.request(path, data, status=success, key=key)
                    self.assertEqual(result, self.request(path, data, status=success, key=key))
                    output, = OUTPUT_DIR.rglob(f"*{key}*.xlsx")
                    self.assertEqual(output.name, result["artifact"]["filename"])

    def test_slow_export_cannot_complete_or_release_a_newer_claim(self):
        from app.config import OUTPUT_DIR
        from app.modules.inquiry.factory import get_inquiry_service
        from app.platform.idempotency import _claim

        self.register_customer_and_product("慢请求厂", "SLOW079")
        key = uuid4().hex
        engine = get_inquiry_service().engine
        analyze = engine.analyze_workbook
        replacement = []

        def expire_and_reclaim(*args, **kwargs):
            with self.web.connect(self.web.DB_PATH) as conn:
                conn.execute("PRAGMA busy_timeout = 50")
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute("SELECT * FROM api_idempotency_keys WHERE idempotency_key=?", (key,)).fetchone()
                conn.execute("UPDATE api_idempotency_keys SET expires_at='' WHERE id=?", (row["id"],))
                conn.commit()
                claim = _claim(conn, principal_id=row["principal_id"], method=row["method"],
                               endpoint=row["endpoint"], key=key, request_hash=row["request_hash"])
                replacement.append(claim.row_id)
            return analyze(*args, **kwargs)

        with patch.object(engine, "analyze_workbook", side_effect=expire_and_reclaim):
            self.request("inquiries/workbook", dict(self.workbook_payload(), source_name=key), status=500, key=key)
        self.assertFalse(list(OUTPUT_DIR.rglob(f"*{key}*.xlsx")))
        with self.web.connect(self.web.DB_PATH) as conn:
            pending = conn.execute("SELECT id FROM api_idempotency_keys WHERE idempotency_key=? AND state='pending'",
                                   (key,)).fetchone()
            self.assertEqual([pending["id"]], replacement)

    def test_workbook_commit_acknowledgement_lost(self):
        from app.platform.idempotency import _complete

        def lose_ack(*args, **kwargs):
            _complete(*args, **kwargs)
            raise RuntimeError("ack lost")

        self.register_customer_and_product("确认厂", "ACK079")
        key = uuid4().hex
        data = dict(self.workbook_payload(), source_name=key)
        with patch("app.platform.idempotency._complete", side_effect=lose_ack):
            result = self.request("inquiries/workbook", data, key=key)
        self.assertEqual(result, self.request("inquiries/workbook", data, key=key))
        with self.client.get(result["artifact"]["download_url"],
                             headers={"Authorization": "Bearer " + self.token}) as response:
            self.assertEqual(response.status_code, 200)
            self.assertTrue(response.data.startswith(b"PK"))

    def test_client_precision_and_exit(self):
        from tools import openclaw_inquiry_api as cli

        rate = "7.2000000000000001"
        self.assertIn(rate.encode(), cli.encode_payload({"text": "X", "exchange_rate": rate}))
        args = ["analyze-text", "--text", "X", "--price-mode", "usd", "--exchange-rate", rate]
        with patch.object(cli, "read_api_key", return_value="secret"), redirect_stdout(io.StringIO()) as output:
            with patch.object(
                cli,
                "call",
                side_effect=[
                    {"data": {"capabilities": ["inquiries"]}},
                    {"paths": {"/api/v1/inquiries/analyze": {"post": {}}}},
                    {"error": "denied"},
                ],
            ):
                self.assertEqual(cli.main(args), 1)
            self.assertNotIn("secret", output.getvalue())
            self.assertIn("idempotency_key", json.loads(output.getvalue()))
