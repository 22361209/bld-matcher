from decimal import Decimal
import re
from unittest.mock import patch
from uuid import uuid4

from tests.web_app_test_base import WebAppTestBase


PARTS = "/costs/parts"
CATEGORIES = PARTS + "/categories"
SUPPLIERS = PARTS + "/suppliers"
JSON = {"Accept": "application/json"}


class CostingPartsWebTest(WebAppTestBase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        fixture = cls()
        fixture.login()
        cls.supplier_ids = {}
        for name in ("甲厂", "乙厂"):
            response = cls.client.post(SUPPLIERS, json={"name": name}, headers=JSON)
            fixture.assertEqual(response.status_code, 201, response.get_json())
            cls.supplier_ids[name] = response.get_json()["supplier"]["id"]

    def setUp(self):
        self.client = self.web.app.test_client()
        self.login()
        self.code = "BOLT-" + uuid4().hex[:10].upper()
        self.part = {"code": self.code, "name": "六角螺栓", "spec": "M8×25", "material": "8.8级",
                     "finish": "镀白锌", "weight_g": "12.5"}

    def quote(self, supplier="甲厂", price="0.25", date="2025-03-01"):
        return {"supplier_id": self.supplier_ids[supplier], "unit_price": price, "effective_date": date}

    def save(self, prior=None, **changes):
        data = dict(self.part)
        if prior:
            data.update({k: prior[k] for k in (*self.part, "id", "version", "supplier_id")})
        response = self.client.post(PARTS, json={**data, **changes}, headers=JSON)
        self.assertEqual(response.status_code, 200 if prior else 201, response.get_json())
        return response.get_json()["part"]

    def lookup(self, query):
        response = self.client.get(PARTS + "/lookup", query_string={"q": query}, headers=JSON)
        self.assertEqual(response.status_code, 200)
        return response.get_json()["candidates"]

    def test_supplier_edits_protect_unique_titles_and_versions(self):
        data = {"name": "乐清ABC电子有限公司", "contact": "陈工", "phone": "0577-12345678", "email": "a@example.com"}
        for invalid in ({"name": ""}, {"email": "未填写域名@"}):
            self.assertEqual(self.client.post(SUPPLIERS, json={**data, **invalid}, headers=JSON).status_code, 422)
        created = self.client.post(SUPPLIERS, json=data, headers=JSON)
        self.assertEqual(created.status_code, 201, created.get_json())
        supplier = created.get_json()["supplier"]
        self.assertEqual({key: supplier[key] for key in data}, data)
        duplicate = self.client.post(SUPPLIERS, json={"name": "乐 清Ａｂ-ｃ电子有限公司"}, headers=JSON)
        self.assertEqual(duplicate.status_code, 409)
        self.assertNotIn("similar", duplicate.get_json())
        duplicate_edit = self.client.post(SUPPLIERS, json={**supplier, "name": "甲－厂"}, headers=JSON)
        self.assertEqual(duplicate_edit.status_code, 409)
        change = {"name": "乐清ABC电子厂", "email": "new@example.com"}
        edited = self.client.post(SUPPLIERS, json={**supplier, **change}, headers=JSON)
        self.assertEqual(edited.status_code, 200)
        updated = edited.get_json()["supplier"]
        self.assertEqual(updated, {**supplier, **change, "version": supplier["version"] + 1})
        self.assertEqual(self.client.post(SUPPLIERS, json=supplier, headers=JSON).status_code, 409)
        self.assertIn(updated, self.client.get(SUPPLIERS, headers=JSON).get_json()["suppliers"])

    def test_contact_updates_keep_the_same_quotation_identity_and_private_fields(self):
        name = "远航五金"
        company = self.client.post(SUPPLIERS, json={"name": name}, headers=JSON).get_json()["supplier"]
        price = {**self.quote(), "supplier_id": company["id"]}
        part = self.save(price=price)
        edited = self.client.post(SUPPLIERS, json={**company, "contact": "李工", "phone": "0576-12345678",
                                                   "email": "example@example.com"}, headers=JSON)
        self.assertEqual(edited.status_code, 200)
        self.assertEqual(self.client.get(f"{PARTS}/{part['id']}", headers=JSON).get_json()["part"], part)
        self.assertEqual(self.lookup(self.code)[0]["supplier"], name)
        for key in ("contact", "phone", "email"):
            self.assertNotIn(key, part)
            self.assertNotIn(key, part["prices"][0])
            self.assertNotIn(key, self.lookup(self.code)[0])
        again = self.save(part, price={**price, "unit_price": "0.27"})
        self.assertEqual([(p["supplier_id"], p["current"]) for p in again["prices"]],
                         [(company["id"], True), (company["id"], False)])
        for wrong in ({"supplier": "李工"}, {"supplier_id": company["id"], "supplier": "甲厂"},
                      {"supplier_id": False}, {"supplier_id": 2**64}):
            rejected = self.client.post(PARTS, json={**self.part, "price": {"unit_price": "1", **wrong}}, headers=JSON)
            self.assertEqual(rejected.status_code, 422)

    def test_supplier_creation_rolls_back_on_audit_failure(self):
        with patch("app.modules.costing.parts_repository.log_event", side_effect=RuntimeError("audit failed")):
            with self.assertLogs("app.modules.costing.web_support", level="ERROR"):
                response = self.client.post(SUPPLIERS, json={"name": "不会登记的单位"}, headers=JSON)
        self.assertEqual(response.status_code, 500)
        rows = self.client.get(SUPPLIERS, headers=JSON).get_json()["suppliers"]
        self.assertNotIn("不会登记的单位", [row["name"] for row in rows])

    def test_similar_titles_need_confirmation_even_when_contacts_match(self):
        first = {"name": "玉环兴华机械有限公司", "contact": "陈工"}
        second = {"name": "玉环兴华机械厂", "contact": "陈工"}
        created = self.client.post(SUPPLIERS, json=first, headers=JSON)
        self.assertEqual(created.status_code, 201)
        conflict = self.client.post(SUPPLIERS, json=second, headers=JSON)
        self.assertEqual(conflict.status_code, 409)
        similar = conflict.get_json()["similar"]
        self.assertIn(first["name"], similar)
        stale = self.client.post(SUPPLIERS, json={**second, "confirmed_similar": ["甲厂"]}, headers=JSON)
        self.assertEqual(stale.status_code, 409)
        confirmed = self.client.post(SUPPLIERS, json={**second, "confirmed_similar": similar}, headers=JSON)
        self.assertEqual(confirmed.status_code, 201)
        self.assertNotEqual(confirmed.get_json()["supplier"]["id"], created.get_json()["supplier"]["id"])

    def test_renaming_a_not_yet_quoted_supplier_cannot_silently_change_a_pending_quote(self):
        company = self.client.post(SUPPLIERS, json={"name": "新源紧固件厂"}, headers=JSON).get_json()["supplier"]
        unquoted = self.save()
        pending = {"supplier_id": company["id"], "supplier": company["name"], "unit_price": "0.35"}
        updated = self.client.post(SUPPLIERS, json={**company, "name": "海岸五金厂"}, headers=JSON)
        self.assertEqual(updated.status_code, 200)
        response = self.client.post(PARTS, json={"id": unquoted["id"], "version": unquoted["version"],
                                                 "price": pending}, headers=JSON)
        self.assertEqual(response.status_code, 422)
        self.assertEqual(response.get_json()["field"], "price_supplier")
        self.assertEqual(self.client.get(f"{PARTS}/{unquoted['id']}", headers=JSON).get_json()["part"], unquoted)
        fresh = self.save(unquoted, price={**pending, "supplier": "海岸五金厂"})
        self.assertEqual(fresh["prices"][0]["quoted_supplier"], "海岸五金厂")

    def test_supplier_selection_requires_registration_and_legacy_names_match_exactly(self):
        fields = {"unit_price": "0.25", "effective_date": "2025-03-01"}
        for identity in ({"supplier": "未登记厂"}, {"supplier": "甲－厂"}, {"supplier_id": 9999999}):
            invalid = self.client.post(PARTS, json={**self.part, "price": {**fields, **identity}}, headers=JSON)
            self.assertEqual(invalid.status_code, 422, identity)
        part = self.save(supplier="甲厂", price={**fields, "supplier": "甲厂"})
        self.assertEqual(part["supplier_id"], self.supplier_ids["甲厂"])
        self.assertEqual(part["prices"][0]["supplier_id"], part["supplier_id"])
        for identity in ({"supplier": "未登记厂"}, {"supplier_id": self.supplier_ids["乙厂"]}):
            edit = {"id": part["id"], "version": part["version"], **identity}
            self.assertEqual(self.client.post(PARTS, json=edit, headers=JSON).status_code, 422)
        self.assertEqual(self.client.get(f"{PARTS}/{part['id']}", headers=JSON).get_json()["part"], part)

    def test_current_price_per_supplier_and_historical_weight_survive_backfill(self):
        part = self.save(price=self.quote())
        self.assertEqual((part["supplier"], Decimal(part["kg_price"])), ("甲厂", 20))
        part = self.save(part, price=self.quote("乙厂", "0.15"))
        self.assertEqual((part["supplier"], Decimal(part["unit_price"])), ("甲厂", Decimal("0.25")))
        part = self.save(part, weight_g="15", price=self.quote(price="0.33"))
        part = self.save(part, price=self.quote(price="0.18", date="2024-10-01"))
        detail = self.client.get(f"{PARTS}/{part['id']}", headers=JSON).get_json()["part"]
        self.assertEqual((Decimal(detail["unit_price"]), Decimal(detail["kg_price"])), (Decimal("0.33"), 22))
        self.assertEqual([(p["supplier"], Decimal(p["unit_price"]), p["current"]) for p in detail["prices"]],
                         [("甲厂", Decimal("0.33"), True), ("乙厂", Decimal("0.15"), True),
                          ("甲厂", Decimal("0.25"), False), ("甲厂", Decimal("0.18"), False)])
        original = detail["prices"][2]
        self.assertEqual((Decimal(original["weight_g"]), Decimal(original["kg_price"])), (Decimal("12.5"), 20))
        for row in detail["prices"]:
            self.assertEqual(row["supplier_id"], self.supplier_ids[row["supplier"]])
        switched = self.save(part, supplier_id=self.supplier_ids["乙厂"])
        self.assertEqual(switched["supplier_id"], self.supplier_ids["乙厂"])
        selected, = self.lookup(self.code.lower())
        self.assertEqual((selected["supplier"], Decimal(selected["unit_price"])), ("乙厂", Decimal("0.15")))
        self.assertNotIn("prices", selected)

    def test_cost_sheet_keeps_adopted_quote_and_uncoded_estimate_after_supplier_change(self):
        part = self.save(price=self.quote(), name="球座" + self.code)
        match, = self.lookup(part["name"])
        lines = [
            {"mode": "unit", "category": "球头组件", "name": match["name"], "product_code": match["code"], "quantity": "2",
             "supplier": match["supplier"], "unit_price": match["unit_price"]},
            {"mode": "unit", "category": "球头组件", "name": "暂估防尘罩", "product_code": "", "quantity": "1", "unit_price": "1.2"},
        ]
        response = self.client.post("/costs/new", json={"code": "K-" + self.code, "items": lines}, headers=JSON)
        self.assertEqual(response.status_code, 201, response.get_json())
        created = response.get_json()["record"]
        self.save(part, price=self.quote("乙厂", "0.32"), supplier_id=self.supplier_ids["乙厂"])
        saved = self.client.get(response.get_json()["url"], headers=JSON).get_json()["record"]
        self.assertEqual((saved["version"], saved["calculated_cost"]), (created["version"], "1.7"))
        self.assertEqual((saved["items"][0]["supplier"], saved["items"][0]["unit_price"]), ("甲厂", "0.25"))
        self.assertEqual(saved["items"][1]["product_code"], "")
        self.assertEqual(self.lookup("暂估防尘罩"), [])

    def test_price_rounding_missing_weight_and_failed_audit(self):
        part = self.save(weight_g="", price=self.quote(price="0.01"))
        self.assertEqual(part["kg_price"], "")
        updated = self.save(part, weight_g="64")
        self.assertEqual(updated["kg_price"], "0.1563")
        self.assertEqual(updated["prices"][0]["kg_price"], "")
        with patch("app.modules.costing.parts_repository.log_event", side_effect=RuntimeError("audit failure")):
            with self.assertLogs("app.modules.costing.web_support", level="ERROR"):
                failed = self.client.post(PARTS, json={
                    "id": updated["id"], "version": updated["version"], "weight_g": "12",
                    "supplier_id": self.supplier_ids["乙厂"], "price": self.quote("乙厂", "0.20"),
                }, headers=JSON)
        self.assertEqual(failed.status_code, 500)
        self.assertNotIn("audit failure", failed.get_data(as_text=True))
        self.assertEqual(self.client.get(f"{PARTS}/{updated['id']}", headers=JSON).get_json()["part"], updated)

    def test_suggest_category_from_name_without_requiring_it_for_unrecognized_parts(self):
        groups = {"紧固件": ("六角螺栓", "卡簧", "卡环", "挡圈", "螺母", "铆钉"),
                  "橡胶件": ("大衬套", "小衬套", "胶垫", "防尘罩"), "塑料件": ("塑料保护套",),
                  "球销": ("球销", "球肖"), "球壳": ("球壳",), "": ("试制样件",)}
        for group, (category, names) in enumerate(groups.items()):
            for index, name in enumerate(names):
                with self.subTest(name=name):
                    part = self.save(code=f"{self.code}-{group}-{index}", name=name)
                    self.assertEqual(part["category"], category)

    def test_only_registered_categories_are_selectable_and_reclassification_keeps_prices(self):
        custom = "压装件"
        invalid = self.client.post(PARTS, json={**self.part, "category": custom}, headers=JSON)
        self.assertEqual(invalid.status_code, 422)
        part = self.save(price=self.quote(), category="")
        self.assertEqual(part["category"], "")
        created = self.client.post(CATEGORIES, json={"name": custom}, headers=JSON)
        self.assertEqual(created.status_code, 201)
        self.assertEqual(created.get_json()["category"], custom)
        updated = self.save(part, category=custom)
        self.assertEqual((updated["category"], updated["prices"]), (custom, part["prices"]))
        self.assertEqual(self.save(updated, name="新六角螺栓")["category"], custom)
        self.assertEqual(self.lookup(self.code)[0]["category"], custom)
        self.save(code=self.code + "-B")
        for query in ({"q": custom}, {"q": self.code, "cf_category": custom}):
            rows = self.client.get(PARTS, headers=JSON, query_string=query).get_json()["result"]["records"]
            self.assertEqual([(r["code"], r["category"]) for r in rows], [(self.code, custom)])
        page = self.client.get(PARTS, query_string={"q": self.code}).get_data(as_text=True)
        self.assertIn(f'<td data-col="category">{custom}</td>', page)
        self.assertIn('<input name="category"', page)
        self.assertIn('aria-controls="costing-part-categories"', page)
        self.assertIn('id="costing-part-categories" role="listbox"', page)
        self.assertIn(custom, self.client.get(PARTS, headers=JSON).get_json()["result"]["categories"])
        self.assertIn('data-category-manage', page)
        self.assertIn('卡簧、卡环、挡圈', page)

    def test_category_creation_rejects_equivalent_names_and_requires_similar_name_confirmation(self):
        def create(name, **options):
            return self.client.post(CATEGORIES, json={"name": name, **options}, headers=JSON)

        for invalid in ("", "未分类", "＿", "过长" * 21, "多行\n文字", 5):
            self.assertEqual(create(invalid).status_code, 422)
        for duplicate in (" 紧 固件类 ", "紧　固－件", "橡胶类", "塑料类别", "球肖", "球肖类"):
            response = create(duplicate, confirmed_similar=["紧固件"])
            self.assertEqual(response.status_code, 409)
            self.assertNotIn("similar", response.get_json())
        self.assertEqual(create("卡簧").get_json()["similar"], ["紧固件"])
        self.assertEqual(create("连接件").status_code, 201)
        conflict = create("连接件A")
        self.assertEqual(conflict.status_code, 409)
        similar = conflict.get_json()["similar"]
        self.assertIn("连接件", similar)
        self.assertEqual(create("连接件A", confirmed_similar=["球壳"]).status_code, 409)
        self.assertEqual(create("连接件A", confirmed_similar=similar).status_code, 201)
        self.assertEqual(create("连接件 ａ 类别", confirmed_similar=similar).status_code, 409)
        changed = create("连接件B", confirmed_similar=similar)
        self.assertEqual(changed.status_code, 409)
        self.assertIn("连接件A", changed.get_json()["similar"])

    def test_list_combines_search_column_filter_and_numeric_sort(self):
        self.save(code=self.code + "-A", price=self.quote(price="0.1"))
        self.save(code=self.code + "-B", price=self.quote())
        self.save(code=self.code + "-C", price=self.quote(price="0.5"), material="10.9级")
        plain = self.save(code=self.code + "-D", weight_g="", material="10.9级")
        self.assertEqual((plain["kg_price"], plain["unit_price"], plain["prices"]), ("", "", []))
        query = {"q": self.code.lower(), "cf_material": "8.8级", "sort": "-kg_price"}
        rows = self.client.get(PARTS, headers=JSON, query_string=query).get_json()["result"]["records"]
        self.assertEqual([row["code"] for row in rows], [self.code + "-B", self.code + "-A"])
        page = self.client.get(PARTS, query_string=query).get_data(as_text=True)
        self.assertIn(self.code + "-B", page)
        self.assertIn("零件资料", page)

    def test_csrf_actor_conflicts_and_bad_values_cannot_append_price(self):
        page = self.client.get(PARTS).get_data(as_text=True)
        token = re.search(r'name="csrf_token" value="([^"]+)"', page)[1]
        payload = {**self.part, "price": self.quote(), "actor": "冒名"}
        with patch.dict(self.web.app.config, TESTING=False):
            self.assertEqual(self.client.post(PARTS, json=payload, headers=JSON).status_code, 400)
            self.assertEqual(self.client.post(CATEGORIES, json={"name": "焊接件"}, headers=JSON).status_code, 400)
            self.assertEqual(self.client.post(SUPPLIERS, json={"name": "丙厂"}, headers=JSON).status_code, 400)
            for url in (CATEGORIES, SUPPLIERS):
                denied = self.client.post(url + "/delete", json={"id": 1, "version": 1}, headers=JSON)
                self.assertEqual(denied.status_code, 400)
            response = self.client.post(PARTS, json=payload, headers={**JSON, "X-CSRF-Token": token})
        self.assertEqual(response.status_code, 201, response.get_json())
        part = response.get_json()["part"]
        self.assertEqual(part["prices"][0]["actor"], "007")
        duplicate = self.client.post(PARTS, json={**self.part, "code": self.code.lower()}, headers=JSON)
        self.assertEqual(duplicate.status_code, 409)
        edit = {**self.part, "id": part["id"], "version": part["version"], "price": self.quote()}
        for change in ({"weight_g": "0"}, {"price": self.quote(price="-1")},
                       {"price": self.quote(price="0.12345")}, {"price": self.quote(date="2999-01-01")}):
            with self.subTest(change=change):
                invalid = self.client.post(PARTS, json={**edit, **change}, headers=JSON)
                self.assertEqual(invalid.status_code, 422)
        self.save(part, finish="磷化")
        self.assertEqual(self.client.post(PARTS, json=edit, headers=JSON).status_code, 409)
        saved = self.client.get(f"{PARTS}/{part['id']}", headers=JSON).get_json()["part"]
        self.assertEqual((saved["finish"], saved["prices"]), ("磷化", part["prices"]))

    def test_independent_catalogue_and_supplier_grants(self):
        from app.modules.admin.factory import get_admin_service

        with self.client.session_transaction() as session:
            admin_id = session["user_id"]
        for grant in ["manage_cost_parts", "manage_cost_suppliers", "manage_costs"]:
            allowed = dict.fromkeys(["view_costs", "view_cost_list_full", "view_cost_details", grant], "allow")
            get_admin_service().save_user(
                {"username": grant, "display_name": grant, "password": "test-079-password",
                 "role": "viewer", "active": "1", "permission_overrides": allowed},
                actor="007", actor_user_id=admin_id,
            )
            client = self.web.app.test_client()
            client.post("/login", data={"username": grant, "password": "test-079-password"})
            page = client.get(PARTS).get_data(as_text=True)
            parts = grant == "manage_cost_parts"
            suppliers = grant == "manage_cost_suppliers"
            self.assertEqual("data-supplier-dialog" in page, suppliers)
            self.assertEqual("data-part-save" in page, parts)
            self.assertEqual(client.get(SUPPLIERS, headers=JSON).status_code, 200 if suppliers else 403)
            choices = client.get(PARTS + "/supplier-choices", headers=JSON)
            self.assertEqual(choices.status_code, 200 if parts else 403)
            if parts:
                self.assertEqual(set(choices.get_json()["suppliers"][0]), {"id", "name"})
            self.assertEqual(client.post(PARTS, json=self.part, headers=JSON).status_code, 201 if parts else 403)
            self.assertEqual(client.post(SUPPLIERS, json={"name": "单独授权零件厂"}, headers=JSON).status_code,
                             201 if suppliers else 403)

    def test_part_prices_require_details_and_writes_require_management(self):
        from app.modules.admin.factory import get_admin_service

        detail = f"{PARTS}/{self.save(price=self.quote())['id']}"
        self.assertEqual(self.web.app.test_client().get(PARTS, headers=JSON).status_code, 401)
        with self.client.session_transaction() as session:
            admin_id = session["user_id"]
        for details in (False, True):
            username = f"view-parts-{details}"
            permissions = {"view_costs": "allow", "view_cost_list_full": "allow",
                           "view_cost_details": "allow" if details else "deny"}
            get_admin_service().save_user(
                {"username": username, "display_name": username, "password": "test-viewer-password",
                 "role": "viewer", "active": "1", "permission_overrides": permissions},
                actor="007", actor_user_id=admin_id,
            )
            viewer = self.web.app.test_client()
            viewer.post("/login", data={"username": username, "password": "test-viewer-password"})
            for path in (PARTS, detail):
                self.assertEqual(viewer.get(path, headers=JSON).status_code, 200 if details else 403)
            if details:
                page = viewer.get(PARTS).get_data(as_text=True)
                self.assertNotIn("data-category-manage", page)
                self.assertNotIn("data-supplier-dialog", page)
            self.assertEqual(viewer.get(PARTS + "/lookup?q=BOLT", headers=JSON).status_code, 403)
            self.assertEqual(viewer.post(PARTS, json=self.part, headers=JSON).status_code, 403)
            self.assertEqual(viewer.post(CATEGORIES, json={"name": "定位件"}, headers=JSON).status_code, 403)
            self.assertEqual(viewer.get(SUPPLIERS, headers=JSON).status_code, 403)
            self.assertEqual(viewer.post(SUPPLIERS, json={"name": "丙厂"}, headers=JSON).status_code, 403)
            for url in (CATEGORIES, SUPPLIERS):
                denied = viewer.post(url + "/delete", json={"id": 1, "version": 1}, headers=JSON)
                self.assertEqual(denied.status_code, 403)


class CostingDirectoryMaintenanceWebTest(WebAppTestBase):
    """Use an isolated directory because renaming a preset changes future suggestions."""

    def setUp(self):
        self.client = self.web.app.test_client()
        self.login()

    def post(self, url, status, **data):
        response = self.client.post(url, json=data, headers=JSON)
        self.assertEqual(response.status_code, status, (url, response.get_json()))
        return response.get_json()

    def directory_entry(self, url, name):
        if url == CATEGORIES:
            rows = self.client.get(PARTS, headers=JSON).get_json()["result"]["category_records"]
        else:
            rows = self.client.get(SUPPLIERS, headers=JSON).get_json()["suppliers"]
        entry, = [row for row in rows if row["name"] == name]
        return entry

    def detail(self, part):
        return self.client.get(f"{PARTS}/{part['id']}", headers=JSON).get_json()["part"]

    def test_renaming_preset_updates_existing_parts_and_new_suggestions(self):
        first = self.post(PARTS, 201, code="RING-1", name="大衬套")["part"]
        original = self.directory_entry(CATEGORIES, "橡胶件")
        self.assertEqual(original["part_count"], 1)
        ref = {"id": original["id"], "version": original["version"]}
        self.post(CATEGORIES + "/delete", 409, **ref)
        self.post(CATEGORIES, 409, **ref, name="塑料件类")
        renamed = self.post(CATEGORIES, 200, **ref, name="弹性体")
        self.assertEqual(renamed["category"], "弹性体")
        current = self.directory_entry(CATEGORIES, "弹性体")
        self.assertEqual((current["id"], current["version"]), (original["id"], original["version"] + 1))
        self.post(CATEGORIES, 409, **ref, name="过期编辑")
        self.post(PARTS, 409, id=first["id"], version=first["version"], category="球销")
        updated = self.detail(first)
        self.assertEqual((updated["category"], updated["version"]), ("弹性体", first["version"] + 1))
        second = self.post(PARTS, 201, code="RING-2", name="防尘罩")["part"]
        self.assertEqual(second["category"], "弹性体")
        self.assertEqual(self.directory_entry(CATEGORIES, "弹性体")["part_count"], 2)

    def test_removed_preset_stops_suggesting_it_until_restored(self):
        original = self.directory_entry(CATEGORIES, "球壳")
        self.post(CATEGORIES + "/delete", 200, id=original["id"], version=original["version"])
        result = self.client.get(PARTS, headers=JSON).get_json()["result"]
        self.assertNotIn("球壳", result["category_rules"])
        self.assertNotIn("球壳", result["categories"])
        previous = self.post(PARTS, 201, code="SHELL-1", name="球壳")["part"]
        self.assertEqual(previous["category"], "")
        self.post(CATEGORIES, 201, name="球壳")
        self.assertIn("球壳", self.client.get(PARTS, headers=JSON).get_json()["result"]["category_rules"])
        stale = self.post(PARTS, 422, code="SHELL-2", name="球壳", category="球壳", category_id=original["id"])
        self.assertEqual(stale["field"], "category")
        current = self.directory_entry(CATEGORIES, "球壳")
        new = self.post(PARTS, 201, code="SHELL-2", name="球壳", category="球壳", category_id=current["id"])["part"]
        self.assertEqual(new["category"], "球壳")
        self.assertEqual(self.detail(previous)["category"], "")

    def test_supplier_rename_keeps_price_history_and_blocks_deletion_even_after_switch(self):
        original = self.post(SUPPLIERS, 201, name="天台五金厂")["supplier"]
        ref = {"id": original["id"], "version": original["version"]}
        price = {"supplier_id": original["id"], "unit_price": "1.2"}
        first = self.post(PARTS, 201, code="B-001", name="球座", weight_g="12", price=price)["part"]
        used = self.directory_entry(SUPPLIERS, original["name"])
        self.assertEqual((used["part_count"], used["price_count"]), (1, 1))
        self.post(SUPPLIERS + "/delete", 409, **ref)
        renamed = self.post(SUPPLIERS, 200, **ref, name="天台精工厂")["supplier"]
        updated = self.detail(first)
        self.assertEqual((updated["supplier_id"], updated["supplier"], updated["version"]),
                         (original["id"], renamed["name"], first["version"] + 1))
        self.assertEqual(updated["unit_price"], first["unit_price"])
        self.assertEqual(updated["prices"], [{**first["prices"][0], "supplier": renamed["name"],
                                              "quoted_supplier": original["name"]}])
        self.post(PARTS, 409, id=first["id"], version=first["version"], price=price)
        next_price = self.post(PARTS, 200, id=updated["id"], version=updated["version"],
                               price={**price, "unit_price": "1.5"})["part"]
        self.assertEqual([(p["quoted_supplier"], p["current"]) for p in next_price["prices"]],
                         [(renamed["name"], True), (original["name"], False)])
        other = self.post(SUPPLIERS, 201, name="临海轴承厂")["supplier"]
        self.post(PARTS, 200, id=first["id"], version=next_price["version"], supplier_id=other["id"],
                  price={"supplier_id": other["id"], "unit_price": "1.4"})
        history = self.directory_entry(SUPPLIERS, renamed["name"])
        self.assertEqual(history["price_count"], 2)
        self.post(SUPPLIERS + "/delete", 409, id=history["id"], version=history["version"])

    def test_unused_entries_require_current_versions_and_similar_rename_confirmation(self):
        for url, name, existing, proposed in (
            (CATEGORIES, "液压件", "塑料件", "塑料件A"),
            (SUPPLIERS, "新桥冲压厂", "玉环兴华机械有限公司", "玉环兴华机械厂"),
        ):
            with self.subTest(url=url):
                if url == SUPPLIERS:
                    self.post(url, 201, name=existing)
                self.post(url, 201, name=name)
                old = self.directory_entry(url, name)
                ref = {"id": old["id"], "version": old["version"]}
                similar = self.post(url, 409, **ref, name=proposed)["similar"]
                self.assertIn(existing, similar)
                self.post(url, 200, **ref, name=proposed, confirmed_similar=similar)
                current = self.directory_entry(url, proposed)
                self.assertEqual(current["part_count"], 0)
                self.post(url + "/delete", 422, id=current["id"])
                self.post(url + "/delete", 409, **ref)
                latest = {"id": current["id"], "version": current["version"]}
                removed = self.post(url + "/delete", 200, **latest)
                self.assertEqual(removed["category"] if url == CATEGORIES else removed["supplier"]["name"], proposed)
                self.post(url, 201, name=proposed, confirmed_similar=similar)
                replacement = self.directory_entry(url, proposed)
                self.assertNotEqual(replacement["id"], current["id"])
                self.post(url + "/delete", 404, **ref)
                self.post(url + "/delete", 404, **latest)
                self.assertEqual(self.directory_entry(url, proposed), replacement)
