from pathlib import Path
import re
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from app.database import connect
from app.modules.costing.cost_refresh import CostRefreshService
from app.modules.costing.domain import CostingConflict, CostingValidationError
from app.modules.costing.material_price_match import MaterialMatches
from app.modules.costing.repository import SQLiteCostingRepository
from app.modules.costing.material_prices import MaterialPriceService
from app.modules.costing.service import CostingService
from app.modules.costing.transfer_service import CostingTransferService
from app.modules.costing.weight_lookup import CostWeightLookup
from app.modules.materials.bom_store import update_bom
from app.modules.materials.costing_grades import read_costing_grade_rows
from app.modules.materials.item_store import upsert_material_item
from app.modules.materials.repository import SQLiteMaterialRepository
from tests.web_app_test_base import WebAppTestBase


def projected_matches(connection, materials=None):
    sheets = SQLiteCostingRepository(connection).list(q="", kind="", status="", sort="code", limit=-1, offset=0)
    matcher = MaterialMatches(read_costing_grade_rows(connection) if materials is None else materials)
    return [({"record_id": sheet["id"], "code": sheet["code"], "position": i}, *matcher.lookup(row))
            for sheet in sheets for i, row in enumerate(sheet["items"], 1) if row["mode"] == "weight"]


class StampingPricesTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "test.sqlite3"
        self.service = CostingService(self.path)
        self.prices = MaterialPriceService(self.service)
        self.conn = connect(self.path)
        self.addCleanup(self.conn.close)
        self.base = {"model": "8057", "part": "主板", "spec_text": "2.5×357×1260", "pieces": "4"}
        self.change = self.prices.request("SPHC", "5.123")

    def material(self, code, **kwargs):
        item_id = upsert_material_item(self.conn, {**self.base, "code": code, **kwargs})
        self.conn.commit()
        return item_id

    @staticmethod
    def weight(code, **kwargs):
        return {"category": "焊接组件", "name": "主板", "product_code": code, "mode": "weight", "unit_price": "3",
                "processing_fee": "1", "quantity": "2", "weight": "4", "scrap_expected": True, **kwargs}

    def sheet(self, code, items, **kwargs):
        return self.service.create({"code": code, "items": items, **kwargs}, actor="制表员")

    def test_grade_rate_can_be_set_before_any_sheet_and_keeps_exact_history(self):
        first = self.prices.preview(self.change)
        self.prices.apply(self.change, first["digest"], actor="采购")
        self.assertEqual(self.prices.catalog()["rates"], {"SPHC": "5.123"})
        for grade, price in [("SAPH440", "0"), ("SPHC", "6.100012")]:
            change = self.prices.request(grade, price)
            self.prices.apply(change, self.prices.preview(change)["digest"], actor="核算")
        self.assertEqual(self.prices.catalog()["rates"], {"SPHC": "6.100012", "SAPH440": "0"})
        self.assertEqual([(r["grade"], r["price"], r["actor"]) for r in self.prices.catalog()["history"]],
                         [("SPHC", "6.100012", "核算"), ("SAPH440", "0", "核算"), ("SPHC", "5.123", "采购")])
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM audit_logs WHERE target_type='costing_grade_rate'").fetchone()[0], 3)

    def test_saving_a_grade_price_never_mutates_existing_sheets_or_revisions(self):
        self.material("P1")
        record = self.sheet("K8057LA", [self.weight("P1")])
        self.sheet("K8057RA", [self.weight("P1")])
        before = CostingTransferService(self.path).export_snapshot()
        preview = self.prices.preview(self.change)
        self.prices.apply(self.change, preview["digest"], actor="采购")
        self.assertEqual(CostingTransferService(self.path).export_snapshot(), before)
        self.assertEqual(self.service.get(record["id"]), record)

    def test_grade_lookup_and_weight_lookup_share_standalone_and_active_master_rules(self):
        update_bom(self.conn, dict(action="create", kind="冲压件", name="主板", code="NEW", spec="2×100×1200", pieces=2))
        self.conn.commit()
        lookup = CostWeightLookup("qa", materials=SQLiteMaterialRepository(self.conn))
        choice, = lookup.candidates("NEW", "stamping")
        items = [self.weight("NEW", weight_choice=choice["token"])]
        lookup.apply(items)
        saved = self.sheet("K8057LA", items)
        preview = self.prices.preview(self.change)
        self.assertEqual(projected_matches(self.conn)[0][1]["material_grade"], "SPHC")
        self.prices.apply(self.change, preview["digest"], actor="qa")
        self.assertEqual(self.service.get(saved["id"])["items"][0]["unit_price"], "3")
        refresh = CostRefreshService(self.service)
        refresh.confirm(refresh.preview()["token"], actor="qa")
        self.assertEqual(self.service.get(saved["id"])["items"][0]["unit_price"], self.change["price"])
        update_bom(self.conn, dict(action="assembly_save", code="W", name="母件", child_code=["NEW"], child_qty=["1"]))
        self.conn.commit()
        self.assertEqual(projected_matches(self.conn)[0][1]["material_grade"], "SPHC")
        update_bom(self.conn, dict(action="usage", code="NEW", parent="W", active="0", qty="1"))
        self.conn.commit()
        self.assertEqual(lookup.candidates("NEW"), [])
        self.assertIsNone(projected_matches(self.conn)[0][1])

    def test_one_grade_matches_components_but_setting_it_preserves_every_sheet(self):
        self.material("P1")
        self.material("P2", part="副板")
        self.material("P440")
        first = self.sheet("K8057LA", [self.weight("p1"), self.weight("P440"), self.weight("MISSING440"),
                                      self.weight("P2", name="焊接管", scrap_expected=False), self.weight("P2", mode="unit"),
                                      self.weight("P2", category="成品运费", name="运费", mode="freight")],
                           scrap_credit_override="2", suggested_tax_price_override="121")
        plates = [self.sheet(code, [self.weight("P2", name="副板")]) for code in ("K8070LA", "K8070RA")]
        preview = self.prices.preview(self.change)
        matches = projected_matches(self.conn)
        self.assertEqual([(row["code"], row["position"]) for row, material, _ in matches
                          if material and material["material_grade"] == "SPHC"],
                         [("K8057LA", 1), ("K8070LA", 1), ("K8070RA", 1)])
        self.assertEqual([reason for _, material, reason in matches if reason and not material], ["材料明细中没有此编码"])
        self.assertEqual(self.service.get(first["id"])["version"], 1)
        self.prices.apply(self.change, preview["digest"], actor="采购")
        record = self.service.get(first["id"])
        self.assertEqual(record, first)
        self.assertEqual((record["calculated_cost"], record["net_cost"], record["minimum_tax_price"], record["suggested_tax_price"]),
                         ("122", "120", "165", "121"))
        self.assertEqual((record["scrap_credit_override"], record["suggested_tax_price_override"]), ("2", "121"))
        for sheet in plates:
            self.assertEqual(self.service.get(sheet["id"]), sheet)
            self.assertEqual((sheet["items"][0]["line_total"], sheet["items"][0]["unit_price"]), ("26", "3"))
        self.assertEqual(len(CostingTransferService(self.path).export_snapshot()["revisions"]), 3)
        with self.assertRaises(CostingConflict):
            self.prices.apply(self.change, preview["digest"], actor="采购")

    def test_stale_price_preview_and_auditing_failure_cannot_change_prices_or_sheets(self):
        self.material("P")
        a, b = [self.sheet(name, [self.weight("P")]) for name in ("A", "B")]
        initial = self.prices.preview(self.change)
        with patch("app.modules.costing.grade_rates.log_event", side_effect=RuntimeError("模拟审计失败")), self.assertRaises(RuntimeError):
            self.prices.apply(self.change, initial["digest"], actor="采购")
        self.assertEqual(self.prices.catalog()["rates"], {})
        self.prices.apply(self.change, initial["digest"], actor="采购")
        second = self.prices.request("SPHC", "6")
        stale = self.prices.preview(second)
        for price in ["4", self.change["price"]]:
            change = self.prices.request("SPHC", price)
            self.prices.apply(change, self.prices.preview(change)["digest"], actor="采购")
        with self.assertRaises(CostingConflict):
            self.prices.apply(second, stale["digest"], actor="采购")
        self.assertEqual(self.prices.catalog()["rates"], {"SPHC": "5.123"})
        self.assertEqual(len(self.prices.catalog()["history"]), 3)
        self.assertEqual([self.service.get(row["id"]) for row in (a, b)], [a, b])

    def test_invalid_grade_or_price_cannot_be_confirmed_even_when_called_directly(self):
        for grade, price in [("SPHC", "-1"), ("SPHC", ""), ("SPHC", "NaN"), ("UNKNOWN", "4")]:
            with self.subTest(grade=grade, price=price), self.assertRaises(CostingValidationError):
                self.prices.apply({"grade": grade, "price": price}, "", actor="qa")
        self.assertFalse(self.prices.catalog()["rates"])

    def test_verified_stamping_source_distinguishes_duplicate_or_inactive_materials(self):
        from app.modules.materials.item_store import get_material_item
        m1 = self.material("C")
        self.material("C")
        source = {"kind": "stamping", "product_code": "C", "name": "主板", "model": "8057",
                  "spec": "2×30×100", "source_id": get_material_item(self.conn, m1)["sync_id"], "pieces": "1",
                  "gross_weight": "4", "net_weight": "3", "scrap_weight": "1"}
        stamp = self.sheet("K8057LA", [self.weight("C", weight_source=source)])
        with self.assertRaisesRegex(CostingValidationError, "冲压件"):
            self.sheet("K8057RB", [self.weight("C", weight_source={**source, "kind": "tube",
                       "pieces": None, "net_weight": None, "scrap_weight": None})])
        self.sheet("K8057RB", [self.weight("C", name="焊接管", scrap_expected=False)])
        matches = projected_matches(self.conn)
        self.assertEqual([reason for _, material, reason in matches if material], ["已确认取重来源"])
        self.material("C", id=m1, active="0")
        revised = projected_matches(self.conn)
        self.assertFalse(any(material for _, material, _ in revised))
        self.assertEqual([(row["record_id"], reason) for row, _, reason in revised if reason],
                         [(stamp["id"], "原取重材料已停用或不存在")])

    def test_different_grades_and_ambiguous_history_are_reviewed(self):
        self.material("C8057L")
        self.material("C440R")
        self.material("DUP")
        # Name and model match only the first row. Neither can break a code tie.
        self.material("DUP", model="9900", part="副板")
        self.material("GEN", model="8058", part="支架")
        left = self.sheet("K8057LA", [self.weight("C8057L")])
        right = self.sheet("K8057RA", [self.weight("C440R")])
        self.sheet("K8057LB", [self.weight("DUP")])
        self.sheet("K8058RA", [self.weight("", name="支架")])
        self.sheet("K8058B", [self.weight("", name="支架")])  # No left/right suffix.
        preview = self.prices.preview(self.change)
        matches = projected_matches(self.conn)
        self.assertEqual({row["code"]: material["material_grade"] for row, material, _ in matches if material},
                         {"K8057LA": "SPHC", "K8057RA": "SAPH440"})
        self.assertEqual([reason for row, _, reason in matches if row["code"].startswith("K8058")],
                         ["冲压件缺少材料编码，请确认取重来源"] * 2)
        self.assertIn("多条", next(reason for row, _, reason in matches if row["code"] == "K8057LB"))
        self.prices.apply(self.change, preview["digest"], actor="采购")
        self.assertEqual(self.service.get(left["id"])["version"], 1)
        self.assertEqual(self.service.get(right["id"])["version"], 1)

    def test_distinct_grades_within_one_parent_and_unmatched_or_conflicting_codes(self):
        self.material("PLAIN", model="8440", material_grade="SAPH440")
        self.material("P440", model="8440", material_grade="SPHC")
        self.material("P４４０", model="8440")
        self.material("OTHER４４０", model="8440")
        with self.assertRaises(CostingValidationError):
            self.sheet("K8440LA", [self.weight("P440", part_code="PLAIN")])
        self.assertEqual(self.service.list(q="K8440LA")["total"], 0)
        record = self.sheet("K8440LA", [self.weight("PLAIN"), self.weight("P440"),
                            self.weight("P４４０"), self.weight("OTHER440")])
        matches = projected_matches(self.conn)
        self.assertEqual([(row["position"], material["material_grade"]) for row, material, _ in matches if material],
                         [(1, "SPHC"), (2, "SAPH440"), (3, "SPHC")])
        self.assertEqual([(row["position"], reason) for row, material, reason in matches if not material], [
            (4, "材料明细中没有此编码"),
        ])
        change = self.prices.request("SAPH440", "9")
        preview = self.prices.preview(change)
        self.prices.apply(change, preview["digest"], actor="采购")
        self.assertEqual([r["unit_price"] for r in self.service.get(record["id"])["items"]], ["3"] * 4)
        refresh = CostRefreshService(self.service)
        preview = refresh.preview()
        self.assertEqual([r["position"] for r in preview["details"][0]["rows"]], [2])
        refresh.confirm(preview["token"], actor="qa")
        self.assertEqual([r["unit_price"] for r in self.service.get(record["id"])["items"]], ["3", "9", "3", "3"])

    def test_matched_material_with_invalid_grade_is_distinct_from_missing_material(self):
        self.sheet("K8057LA", [self.weight("BROKEN"), self.weight("MISSING")])
        material = {"sync_id": "legacy", "code": "BROKEN", "model": "8057", "part": "主板", "material_grade": None}
        first, second = projected_matches(self.conn, [material])
        self.assertEqual((first[1], first[2]), (material, "唯一材料编码"))
        self.assertEqual((second[1], second[2]), (None, "材料明细中没有此编码"))


