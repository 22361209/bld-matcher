from __future__ import annotations

from copy import deepcopy
from unittest import TestCase
from unittest.mock import Mock
from uuid import uuid4

from app.modules.costing.line_categories import CATEGORY_ROLES
from app.modules.costing.plan_calculation import calculate_plan
from tests.web_app_test_base import WebAppTestBase


def row(group, amount, **details):
    return {"category": group, "line_total": amount, **details}


class PlanMathTests(TestCase):
    def setUp(self):
        self.service = Mock()
        self.sheet = {
            "code": "SAMPLE",
            "items": [
                row("焊接组件", "10", scrap_expected=True, scrap_total_weight="2"),
                row("衬套焊件", "5", category_group="衬套组件", scrap_expected=True, scrap_total_weight="1"),
                row("球头组件", "8"),
                row("外包装", "0.333333333333333333", line_total_fraction="1/3"),
                row("外包装", "0.666666666666666667", line_total_fraction="2/3"),
                row("成品运费", "2"),
            ],
            "scrap_unit_price": "2", "scrap_credit": "5",
        }
        self.service.get.return_value = self.sheet

    def test_four_named_supply_stages_and_saved_sheet_unchanged(self):
        before = deepcopy(self.sheet)
        cases = [
            (list(CATEGORY_ROLES), "21", "5"),
            ([group for group in CATEGORY_ROLES if group != "球头组件"], "13", "5"),
            (["焊接组件", "本体表面处理", "内包装", "外包装", "包装公共工费", "成品运费"], "10", "3"),
            (["焊接组件", "成品运费"], "9", "3"),
        ]
        for selected, net, credit in cases:
            with self.subTest(selected=selected):
                result = calculate_plan(self.service, "id", selected)
                self.assertEqual(result["net_cost"], net)
                self.assertEqual(result["scrap_credit"], credit)
        self.assertEqual(self.sheet, before)

    def test_all_nine_groups_remain_distinct_and_scrap_threshold_is_applied_once(self):
        groups = list(CATEGORY_ROLES)
        self.sheet["items"] = [
            row("焊接组件", "10", scrap_expected=True, scrap_total_weight="1"),
            row("焊接组件", "30", scrap_expected=True, scrap_total_weight="1"),
            *[row(group, amount) for group, amount in zip(groups[1:], ("8", "12", "13", "5", "1", "2", "3", "4"), strict=True)],
        ]
        self.sheet["scrap_credit"] = "3"
        cases = [
            (groups, "88", "85"),
            ([group for group in groups if group != "球头组件"], "75", "72"),
            (groups[:2] + groups[5:], "58", "55"),
            (["焊接组件", "成品运费"], "44", "41"),
        ]
        for selection, gross, net in cases:
            with self.subTest(selection=selection):
                result = calculate_plan(self.service, "id", selection)
                self.assertEqual((result["subtotal"], result["net_cost"]), (gross, net))
                self.assertEqual(result["scrap_credit"], "3")

    def test_exact_fractions_explicit_zero_and_unknown_amounts(self):
        self.sheet["items"] += [row("内包装", "0"), row("内包装", None), row("", "100")]
        result = calculate_plan(self.service, "id", ["内包装", "外包装", "外包装", "本体表面处理"])
        self.assertEqual(result["net_cost"], "1")
        self.assertEqual(result["unclassified_count"], 1)
        self.assertEqual(result["groups"], [
            {"group": "本体表面处理", "amount": None, "line_count": 0, "missing_count": 0},
            {"group": "内包装", "amount": "0", "line_count": 2, "missing_count": 1},
            {"group": "外包装", "amount": "1", "line_count": 2, "missing_count": 0},
        ])
        self.assertEqual(calculate_plan(self.service, "id", ["内包装"])["net_cost"], "0")
        self.assertIsNone(calculate_plan(self.service, "id", ["本体表面处理"])["net_cost"])

    def test_manual_amount_with_no_excluded_manufacturing_and_no_prorating_otherwise(self):
        for override in ("2", "0"):
            with self.subTest(override=override):
                self.sheet.update(scrap_credit_override=override, scrap_credit=override)
                kept = calculate_plan(self.service, "id", ["焊接组件", "衬套组件", "球头组件"])
                self.assertEqual(kept["scrap_credit"], override)
                partial = calculate_plan(self.service, "id", ["焊接组件", "成品运费"])
                self.assertEqual(partial["scrap_credit"], None if override == "2" else "0")
                self.assertEqual(partial["net_cost"], "12")
                if override == "2":
                    self.assertIn("手填抵减", partial["note"])
                else:
                    self.assertEqual(partial["note"], "")

    def test_manual_credit_is_not_guessed_without_evidence_or_with_unclassified_lines(self):
        self.sheet.update(scrap_credit_override="2", scrap_credit="2")
        self.sheet["items"] = [row("焊接组件", "40"), row("球头组件", "13"), row("成品运费", "4")]
        self.assertIsNone(calculate_plan(self.service, "id", ["焊接组件", "成品运费"])["scrap_credit"])
        self.sheet["items"][0].update(scrap_expected=True, scrap_total_weight="2")
        self.sheet["items"].append(row("", "1"))
        self.assertIsNone(calculate_plan(self.service, "id", ["焊接组件", "成品运费"])["scrap_credit"])

    def test_missing_selected_scrap_is_not_zero_or_a_blocker(self):
        self.sheet["items"][0]["scrap_total_weight"] = None
        self.sheet["scrap_credit"] = None
        result = calculate_plan(self.service, "id", ["焊接组件"])
        self.assertEqual(result["net_cost"], "10")
        self.assertIsNone(result["scrap_credit"])
        self.assertIn("缺少", result["note"])
        excluded_unknown = calculate_plan(self.service, "id", ["衬套组件"])
        self.assertEqual(excluded_unknown["net_cost"], "4")
        self.assertEqual(excluded_unknown["scrap_credit"], "1")


