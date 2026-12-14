from __future__ import annotations

from decimal import Decimal
from html.parser import HTMLParser
from uuid import uuid4

from tests.web_app_test_base import WebAppTestBase


class FormFields(HTMLParser):
    def __init__(self, body):
        super().__init__()
        self.fields = {}
        self.options = {}
        self.select = None
        self.feed(body)

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        if tag in {"input", "textarea", "select"} and "name" in attributes:
            self.fields.setdefault(attributes["name"], []).append(attributes)
        if tag == "select":
            self.select = attributes.get("name")
        elif tag == "option" and self.select:
            self.options.setdefault(self.select, []).append(attributes)

    def handle_endtag(self, tag):
        if tag == "select":
            self.select = None

    def field(self, name):
        return self.fields[name][0]

    def selected(self, name):
        return [option["value"] for option in self.options[name] if "selected" in option]


class TubeWeightWebTest(WebAppTestBase):
    """Exercise the real routes and services against WebAppTestBase's guarded fixture."""

    def setUp(self):
        from app.modules.tubes.factory import get_tube_service

        self.web.app.config["TESTING"] = True
        self.client = self.web.app.test_client()
        self.login()
        self.tubes = get_tube_service()
        self.code = "TUBE-WEB-" + uuid4().hex[:12].upper()

    def tearDown(self):
        self.web.app.config["TESTING"] = True

    def payload(self, **extra):
        if extra.get("id") and "revision" not in extra:
            extra["revision"] = self.edit_revision(extra["id"])
        return {
            "code": self.code, "tube_type": "普通管", "spec_text": "Φ41×Φ34.5×41.5",
            "weight_mode": "auto", "weight_kg": "999", "outer_diameter_mm": "41",
            "inner_diameter_mm": "34.5", "weight_length_mm": "41.5",
            "tolerance_mm": "0.25", "consumption_mm": "3", "purchase_base": "8",
            "blank_length_text": "规格中的旧长度不参与计重", "active": "1", **extra,
        }

    def edit_revision(self, item_id):
        page = self.client.get(f"/tubes/{item_id}/edit")
        self.assertEqual(page.status_code, 200)
        return FormFields(page.get_data(as_text=True)).field("revision")["value"]

    def records(self, code=None):
        return self.tubes.list_items(filters={"query": code or self.code}, limit=100, offset=0)["records"]

    def csrf(self):
        return FormFields(self.client.get("/tubes/new").get_data(as_text=True)).field("csrf_token")["value"]

    def resolved_weight(self, code):
        row = self.tubes.bom_detail(code)
        self.assertEqual(row["code"], code)
        return Decimal(str(row["weight_kg"])) if row["weight_kg"] is not None else None

    def test_new_form_defaults_to_auto_without_guessing_length(self):
        response = self.client.get("/tubes/new")
        self.assertEqual(response.status_code, 200)
        body = response.get_data(as_text=True)
        fields = FormFields(body)
        self.assertIn("新增管件", body)
        self.assertEqual(fields.selected("weight_mode"), ["auto"])
        self.assertEqual(fields.field("weight_length_mm")["value"], "")
        self.assertEqual(fields.field("weight_kg")["value"], "")
        self.assertIn("readonly", fields.field("weight_kg"))
        self.assertIn("mm", body)

    def test_legacy_manual_edit_keeps_recorded_weight_and_blank_length(self):
        item_id = self.tubes.save({"code": self.code, "tube_type": "普通管", "spec_text": "18×2×50",
                                   "weight_kg": "0.1052"}, actor="fixture")
        response = self.client.get(f"/tubes/{item_id}/edit")
        self.assertEqual(response.status_code, 200)
        fields = FormFields(response.get_data(as_text=True))
        self.assertEqual(fields.selected("weight_mode"), ["manual"])
        self.assertEqual(fields.field("weight_kg")["value"], "0.1052")
        self.assertEqual(fields.field("weight_length_mm")["value"], "")
        self.assertNotIn("readonly", fields.field("weight_kg"))

    def test_kg6028_invalid_borrowing_restores_manual_weight_on_error(self):
        precision = "0.123456789012345"
        code = "kg6028"
        item_id = self.tubes.save(self.payload(code=code, weight_mode="manual", weight_kg=precision), actor="fixture")
        # This class shares a database. Release the reserved code for the other KG6028 scenario.
        self.addCleanup(lambda: self.tubes.save({**self.tubes.get_item(item_id), "code": self.code}, actor="fixture"))
        before = self.tubes.get_item(item_id)
        submitted = self.payload(id=str(item_id), code=code, weight_mode="manual", weight_kg="",
                                 borrowed_from=self.code + "-MISSING", note="借用失败后继续编辑")
        rejected = self.client.post("/tubes/save", data=submitted)
        self.assertEqual(rejected.status_code, 400)
        body = rejected.get_data(as_text=True)
        self.assertIn("借用来源编号不存在", body)
        fields = FormFields(body)
        self.assertEqual(fields.field("weight_kg")["value"], precision)
        self.assertEqual(fields.field("borrowed_from")["value"], submitted["borrowed_from"])
        self.assertEqual(self.tubes.get_item(item_id), before)

        corrected = {**submitted, "borrowed_from": "", "weight_kg": fields.field("weight_kg")["value"]}
        saved = self.client.post("/tubes/save", data=corrected)
        self.assertEqual(saved.status_code, 302)
        current = self.tubes.get_item(item_id)
        self.assertEqual((current["weight_mode"], current["borrowed_from"], current["weight_kg"]),
                         ("manual", "", float(precision)))
        self.assertEqual(current["note"], submitted["note"])

    def test_kg6028_rejects_auto_case_insensitively_and_preserves_manual_precision(self):
        precision = "0.123456789012345"
        item_id = self.tubes.save(self.payload(code="KG6028", weight_mode="manual", weight_kg=precision), actor="fixture")
        self.addCleanup(lambda: self.tubes.save({**self.tubes.get_item(item_id), "code": self.code}, actor="fixture"))
        before = self.tubes.get_item(item_id)
        for code in ("KG6028", "kg6028", "Kg6028"):
            with self.subTest(code=code):
                rejected = self.client.post("/tubes/save", data=self.payload(id=str(item_id), code=code, weight_mode="auto"))
                self.assertEqual(rejected.status_code, 400)
                body = rejected.get_data(as_text=True)
                self.assertIn("KG6028", body)
                self.assertIn("手工", body)
                self.assertEqual(self.tubes.get_item(item_id), before)

        page = self.client.get(f"/tubes/{item_id}/edit")
        self.assertEqual(page.status_code, 200)
        fields = FormFields(page.get_data(as_text=True))
        self.assertEqual(fields.selected("weight_mode"), ["manual"])
        self.assertEqual(fields.field("weight_kg")["value"], precision)
        self.assertNotIn("readonly", fields.field("weight_kg"))
        saved = self.client.post("/tubes/save", data=self.payload(
            id=str(item_id), code="KG6028", weight_mode="manual", weight_kg=precision,
            weight_length_mm="50", note="保持手工原重量"))
        self.assertEqual(saved.status_code, 302)
        current = self.tubes.get_item(item_id)
        self.assertEqual((current["weight_mode"], current["weight_kg"], current["weight_length_mm"]),
                         ("manual", float(precision), 50))
        self.assertEqual(self.resolved_weight("KG6028"), Decimal(precision))

    def test_other_kg_code_keeps_general_automatic_calculation(self):
        response = self.client.post("/tubes/save", data=self.payload(code="KG8097"))
        self.assertEqual(response.status_code, 302)
        record, = self.records("KG8097")
        self.assertEqual(record["weight_mode"], "auto")
        self.assertAlmostEqual(record["weight_kg"], 0.1353899503125, places=14)

    def test_auto_save_recomputes_forged_weight_and_changed_length(self):
        response = self.client.post("/tubes/save", data=self.payload())
        self.assertEqual(response.status_code, 302)
        record, = self.records()
        self.assertEqual(record["weight_mode"], "auto")
        self.assertEqual(record["weight_length_mm"], 41.5)
        self.assertAlmostEqual(record["weight_kg"], 0.1353899503125, places=14)
        self.assertEqual(record["purchase_base"], 8)
        changed = self.client.post("/tubes/save", data=self.payload(id=str(record["id"]),
                                   weight_length_mm="50", weight_kg="888"))
        self.assertEqual(changed.status_code, 302)
        updated = self.tubes.get_item(record["id"])
        self.assertEqual(updated["weight_length_mm"], 50)
        self.assertAlmostEqual(updated["weight_kg"], 0.1611064771875, places=14)

    def test_missing_length_saves_unknown_weight_and_does_not_infer_specification(self):
        response = self.client.post("/tubes/save", data=self.payload(weight_length_mm="", blank_length_text="41.5"))
        self.assertEqual(response.status_code, 302)
        record, = self.records()
        self.assertEqual(record["weight_mode"], "auto")
        self.assertIsNone(record["weight_length_mm"])
        self.assertIsNone(record["weight_kg"])
        self.assertIsNone(self.resolved_weight(self.code))

    def test_invalid_new_input_returns_400_and_preserves_values_and_new_title(self):
        data = self.payload(weight_length_mm="不是数字", active="0", note="保留备注 & 尺寸", weight_kg="123")
        response = self.client.post("/tubes/save", data=data)
        self.assertEqual(response.status_code, 400)
        body = response.get_data(as_text=True)
        fields = FormFields(body)
        self.assertIn("新增管件", body)
        self.assertNotIn("编辑管件", body)
        self.assertIn('role="alert"', body)
        self.assertIn("计重长度必须是有限数字", body)
        for name in ("code", "spec_text", "outer_diameter_mm", "inner_diameter_mm", "weight_length_mm", "weight_kg"):
            self.assertEqual(fields.field(name)["value"], data[name])
        self.assertEqual(fields.selected("weight_mode"), ["auto"])
        self.assertNotIn("checked", fields.field("active"))
        self.assertIn("保留备注 &amp; 尺寸", body)
        self.assertEqual(self.records(), [])

    def test_invalid_edit_preserves_submission_and_existing_record(self):
        item_id = self.tubes.save(self.payload(), actor="fixture")
        before = self.tubes.get_item(item_id)
        data = self.payload(id=str(item_id), inner_diameter_mm="42", weight_length_mm="65", note="修改未丢失")
        response = self.client.post("/tubes/save", data=data)
        self.assertEqual(response.status_code, 400)
        body = response.get_data(as_text=True)
        fields = FormFields(body)
        self.assertIn("编辑管件", body)
        self.assertNotIn("新增管件", body)
        self.assertIn("外径必须大于内径", body)
        for name in ("id", "inner_diameter_mm", "weight_length_mm"):
            self.assertEqual(fields.field(name)["value"], data[name])
        self.assertIn("修改未丢失", body)
        self.assertEqual(fields.field("revision")["value"], data["revision"])
        self.assertEqual(self.tubes.get_item(item_id), before)

    def test_stale_or_unversioned_edit_keeps_the_first_save_and_preserves_submitted_fields(self):
        item_id = self.tubes.save(self.payload(), actor="fixture")
        first = self.payload(id=str(item_id), note="第一份修改")
        second = self.payload(id=str(item_id), note="第二份修改")
        self.assertEqual(first["revision"], second["revision"])
        self.assertEqual(self.client.post("/tubes/save", data=first).status_code, 302)
        current = self.tubes.get_item(item_id)
        self.assertEqual(current["note"], first["note"])
        for token in (second["revision"], None, "fake"):
            data = {**second, "revision": token}
            if token is None:
                del data["revision"]
            with self.subTest(revision=token):
                rejected = self.client.post("/tubes/save", data=data)
                self.assertEqual(rejected.status_code, 409)
                body = rejected.get_data(as_text=True)
                self.assertIn("重新打开", body)
                self.assertIn("第二份修改", body)
                self.assertIn(f'/tubes/{item_id}/edit', body)
                self.assertNotIn("保存管件", body)
                self.assertEqual(self.tubes.get_item(item_id), current)
        refreshed = self.payload(id=str(item_id), note="核对后修改")
        self.assertEqual(self.client.post("/tubes/save", data=refreshed).status_code, 302)

    def test_both_sides_of_borrowing_relationship_invalidate_open_forms(self):
        source_id = self.tubes.save(self.payload(), actor="fixture")
        stale_source = self.payload(id=str(source_id), borrowed_codes="")
        alias_code = self.code + "-ALIAS"
        alias_id = self.tubes.save(self.payload(code=alias_code, borrowed_from=self.code), actor="fixture")
        self.assertEqual(self.client.post("/tubes/save", data=stale_source).status_code, 409)
        self.assertEqual(self.tubes.get_item(alias_id)["borrowed_from"], self.code)

        detach = self.payload(id=str(source_id), borrowed_codes="")
        self.tubes.save({**self.tubes.get_item(alias_id), "note": "借用件已改"}, actor="tester")
        self.assertEqual(self.client.post("/tubes/save", data=detach).status_code, 409)
        self.assertEqual(self.tubes.get_item(alias_id)["borrowed_from"], self.code)

        alias_edit = self.payload(id=str(alias_id), code=alias_code, borrowed_from=self.code)
        self.tubes.save(self.payload(id=str(source_id), weight_length_mm="65"), actor="tester")
        self.assertEqual(self.client.post("/tubes/save", data=alias_edit).status_code, 409)
        self.assertEqual(self.tubes.get_item(alias_id)["note"], "借用件已改")

    def test_stale_source_cannot_claim_an_alias_after_detachment_or_transfer(self):
        first_id = self.tubes.save(self.payload(weight_mode="manual", weight_kg=".2"), actor="qa")
        other = self.code + "-SOURCE"
        owner_id = self.tubes.save(self.payload(code=other, weight_mode="manual", weight_kg=".4"), actor="qa")
        for index, mode in enumerate(("auto", "manual")):
            alias = f"{self.code}-ALIAS-{index}"
            alias_id = self.tubes.save(self.payload(code=alias, weight_mode=mode, weight_kg=".9"), actor="qa")
            owner = self.tubes.get_item(owner_id)
            self.tubes.save(dict(owner, borrowed_codes=alias), actor="qa")
            stale = self.payload(id=str(first_id), borrowed_codes=alias)
            alias_edit = self.payload(id=str(alias_id), code=alias, borrowed_from=other, weight_mode=mode,
                                      weight_kg="", note="只改备注")
            self.assertEqual(self.client.post("/tubes/save", data=alias_edit).status_code, 302)
            self.assertEqual(self.resolved_weight(alias), Decimal(".4"))
            self.tubes.save(dict(owner, borrowed_codes=""), actor="qa")
            self.assertEqual(self.client.post("/tubes/save", data=stale).status_code, 409)
            self.assertEqual(self.tubes.get_item(alias_id)["weight_mode"], mode)
            expected = Decimal(".9" if mode == "manual" else ".1353899503125")
            self.assertEqual(self.resolved_weight(alias), expected)
            fresh = self.payload(id=str(first_id), borrowed_codes=alias)
            self.assertEqual(self.client.post("/tubes/save", data=fresh).status_code, 302)
            old = self.payload(id=str(owner_id), code=other, borrowed_codes=alias)
            self.tubes.save(self.payload(code=f"{self.code}-THIRD-{index}", borrowed_codes=alias), actor="qa")
            self.assertEqual(self.client.post("/tubes/save", data=old).status_code, 409)

    def test_two_sources_cannot_claim_the_same_alias_from_stale_forms(self):
        alias = self.code + "-SHARED"
        second_code = self.code + "-SECOND"
        a = self.tubes.save(self.payload(), actor="fixture")
        b = self.tubes.save(self.payload(code=second_code), actor="fixture")
        first = self.payload(id=str(a), borrowed_codes=alias)
        second = self.payload(id=str(b), code=second_code, borrowed_codes=alias)
        self.assertEqual(self.client.post("/tubes/save", data=first).status_code, 302)
        self.assertEqual(self.client.post("/tubes/save", data=second).status_code, 409)
        self.assertEqual(self.tubes.get_item(a)["borrowed_codes"], alias)
        self.assertEqual(self.tubes.get_item(b)["borrowed_codes"], "")
        independent = {**second, "borrowed_codes": self.code + "-OTHER", "note": "其他借用"}
        self.assertEqual(self.client.post("/tubes/save", data=independent).status_code, 302)
        reviewed = self.payload(id=str(b), code=second_code, borrowed_codes=alias)
        self.assertEqual(self.client.post("/tubes/save", data=reviewed).status_code, 302)
        self.assertEqual(self.tubes.get_item(a)["borrowed_codes"], "")
        self.assertEqual(self.tubes.get_item(b)["borrowed_codes"], alias)

    def test_auto_calculation_routes_still_require_login_and_tube_permission(self):
        from app.modules.admin.factory import get_admin_service

        anonymous = self.web.app.test_client()
        username = "tube-viewer-" + uuid4().hex[:8]
        with self.client.session_transaction() as session:
            actor_id = session["user_id"]
        get_admin_service().save_user({"username": username, "display_name": username,
                                      "password": "viewer-password", "role": "viewer", "active": "1",
                                      "permission_overrides": {"manage_tube_items": "deny"}},
                                     actor="007", actor_user_id=actor_id)
        viewer = self.web.app.test_client()
        self.assertEqual(viewer.post("/login", data={"username": username, "password": "viewer-password"}).status_code, 302)
        for client, status in ((anonymous, 401), (viewer, 403)):
            with self.subTest(status=status):
                headers = {"Accept": "application/json"}
                self.assertEqual(client.get("/tubes/new", headers=headers).status_code, status)
                self.assertEqual(client.post("/tubes/save", data=self.payload(), headers=headers).status_code, status)
        self.assertEqual(self.records(), [])

    def test_real_csrf_rejects_missing_or_invalid_token_before_saving(self):
        token = self.csrf()
        self.web.app.config["TESTING"] = False
        for submitted in ("", "invented-token"):
            with self.subTest(token=submitted):
                rejected = self.client.post("/tubes/save", data=self.payload(csrf_token=submitted),
                                            headers={"Accept": "application/json"})
                self.assertEqual(rejected.status_code, 400)
                self.assertEqual(self.records(), [])
        saved = self.client.post("/tubes/save", data=self.payload(csrf_token=token))
        self.assertEqual(saved.status_code, 302)
        record, = self.records()
        self.assertAlmostEqual(record["weight_kg"], 0.1353899503125, places=14)

    def test_borrowed_form_save_preserves_manual_snapshot_and_auto_stays_unknown(self):
        source_id = self.tubes.save(self.payload(), actor="fixture")
        for mode in ("manual", "auto"):
            alias = self.code + "-" + mode.upper()
            alias_id = self.tubes.save(self.payload(code=alias, borrowed_from=self.code,
                                       weight_mode=mode, weight_kg="0.123456789123"), actor="fixture")
            expected = 0.123456789123 if mode == "manual" else None
            for submitted in ("", "999"):
                with self.subTest(mode=mode, submitted=submitted):
                    response = self.client.post("/tubes/save", data=self.payload(
                        id=str(alias_id), code=alias, borrowed_from=self.code, weight_mode=mode,
                        weight_kg=submitted, note="只更新备注"))
                    self.assertEqual(response.status_code, 302)
                    saved = self.tubes.get_item(alias_id)
                    self.assertEqual(saved["weight_kg"], expected)
                    self.assertEqual(saved["note"], "只更新备注")
                    self.assertEqual(self.resolved_weight(alias), Decimal("0.1353899503125"))

        source = self.tubes.get_item(source_id)
        self.tubes.save({**source, "borrowed_codes": ""}, actor="fixture")
        self.assertEqual(self.resolved_weight(self.code + "-MANUAL"), Decimal("0.123456789123"))
        self.assertEqual(self.resolved_weight(self.code + "-AUTO"), Decimal("0.1353899503125"))

    def test_borrowed_cost_lookup_refreshes_source_but_keeps_saved_cost_snapshot(self):
        from app.modules.tubes.cost_service import TubeCostService

        alias = self.code + "-ALIAS"
        source_id = self.tubes.save(self.payload(borrowed_codes=alias), actor="fixture")
        prices = TubeCostService(self.tubes.unit_of_work_factory)
        prices.save(source_id, {**prices.get(source_id), "material_attribute": "委外加工",
                               "raw_price": "6", "processing_fee": "0.12"}, actor="fixture")

        def unit_quote():
            response = self.client.get("/costs/references/lookup", query_string={"q": alias})
            self.assertEqual(response.status_code, 200)
            row, = response.get_json()["candidates"]
            self.assertEqual((row["code"], row["cost_source"]["kind"]), (alias, "tube"))
            self.assertNotIn("weight_source", row)
            return row

        candidate = unit_quote()
        self.assertEqual(self.tubes.bom_detail(alias)["source_code"], self.code)
        self.assertEqual(self.resolved_weight(alias), Decimal("0.1353899503125"))
        self.assertEqual(candidate["unit_price"], "0.932339701875")
        draft = {"code": self.code + "-COST", "kind": "arm", "name": "管件成本快照",
                 "items": [{"category": "焊接组件", "product_code": alias, "mode": "unit", "quantity": "2",
                            "picked_price_fraction": candidate.get("unit_price_fraction"),
                            **{key: candidate[key] for key in ("name", "supplier", "unit_price", "cost_source")}}]}
        headers = {"Accept": "application/json", "X-CSRF-Token": self.csrf()}
        created = self.client.post("/costs/new", json=draft, headers=headers)
        self.assertEqual(created.status_code, 201, created.get_json())
        record = created.get_json()["record"]
        prior = record["items"][0]
        self.assertEqual(prior["line_total"], "1.86467940375")
        self.assertIsNone(prior["weight_source"])

        changed = self.client.post("/tubes/save", data=self.payload(id=str(source_id), weight_length_mm="50"))
        self.assertEqual(changed.status_code, 302)
        self.assertEqual(self.resolved_weight(alias), Decimal("0.1611064771875"))
        latest = unit_quote()
        self.assertEqual(latest["cost_source"], candidate["cost_source"])
        self.assertEqual(latest["unit_price"], "1.086638863125")
        self.assertEqual(self.client.post("/costs/preview", json=draft, headers=headers).status_code, 409)
        retained = self.client.post(created.get_json()["url"], json={"version": record["version"], "remark": "来源已改长"},
                                    headers=headers)
        self.assertEqual(retained.status_code, 200, retained.get_json())
        self.assertEqual(retained.get_json()["record"]["items"][0], prior)

        # Clearing a required source dimension must not resurrect the alias's old stored weight or price.
        missing = self.client.post("/tubes/save", data=self.payload(id=str(source_id), weight_length_mm=""))
        self.assertEqual(missing.status_code, 302)
        self.assertIsNone(self.resolved_weight(alias))
        self.assertEqual(unit_quote()["unit_price"], "")
        self.assertEqual(self.client.post("/costs/preview", json=draft, headers=headers).status_code, 409)