class StampingPriceWebTest(WebAppTestBase):
    path = "/costs/material-prices"

    def test_general_auditors_cannot_view_or_search_old_or_new_grade_prices(self):
        from app.modules.admin.factory import get_admin_service
        from app.platform.audit_store import log_event

        self.client = self.web.app.test_client()
        self.login()
        with self.client.session_transaction() as state:
            admin = state["user_id"]
        with self.web.connect(self.web.DB_PATH) as connection:
            log_event(connection, "维护冲压材料单价", "costing_grade_rate", "SAPH440",
                      detail="5.129923 → 6.543211 元/kg", actor="采购")
        prices = MaterialPriceService(self.web.app.extensions["costing_service"])
        for value in ("7.987651", "8.125489"):
            change = prices.request("SAPH440", value)
            prices.apply(change, prices.preview(change)["digest"], actor="采购")
        with self.web.connect(self.web.DB_PATH) as connection:
            details = [row[0] for row in connection.execute(
                "SELECT detail FROM audit_logs WHERE target_type='costing_grade_rate' AND target_key='SAPH440' ORDER BY id"
            )]
        self.assertEqual(len(details), 3)
        self.assertEqual(details[0], "5.129923 → 6.543211 元/kg")
        self.assertIn("5.129923 → 6.543211 元/kg", self.client.get("/logs?q=6.543211").get_data(as_text=True))
        self.assertIn("7.987651", self.client.get(self.path).get_data(as_text=True))
        get_admin_service().save_user({
            "username": "steel-auditor", "display_name": "审计", "password": "test-audit-pw", "role": "viewer",
            "active": "1", "permission_overrides": {"view_logs": "allow", "view_catalog_prices": "allow",
                                                     "view_costs": "deny", "manage_costs": "deny"},
        }, actor="007", actor_user_id=admin)
        auditor = self.web.app.test_client()
        self.assertEqual(auditor.post("/login", data={"username": "steel-auditor", "password": "test-audit-pw"}).status_code, 302)
        self.assertEqual(auditor.get(self.path, headers={"Accept": "application/json"}).status_code, 403)
        logs = auditor.get("/logs?q=SAPH440").get_data(as_text=True)
        self.assertIn("维护冲压材料单价", logs)
        for price in ("5.129923", "6.543211", "7.987651", "8.125489"):
            self.assertNotIn(price, logs)
            self.assertNotIn("维护冲压材料单价", auditor.get("/logs?q=" + price).get_data(as_text=True))
            self.assertNotIn(price, "".join(details[1:]))

    def test_authenticated_preview_csrf_signed_confirmation_and_real_write(self):
        from app.modules.admin.factory import get_admin_service
        from app.modules.materials.factory import get_material_service

        self.login()
        self.web.app.config["TESTING"] = False
        self.addCleanup(self.web.app.config.update, TESTING=True)
        material = {"code": "WEB-STEEL", "model": "5010", "part": "主板", "spec_text": "2×100×100",
                    "pieces": "1", "material_grade": "SPHC"}
        get_material_service().save_item(material, actor="007")
        costs = self.web.app.extensions["costing_service"]
        record = costs.create({"code": "WEB-5010", "items": [StampingPricesTest.weight("WEB-STEEL")]}, actor="007")
        self.assertIn(f'href="{self.path}"', self.client.get("/costs").get_data(as_text=True))
        page = self.client.get(self.path).get_data(as_text=True)
        csrf = re.search(r'name="csrf_token" value="([^"]+)"', page)[1]
        data = {"grade": "SPHC", "price": "7"}
        self.assertEqual(self.client.post(self.path+"/preview", data=data, headers={"Accept": "application/json"}).status_code, 400)
        data["csrf_token"] = csrf
        preview = self.client.post(self.path+"/preview", data=data)
        self.assertEqual(preview.status_code, 200)
        html = preview.get_data(as_text=True)
        self.assertNotIn("WEB-5010", html)
        self.assertIn("确认保存单价", html)
        self.assertIn("已有成本单保持原价", html)
        token = re.search(r'name="token" value="([^"]+)"', html)[1]
        headers = {"Accept": "application/json"}
        self.assertEqual(self.client.post(self.path+"/apply", data={"csrf_token": csrf, "token": "invalid"+token}, headers=headers).status_code, 422)
        applied = self.client.post(self.path+"/apply", data={"csrf_token": csrf, "token": token}, headers=headers)
        self.assertEqual(applied.get_json(), {"ok": True, "grade": "SPHC", "price": "7", "rows": 0, "models": 0})
        self.assertEqual(costs.get(record["id"]), record)
        self.assertIn("<td>SPHC</td><td>7</td>", self.client.get(self.path).get_data(as_text=True))
        self.assertIn("无需保存", self.client.post(self.path + "/preview", data=data).get_data(as_text=True))
        self.assertEqual(self.client.post(self.path+"/apply", data={"csrf_token": csrf, "token": token}, headers=headers).status_code, 409)
        with self.client.session_transaction() as state:
            admin_id = state["user_id"]
        get_admin_service().save_user({"username": "material-price-viewer", "display_name": "只读", "password": "test-viewer-pw",
                                       "role": "viewer", "active": "1",
                                       "permission_overrides": {"view_costs": "allow", "view_cost_details": "allow"}},
                                      actor="007", actor_user_id=admin_id)
        viewer = self.web.app.test_client()
        login_csrf = re.search(r'name="csrf_token" value="([^"]+)"', viewer.get("/login").get_data(as_text=True))[1]
        viewer.post("/login", data={"username": "material-price-viewer", "password": "test-viewer-pw", "csrf_token": login_csrf})
        self.assertNotIn(f'href="{self.path}"', viewer.get("/costs").get_data(as_text=True))
        self.assertEqual(viewer.get(self.path, headers=headers).status_code, 403)