class PlanWebTests(WebAppTestBase):
    def test_model_lookup_and_calculation_are_read_only_and_private(self):
        from app.modules.costing.transfer_service import CostingTransferService

        self.login()
        service = self.web.app.extensions["costing_service"]
        service.create({"code": "PLAN-" + uuid4().hex[:12], "kind": "arm",
                        "items": [{"category": "焊接组件", "name": "测试件", "amount": "10"},
                                  {"category": "球头组件", "name": "测试球头", "amount": "12"},
                                  {"category": "成品运费", "name": "测试运费", "amount": "2"}],
                        "suggested_tax_price_override": "38"}, actor="007")
        page = self.client.get("/costs")
        self.assertIn("按方案测算", page.get_data(as_text=True))
        headers = {"Accept": "application/json"}
        hits = self.client.get("/costs/plans/models", query_string={"q": "PLAN-"}, headers=headers)
        self.assertEqual(hits.status_code, 200)
        self.assertEqual(hits.headers["Cache-Control"], "private, no-store")
        models = hits.json["models"]
        self.assertEqual(len(models), 1)
        self.assertEqual(set(models[0]), {"id", "code", "kind"})
        record_id = models[0]["id"]
        before = service.get(record_id)
        revisions = service.revisions(record_id)
        exporter = CostingTransferService(service.db_path)
        original_export = exporter.export_snapshot()
        params = [("model", record_id), ("group", "焊接组件"), ("group", "成品运费")]
        response = self.client.get("/costs/plans/calculate", query_string=params, headers=headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["result"]["net_cost"], "12")
        self.assertEqual(response.headers["Cache-Control"], "private, no-store")
        self.assertEqual(self.client.post("/costs/plans/calculate", json={}).status_code, 405)
        self.assertEqual(self.client.get("/costs/plans/calculate",
                                         query_string={"model": record_id, "group": "其他"},
                                         headers=headers).status_code, 422)
        self.assertEqual(before["net_cost"], "24")
        self.assertEqual(before["suggested_tax_price"], "38")
        self.assertEqual(service.get(record_id), before)
        self.assertEqual(service.revisions(record_id), revisions)
        self.assertEqual(exporter.export_snapshot(), original_export)

    def test_exact_model_and_manual_scrap_reproductions(self):
        self.login()
        service = self.web.app.extensions["costing_service"]
        headers = {"Accept": "application/json"}
        code = "ZZ-EXACT200"
        source = {"kind": "stamping", "product_code": "TEST-STEEL", "name": "钢板", "model": code,
                  "spec": "", "source_id": "qa-steel", "gross_weight": "2.5", "pieces": "1",
                  "net_weight": None, "scrap_weight": None}
        record = service.create({
            "code": code, "kind": "arm", "scrap_credit_override": "2",
            "items": [
                {"name": "自制冲压", "category": "焊接组件", "mode": "weight", "unit_price": "16",
                 "weight": "2.5", "product_code": "TEST-STEEL", "weight_source": source},
                {"name": "外购球头", "category": "球头组件", "mode": "unit", "unit_price": "13",
                 "quantity": "1", "material_attribute": "外购"},
                {"name": "运费", "category": "成品运费", "amount": "4"},
            ],
        }, actor="007")
        for i in range(22):
            service.create({"code": f"AA-ALTERNATE{i:02}", "name": code, "items": [
                {"name": "焊件", "category": "焊接组件", "amount": "10"},
            ]}, actor="007")
        exact = self.client.get("/costs/plans/models", query_string={"q": " zz-exact200 "}, headers=headers)
        self.assertEqual(exact.json, {"ok": True, "models": [{"id": record["id"], "code": code, "kind": "arm"}],
                                      "more": False})
        partial = self.client.get("/costs/plans/models", query_string={"q": "EXACT200"}, headers=headers)
        self.assertEqual(len(partial.json["models"]), 20)
        self.assertTrue(partial.json["more"])

        def measure(*groups):
            query = [("model", record["id"])] + [("group", group) for group in groups]
            response = self.client.get("/costs/plans/calculate", query_string=query, headers=headers)
            self.assertEqual(response.status_code, 200)
            return response.json["result"]

        without_ball = measure("焊接组件", "成品运费")
        self.assertEqual((without_ball["subtotal"], without_ball["scrap_credit"], without_ball["net_cost"]),
                         ("44", "2", "42"))
        without_stamp = measure("球头组件", "成品运费")
        self.assertEqual((without_stamp["scrap_credit"], without_stamp["net_cost"]), (None, "17"))
        self.assertIn("未扣减", without_stamp["note"])
        self.assertEqual(measure(*CATEGORY_ROLES)["net_cost"], "55")
        self.assertEqual(service.get(record["id"])["net_cost"], "55")

    def test_sale_price_only_permissions_do_not_access_plan_endpoints(self):
        from app.modules.admin.factory import get_admin_service
        self.login()
        with self.client.session_transaction() as state:
            admin_id = state["user_id"]
        user = "plan-viewer-" + uuid4().hex[:8]
        get_admin_service().save_user(
            {"username": user, "display_name": user, "password": "viewer-password",
             "role": "viewer", "active": "1", "permission_overrides": {"view_costs": "allow"}},
            actor="007", actor_user_id=admin_id,
        )
        viewer = self.web.app.test_client()
        viewer.post("/login", data={"username": user, "password": "viewer-password"})
        page = viewer.get("/costs")
        self.assertEqual(page.status_code, 200)
        self.assertNotIn("按方案测算", page.get_data(as_text=True))
        for path in ("/costs/plans/models?q=PLAN", "/costs/plans/calculate?model=example"):
            with self.subTest(path=path):
                self.assertEqual(viewer.get(path, headers={"Accept": "application/json"}).status_code, 403)