class StampingPriceSelectionWebTest(WebAppTestBase):
    def test_save_rechecks_new_automatic_prices_but_keeps_manual_prices_and_existing_sheets(self):
        from app.modules.costing.material_prices import MaterialPriceService
        from app.modules.materials.factory import get_material_service

        self.login()
        costs = self.web.app.extensions["costing_service"]
        prices = MaterialPriceService(costs)
        get_material_service().save_item({"code": "WEB-STEEL", "model": "5010", "part": "主板", "material_grade": "SPHC",
                                          "spec_text": "2×100×100", "pieces": "1", "net_weight": "0.10"}, actor="007")
        headers = {"Accept": "application/json"}

        def set_price(value):
            change = prices.request("SPHC", value)
            prices.apply(change, prices.preview(change)["digest"], actor="采购")

        def pick():
            option, = self.client.get("/costs/weight-lookup?code=WEB-STEEL&kind=stamping").get_json()["candidates"]
            return {"category": "焊接组件", "name": "主板", "mode": "weight", "product_code": "WEB-STEEL",
                    "weight_choice": option["token"], "weight": option["gross_weight"], "quantity": "2",
                    "unit_price": option["unit_price"], "auto_grade_price": True}

        def create(code, row):
            return self.client.post("/costs/new", headers=headers, json={"code": code, "items": [row]})

        set_price("5")
        stale = pick()
        self.assertEqual((stale["unit_price"], stale["weight"]), ("5", "0.157"))
        first = create("SAVED", stale).get_json()["record"]
        self.assertEqual(first["net_cost"], "1.57")
        set_price("9")
        failed = create("NEW", stale)
        self.assertEqual(failed.status_code, 409, failed.get_json())
        self.assertIn("冲压材料单价已变化", failed.get_json()["error"])
        saved_row = {**stale, "id": first["items"][0]["id"]}
        del saved_row["weight_choice"]
        url = "/costs/" + first["id"]
        failed = self.client.post(url, headers=headers, json={"version": 1, "items": [saved_row, stale]})
        self.assertEqual(failed.status_code, 409, failed.get_json())
        self.assertEqual(costs.get(first["id"]), first)
        self.assertEqual(costs.list()["total"], 1)
        noted = self.client.post(url, headers=headers, json={"version": 1, "items": [saved_row], "remark": "复核"})
        self.assertEqual(noted.status_code, 200, noted.get_json())
        self.assertEqual(noted.get_json()["record"]["net_cost"], "1.57")
        reweighed = {**saved_row, "weight_choice": pick()["weight_choice"]}
        unchanged = self.client.post(url, headers=headers, json={"version": 2, "items": [reweighed]})
        self.assertEqual(unchanged.status_code, 200, unchanged.get_json())
        self.assertEqual(unchanged.get_json()["record"]["net_cost"], "1.57")
        manual = dict(stale)
        del manual["auto_grade_price"]
        saved = create("MANUAL", manual).get_json()["record"]
        self.assertEqual(saved["net_cost"], "1.57")
        self.assertNotIn("auto_grade_price", saved["items"][0])
        refreshed = create("NEW", pick()).get_json()["record"]
        self.assertEqual((refreshed["items"][0]["unit_price"], refreshed["net_cost"]), ("9", "2.826"))
        self.assertNotIn("_selected_grade_rate", costs.get(refreshed["id"])["items"][0])
