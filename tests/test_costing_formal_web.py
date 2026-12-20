from __future__ import annotations

import json
import re
from html import unescape
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4


from tests.web_app_test_base import WebAppTestBase
from tests.costing_examples import check_sample


class CostingFormalWebTest(WebAppTestBase):
    def setUp(self):
        self.web.app.config["TESTING"] = True
        self.client = self.web.app.test_client()
        self.login()
        self.service = self.web.app.extensions["costing_service"]
        self.code = "WEB-" + uuid4().hex[:12].upper()

    def tearDown(self):
        self.web.app.config["TESTING"] = True

    def csrf(self, client=None):
        page = (client or self.client).get("/costs/new").get_data(as_text=True)
        return re.search(r'name="csrf_token" value="([^"]+)"', page).group(1)

    def payload(self, **extra):
        return {"code": self.code, "kind": "arm", "name": "合成成本",
                "items": [{"name": "材料", "category": "焊接组件", "amount": "100"}], **extra}

    def post(self, path, data, *, client=None, token=None):
        return (client or self.client).post(path, json=data, headers={
            "Accept": "application/json", "X-CSRF-Token": token or self.csrf(client),
        })

    def viewer(self, *, cost_access=False, overrides=None):
        from app.modules.admin.factory import get_admin_service

        admin = get_admin_service()
        with self.client.session_transaction() as state:
            admin_id = state["user_id"]
        username = "cost-view-" + uuid4().hex[:8]
        if overrides is None:
            overrides = dict.fromkeys(("view_costs", "view_cost_list_full", "view_cost_details"), "allow") if cost_access else {}
        admin.save_user({"username": username, "display_name": username, "password": "viewer-password",
                         "role": "viewer", "active": "1",
                         "permission_overrides": overrides},
                        actor="007", actor_user_id=admin_id)
        client = self.web.app.test_client()
        response = client.post("/login", data={"username": username, "password": "viewer-password"})
        self.assertEqual(response.status_code, 302)
        return client

    def test_formal_navigation_actions_and_shared_editor_use_main_endpoints(self):
        page = self.client.get("/costs")
        self.assertEqual(page.status_code, 200)
        body = page.get_data(as_text=True)
        navigation = re.search(r"<nav\b.*?</nav>", body, re.S).group(0)
        self.assertIn('href="/costs"', navigation)
        self.assertIn("成本核算", navigation)
        self.assertNotIn("导入核对", navigation)
        self.assertNotIn("独立试用", navigation)
        self.assertNotIn('href="/costs/import"', body)
        self.assertIn('href="/costs/new"', body)
        references = {"cartons": [{"name": "54*41*15.5", "unit_price": "8"}], "rates": [{"name": "电泳", "amount": "0"}]}
        with patch.object(self.service, "references", return_value=references):
            editor = self.client.get("/costs/new").get_data(as_text=True)
        self.assertNotIn("approved_cost", editor)
        self.assertNotIn("核定成本", editor)
        self.assertIn('明细合计 <b data-costing-total="calculated_cost">', editor)
        self.assertIn('data-preview-url="/costs/preview"', editor)
        self.assertIn('data-list-url="/costs"', editor)
        self.assertIn('form="costing-editor" data-costing-leave-save', editor)
        self.assertIn('action="/costs/new"', editor)
        self.assertIn('data-costing-identity-toggle aria-expanded="true"', editor)
        kinds = re.search(r'<select name="kind"[^>]*>(.*?)</select>', editor, re.S).group(1)
        self.assertEqual(re.findall(r'<option value="([^"]+)"( selected)?>([^<]+)</option>', kinds),
                         [("arm", " selected", "控制臂"), ("ball", "", "悬挂球头"), ("bushing", "", "衬套")])
        self.assertIn('data-costing-description>控制臂</span>', editor)
        self.assertEqual(re.findall(r'<th scope="col" data-col="([^"]+)">', editor),
                         ["row", "category", "name", "product_code", "spec", "supplier", "material_attribute",
                          "mode", "price", "usage", "total", "details"])
        options = re.search(r'data-material-attributes="([^"]+)"', editor).group(1)
        self.assertEqual(json.loads(unescape(options)), ["自制", "外购", "委外加工"])
        choices = json.loads(unescape(re.search(r'data-references="([^"]+)"', editor).group(1)))
        self.assertEqual(choices["cartons"][0]["material_attribute"], "外购")
        self.assertEqual(choices["rates"][0]["material_attribute"], "")
        template_attributes = {row["name"]: row["material_attribute"]
                               for rows in choices["templates"].values() for row in rows}
        self.assertEqual([template_attributes[name] for name in ("主板", "球座", "电泳")], ["自制", "外购", "委外加工"])
        self.assertNotIn("data-costing-add", editor)

    def test_costing_editor_has_one_save_and_back_action_in_header(self):
        record = self.service.create(self.payload(), actor="007")
        edit_url = f"/costs/{record['id']}"
        for url, action in (("/costs/new", "/costs/new"), (edit_url, edit_url),
                            (f"/costs/new?copy={record['id']}", "/costs/new")):
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertEqual(response.status_code, 200)
                body = response.get_data(as_text=True)
                form = re.search(r'<form id="costing-editor".*?</form>', body, re.S).group(0)
                self.assertIn(f'action="{action}" method="post"', form)
                self.assertEqual(form.count("data-costing-save"), 1)
                header = re.search(r'<section class="data-section costing-identity">.*?</section>', form, re.S).group(0)
                self.assertIn('type="submit" data-costing-save>保存成本</button>', header)
                self.assertIn('form="costing-editor" data-costing-leave-save', body)
                self.assertEqual(form.count("data-costing-back"), 1)
                self.assertIn('data-costing-back href="/costs">← 成本列表</a>', header)

    def test_disabled_workbook_routes_cannot_add_or_modify_costs(self):
        prior = self.service.create(self.payload(), actor="qa")
        self.assertEqual(self.client.get("/costs/import", headers={"Accept": "application/json"}).status_code, 404)
        for path in ("/costs/import/preview", "/costs/import/apply"):
            self.assertEqual(self.post(path, {"preview_token": "old"}).status_code, 404)
        self.assertEqual(self.service.get(prior["id"]), prior)
        self.assertEqual(len(self.service.revisions(prior["id"])), 1)

    def test_code_sort_and_page_jump_preserve_only_list_filters(self):
        codes = [f"{self.code}-{n:02d}" for n in range(51)]
        for code in codes:
            self.service.create(self.payload(code=code), actor="fixture")
        filters = {"q": self.code, "cf_kind": ["arm", "ball"], "cf_status": "ready"}
        old = {"stage": "weld", "inner": "0", "outer": "0", "freight": "1", "ecoat": "1"}
        ascending = self.client.get("/costs", query_string={**filters, **old, "page": 2}).get_data(as_text=True)
        footer = re.search(r'<footer class="data-grid-footer">.*?</footer>', ascending, re.S)[0]
        self.assertNotIn("单位：", footer)
        self.assertNotIn("最低含税售价", footer)
        self.assertIn('aria-label="型号成本分页"', footer)
        self.assertIn('<strong>51–51</strong><span> / 51</span>', footer)
        jump = re.search(r'<form\b[^>]*data-grid-page-jump[^>]*>.*?</form>', ascending, re.S)[0]
        self.assertEqual(re.findall(r'name="cf_kind" value="([^"]+)"', jump), ["arm", "ball"])
        for key in old:
            self.assertNotIn(f'name="{key}"', ascending)

        def control(html, direction):
            self.assertNotIn('<select name="sort"', html)
            header = re.search(r'<th scope="col" data-col="code"[^>]*aria-sort="'+direction+r'"[^>]*>(.*?)</th>', html, re.S)[1]
            self.assertIn("data-column-filter-trigger", header)
            return unescape(re.search(r'<a class="data-grid-sort-trigger" href="([^"]+)"', header)[1])
        def visible_codes(html):
            return re.findall(r'<td data-col="code">.*?<strong>(.*?)</strong>', html)
        self.assertEqual(visible_codes(ascending), codes[-1:])
        url = control(ascending, "ascending")
        args = parse_qs(urlsplit(url).query)
        self.assertEqual(args, {**{k: v if isinstance(v, list) else [v] for k, v in filters.items()},
                                "page": ["1"], "sort": ["code_desc"]})
        descending = self.client.get(url).get_data(as_text=True)
        self.assertEqual(visible_codes(descending), list(reversed(codes))[:50])
        self.assertEqual(parse_qs(urlsplit(control(descending, "descending")).query)["sort"], ["code"])

    def test_four_place_display_preserves_saved_precision_and_cent_price_rule(self):
        record = self.service.create(self.payload(
            scrap_credit_override="0.02675305",
            items=[{"category": "焊接组件", "name": "精密重量", "mode": "weight", "unit_price": "3.4567", "weight": "0.12345678"}],
        ), actor="fixture")
        detail = self.client.get(f'/costs/{record["id"]}').get_data(as_text=True)
        self.assertIn('value="0.0268" data-exact-decimal="0.02675305"', detail)
        listing = self.client.get("/costs", query_string={"q": self.code}).get_data(as_text=True)
        self.assertIn('data-col="net" class="costing-number">0.4000</td>', listing)
        self.assertIn('data-col="minimum_price" class="costing-number">0.5600</td>', listing)
        renamed = self.post(f'/costs/{record["id"]}', {"version": record["version"], "name": "仅改名称"})
        self.assertEqual(renamed.status_code, 200)
        saved = self.service.get(record["id"])
        self.assertEqual(saved["scrap_credit_override"], "0.02675305")
        self.assertEqual(saved["net_cost"], "0.400000001426")
        self.assertEqual(saved["items"][0]["weight"], "0.12345678")
        self.assertEqual(saved["minimum_tax_price"], "0.56")

    def test_list_uses_all_details_even_with_obsolete_options(self):
        raw = self.payload(items=[
            {"category": category, "name": name, "amount": amount}
            for category, name, amount in (("焊接组件", "主板", "10"), ("本体表面处理", "电泳", "2"),
                                           ("内包装", "内袋", "1"), ("外包装", "纸箱", "3"), ("成品运费", "运费", "4"))
        ])
        self.service.create(raw, actor="fixture")
        headers = {"Accept": "application/json"}
        for options in ({}, {"stage": "finished", "freight": "0"},
                        {"stage": "weld", "ecoat": "0", "inner": "0", "outer": "0", "freight": "0"},
                        {"stage": "without_ball"}, {"stage": "without_bushing"},
                        {"stage": ["invalid", "weld"]}):
            with self.subTest(options=options):
                query = {"q": self.code, **options}
                html = self.client.get("/costs", query_string=query).get_data(as_text=True)
                self.assertIn('data-col="minimum_price" class="costing-number">27.5000</td>', html)
                for marker in ('data-col="quote"', "组合含税价", "data-quote-controls", 'name="stage"'):
                    self.assertNotIn(marker, html)
                result = self.client.get("/costs", query_string=query, headers=headers).get_json()["result"]
                self.assertNotIn("quotes", result)
                row, = result["records"]
                self.assertEqual((row["net_cost"], row["minimum_tax_price"]), ("20", "27.5"))

    def test_rebuilt_local_ledger_rejects_stale_editor_even_at_the_same_record_version(self):
        original = self.service.create(self.payload(), actor="007")
        path = "/costs/" + original["id"]
        new = self.payload(code=self.code + "-NEW")
        edit = dict(id=original["id"], version=1, remark="编辑")
        with patch("app.modules.costing.local_cutover.local_deployment", return_value=True):
            def schema(url):
                html = self.client.get(url).get_data(as_text=True)
                return re.search(r'data-editor-schema="([^"]+)"', html)[1]

            current = schema(path)
            self.assertEqual(current, schema("/costs/new"))
            self.assertEqual(current, schema("/costs/new?copy=" + original["id"]))
            for url, body in (("/costs/preview", edit), ("/costs/preview", new), (path, edit), ("/costs/new", new)):
                for stale in ({}, {"editor_schema": "old"}, {"editor_schema": True}):
                    with self.subTest(url=url, fields=stale):
                        response = self.post(url, {**body, **stale})
                        self.assertEqual(response.status_code, 409)
                        self.assertIn("刷新", response.get_json()["error"])
            self.assertEqual(self.service.get(original["id"]), original)
            self.assertEqual(self.service.list(q=new["code"])["total"], 0)
            for url, body, status in (("/costs/preview", edit, 200), (path, edit, 200), ("/costs/new", new, 201)):
                response = self.post(url, {**body, "editor_schema": current})
                self.assertEqual(response.status_code, status, response.get_json())
                self.assertNotIn("editor_schema", response.get_json()["record"])
        self.assertEqual(self.post("/costs/preview", new).status_code, 200)

    def test_legacy_credit_and_ambiguous_identity_are_rejected_without_a_revision(self):
        original = self.service.create(self.payload(), actor="007")
        url = f"/costs/{original['id']}"
        line = original["items"][0]
        for fields in ({"approved_cost": "0"}, {"approved_cost": "80"}, {"copy_credit": "obsolete"}, {"scrap_credit": "4"}, {"theoretical_scrap": "1"},
                       {"items": [dict(line, part_code="B")]}, {"items": [dict(line, quote_role="freight")]}):
            with self.subTest(fields=fields):
                body = {"version": 1, "id": original["id"], **fields}
                self.assertEqual(self.post("/costs/preview", body).status_code, 409)
                self.assertEqual(self.post(url, body).status_code, 409)
                self.assertEqual(self.service.get(original["id"]), original)
        self.assertEqual(len(self.service.revisions(original["id"])), 1)

    def test_price_only_and_full_list_roles_cannot_infer_or_open_restricted_costs(self):
        record = self.service.create(self.payload(scrap_credit_override="7.123456", suggested_tax_price_override="151",
                                                  items=[{"category": "衬套组件", "name": "内部专用衬套", "amount": "99.54321"}]), actor="007")
        headers = {"Accept": "application/json"}
        for full in (False, True):
            with self.subTest(full_list=full):
                overrides = {"view_costs": "allow", "manage_costs": "allow"}
                if full:
                    overrides["view_cost_list_full"] = "allow"
                client = self.viewer(overrides=overrides)
                url = "/costs?q=" + self.code
                html = client.get(url).get_data(as_text=True)
                self.assertIn(self.code, html)
                self.assertNotIn('class="data-grid-context"', html)
                self.assertNotIn("quote-scenarios", html)
                self.assertNotIn("导入核对", html)
                compared = client.get(url + "&stage=finished")
                self.assertEqual(compared.status_code, 200)
                public_html = compared.get_data(as_text=True)
                self.assertNotIn("组合含税价", public_html)
                self.assertIn("151.00", public_html)
                public = client.get(url + "&stage=finished", headers=headers).get_json()["result"]
                self.assertNotIn("quotes", public)
                for secret in ("内部专用衬套", "99.54321", "7.123456", "计入明细"):
                    self.assertNotIn(secret, public_html)
                self.assertIn('href="/costs/rules"', html)
                self.assertNotIn(f'href="/costs/{record["id"]}"', html)
                self.assertNotIn('href="/costs/new"', html)
                self.assertNotIn('内部专用衬套', html)
                self.assertEqual("7.1235" in html, full)
                self.assertEqual("92.4198" in html, full)
                self.assertNotIn("7.123456", html)
                self.assertEqual('data-col="net"' in html, full)
                self.assertEqual('data-filter-key="cf_scrap"' in html, full)
                self.assertNotIn("cf_approved", html)
                self.assertNotIn("核定成本", html)
                self.assertNotIn('<select name="status"', html)
                result = client.get(url, headers=headers).get_json()["result"]
                self.assertEqual(public, result)
                row, = result["records"]
                self.assertEqual(row["minimum_tax_price"], record["minimum_tax_price"])
                self.assertEqual(row["suggested_tax_price"], "151")
                fields = {"code", "kind", "name", "brand", "models", "minimum_tax_price", "suggested_tax_price"}
                if full:
                    fields.update(("status", "calculated_cost", "net_cost", "scrap_credit"))
                self.assertEqual(set(row), fields)
                self.assertEqual(client.get(url + "&cf_approved=987654321", headers=headers).get_json()["result"]["records"], [row])
                for query in ("&cf_scrap=987654321", "&status=draft", "&cf_status=draft"):
                    filtered = client.get(url + query, headers=headers).get_json()["result"]["records"]
                    self.assertEqual(filtered, [] if full else [row])
                for path in (f"/costs/{record['id']}", f"/costs/new?copy={record['id']}", "/costs/weight-lookup?code=X",
                             "/costs/transfer/export"):
                    self.assertEqual(client.get(path, headers=headers).status_code, 403, path)
                for path in (f"/costs/{record['id']}", "/costs/preview", "/costs/new"):
                    self.assertEqual(client.post(path, json={"version": 1}, headers=headers).status_code, 403, path)
                self.assertEqual(client.get("/costs/rules").status_code, 200)

    def test_formal_login_permissions_and_read_only_costs(self):
        anon = self.web.app.test_client()
        self.assertEqual(anon.get("/costs", headers={"Accept": "application/json"}).status_code, 401)
        self.assertIn("/login", anon.get("/costs").location)
        record = self.service.create(self.payload(), actor="007")
        denied = self.viewer()
        self.assertEqual(denied.get("/costs", headers={"Accept": "application/json"}).status_code, 403)
        self.assertNotIn('href="/costs"', denied.get("/products").get_data(as_text=True))
        viewer = self.viewer(cost_access=True)
        body = viewer.get(f"/costs/{record['id']}").get_data(as_text=True)
        self.assertIn("readonly", body)
        self.assertNotIn("保存成本", body)
        self.assertNotIn("approved_cost", body)
        self.assertNotIn("data-costing-leave-dialog", body)
        self.assertIn('data-costing-identity-toggle aria-expanded="false"', body)
        self.assertIn('data-costing-description>控制臂</span>', body)
        self.assertIn('<th scope="col" data-col="details">', body)
        self.assertNotIn('<th scope="col" data-col="actions">', body)
        self.assertEqual(viewer.get("/costs/weight-lookup?code=QA", headers={"Accept": "application/json"}).status_code, 403)
        self.assertEqual(viewer.post("/costs/new", json=self.payload(),
                                     headers={"Accept": "application/json"}).status_code, 403)

    def test_stamping_only_weight_lookup_stale_selection_and_borrowed_tube_unit_cost(self):
        from app.modules.materials.factory import get_material_service
        from app.modules.tubes.cost_service import TubeCostService
        from app.modules.tubes.factory import get_tube_service

        alias = self.code + "-T"
        fixture = {"code": self.code, "tube_type": "普通管", "spec_text": "18×2×50",
                   "weight_kg": "0.1052", "borrowed_codes": alias}
        tubes = get_tube_service()
        source_id = tubes.save(fixture, actor="qa")
        prices = TubeCostService(tubes.unit_of_work_factory)
        prices.save(source_id, {**prices.get(source_id), "material_attribute": "外购", "purchase_price": "6"}, actor="qa")
        materials = get_material_service()
        plate = {"model": self.code, "code": self.code, "part": "副板", "spec_text": "2.5×357×1260",
                 "pieces": "4", "net_weight": "0.95"}
        plate_id = materials.save_item(plate, actor="qa")

        def lookup(code, kind=""):
            return self.client.get("/costs/weight-lookup", query_string={"code": code, "kind": kind}).get_json()["candidates"]

        self.assertEqual(lookup(self.code[:-1]), [])
        self.assertEqual([match["kind"] for match in lookup(self.code)], ["stamping"])
        self.assertEqual(lookup(alias.lower()), [])
        self.assertEqual(self.client.get("/costs/weight-lookup", query_string={"code": alias, "kind": "tube"},
                                         headers={"Accept": "application/json"}).status_code, 422)
        stamp, = lookup(self.code.lower(), "stamping")
        self.assertEqual((stamp["gross_weight"], stamp["scrap_weight"]), ("2.206929375", "1.256929375"))
        tube, = self.service.lookup_prices(alias)
        self.assertEqual((tube["cost_source"]["kind"], tube["unit_price"]), ("tube", "6"))
        rows = [{"name": "副板", "category": "焊接组件", "product_code": self.code, "mode": "weight", "unit_price": "4",
                 "weight_choice": stamp["token"]},
                {"name": tube["name"], "supplier": tube["supplier"], "category": "焊接组件",
                 "product_code": alias, "mode": "unit", "quantity": "2",
                 "picked_price_fraction": tube.get("unit_price_fraction"),
                 "unit_price": tube["unit_price"], "cost_source": tube["cost_source"]}]
        draft = self.payload(items=rows)
        csrf = self.csrf()
        created = self.post("/costs/new", draft, token=csrf)
        self.assertEqual(created.status_code, 201, created.get_json())
        record = created.get_json()["record"]
        self.assertEqual((record["scrap_known_weight"], record["scrap_credit"]), ("1.256929375", "1.51385875"))
        self.assertEqual(record["items"][1]["line_total"], "12")
        self.assertIsNone(record["items"][1]["weight_source"])
        self.assertNotIn("weight_choice", record["items"][0])
        tubes.save({**fixture, "id": source_id, "weight_kg": "0.22"}, actor="qa")
        self.assertEqual(self.post("/costs/preview", draft, token=csrf).get_json()["record"]["items"][1]["line_total"], "12")
        materials.save_item({**plate, "id": plate_id, "net_weight": "1.02"}, actor="qa")
        self.assertEqual(self.post("/costs/preview", draft, token=csrf).status_code, 409)
        retained = self.post(created.get_json()["url"], {"version": record["version"], "remark": "核对"}, token=csrf)
        self.assertEqual(retained.get_json()["record"]["items"][0]["weight_source"]["net_weight"], "0.95")
        signer = self.web.app.extensions["costing_weights"].signer
        legacy = {"kind": "tube", "product_code": self.code, "source_id": self.code, "name": "普通管", "spec": "18×2×50",
                  "model": "", "gross_weight": "0.1052", "net_weight": None, "scrap_weight": None, "pieces": None}
        for token in ("invented", signer.dumps(["catalog", legacy]), signer.dumps(["copy", legacy, {}])):
            rows[0]["weight_choice"] = token
            self.assertEqual(self.post("/costs/preview", draft, token=csrf).status_code, 422)
        rows[0].update(product_code=alias, weight_choice=stamp["token"])
        self.assertEqual(self.post("/costs/preview", draft, token=csrf).status_code, 422)
        rows[0].pop("weight_choice")
        rows[0]["weight_source"] = legacy
        unsigned = self.post("/costs/preview", draft, token=csrf).get_json()["record"]
        self.assertIsNone(unsigned["items"][0]["weight_source"])

    def test_editor_heading_follows_kind_without_replacing_product_name(self):
        record = self.service.create(self.payload(name="摆臂", brand="测试车系", models="活动胶套"), actor="007")
        path = f"/costs/{record['id']}"
        response = self.post(path, {"version": record["version"], "kind": "bushing"})
        self.assertEqual(response.status_code, 200)
        for url in (path, f"/costs/new?copy={record['id']}"):
            with self.subTest(url=url):
                body = self.client.get(url).get_data(as_text=True)
                self.assertIn('data-costing-description>衬套 · 测试车系 活动胶套</span>', body)
                self.assertIn('name="name" value="摆臂"', body)

    def test_cost_list_vehicle_heading_type_labels_and_existing_filter_values(self):
        types = (("arm", "控制臂", "雅绅特"), ("ball", "悬挂球头", "伊兰特"))
        for kind, _, model in types:
            self.service.create(self.payload(code=f"{self.code}-{kind}", kind=kind, models=model), actor="007")

        def listing(**filters):
            response = self.client.get("/costs", query_string={"q": self.code, **filters}, follow_redirects=True)
            self.assertEqual(response.status_code, 200)
            return response.get_data(as_text=True)

        body = listing()
        self.assertIn('data-col="name" data-column-label="车型"', body)
        self.assertNotIn('<select name="kind"', body)
        rows = re.findall(r"<tr>(.*?)</tr>", body.split("<tbody>")[1].split("</tbody>")[0], re.S)
        self.assertEqual(len(rows), 2)
        for kind, label, model in types:
            row = next(row for row in rows if model in row)
            self.assertIn("合成成本", row)
            self.assertIn(f'<td data-col="kind">{label}</td>', row)
            self.assertRegex(body, rf'type="checkbox" value="{kind}" checked><span>{label}</span>')
        arm, ball = listing(kind="arm"), listing(cf_kind="ball")
        for filtered, label in ((arm, "控制臂"), (ball, "悬挂球头")):
            self.assertEqual(re.findall(r'<td data-col="kind">(.*?)</td>', filtered), [label])
        legacy = self.client.get("/costs?kind=arm&status=ready&stage=weld&inner=1")
        self.assertEqual(legacy.status_code, 302)
        self.assertIn("cf_kind=arm", legacy.location)
        self.assertIn("cf_status=ready", legacy.location)
        self.assertNotIn("stage=", legacy.location)
        self.assertNotIn("inner=", legacy.location)
        self.assertIn('value="arm" checked><span>控制臂</span>', arm)
        self.assertIn('value="ball" checked><span>悬挂球头</span>', ball)
        self.assertRegex(ball, r'value="arm"\s*><span>控制臂</span>')

    def test_detail_only_prices_survive_preview_save_copy_and_list(self):
        inputs = self.payload(suggested_tax_price_override="150", items=[
            {"category": "焊接组件", "name": "本体暂估", "mode": "estimate", "amount": "96"},
            {"category": "焊接组件", "name": "工费调整", "mode": "adjustment", "amount": "-1", "remark": "核减返工"},
            {"category": "成品运费", "name": "送货", "mode": "freight", "weight": "2", "unit_price": "2.5"},
        ])
        headers = {"Accept": "application/json"}
        preview = self.post("/costs/preview", inputs).get_json()["record"]
        saved = self.post("/costs/new", inputs).get_json()["record"]
        url = "/costs/" + saved["id"]
        opened = self.client.get(url, headers=headers).get_json()["record"]
        page = self.client.get("/costs/new?copy=" + saved["id"]).get_data(as_text=True)
        draft = json.loads(unescape(re.search(r'data-record="([^"]+)"', page).group(1)))
        copied = self.post("/costs/new", self.payload(code=self.code + "-COPY", items=draft["items"],
                           suggested_tax_price_override=draft["suggested_tax_price_override"])).get_json()["record"]
        for sheet in (preview, saved, opened, draft, copied):
            self.assertNotIn("approved_cost", sheet)
            self.assertEqual((sheet["net_cost"], sheet["minimum_tax_price"], sheet["suggested_tax_price"]),
                             ("100", "137.5", "150"))
            self.assertEqual(sheet["items"][1]["remark"], "核减返工")
        listed = self.client.get(f"/costs?q={self.code}", headers=headers).get_json()["result"]["records"]
        self.assertEqual({row["code"] for row in listed}, {self.code, copied["code"]})
        for row in listed:
            check_sample(self, "制造95运费5整件最低含税与建议价", row["net_cost"], row["minimum_tax_price"],
                         row["suggested_tax_price"])
        for value in ("80", 0, None, ""):
            fields = {"approved_cost": value, "version": 1}
            for path in ("/costs/preview", "/costs/new", url):
                with self.subTest(path=path, value=value):
                    rejected = self.post(path, {**inputs, "code": self.code + "-BLOCK", **fields})
                    self.assertEqual(rejected.status_code, 409)
        self.assertEqual(self.service.list(q=self.code)["total"], 2)
        self.assertEqual([r["after"] for r in self.service.revisions(saved["id"])], [saved])
        for items in ([], [dict(inputs["items"][0], amount="")]):
            changes = {"version": 1, "items": items, "suggested_tax_price_override": "150"}
            incomplete = self.post("/costs/preview", changes).get_json()["record"]
            self.assertIsNone(incomplete["minimum_tax_price"])
            self.assertEqual(incomplete["suggested_tax_price"], "150")

    def test_calculated_rows_and_manual_price_in_editor_and_list(self):
        freight = {"category": "成品运费", "name": "运费", "amount": "5"}
        body = {"category": "焊接组件", "name": "主板", "amount": "95"}
        headers = {"Accept": "application/json"}
        viewer = self.viewer(overrides={"view_costs": "allow"})
        for index, items in enumerate(([freight], [body, dict(freight, amount="")], [dict(body, amount=""), freight])):
            with self.subTest(items=items):
                code = f"{self.code}-{index}"
                data = self.payload(code=code, items=items, suggested_tax_price_override="150")
                preview = self.post("/costs/preview", data).get_json()["record"]
                saved = self.post("/costs/new", data).get_json()["record"]
                detail_url = f"/costs/{saved['id']}"
                opened = self.client.get(detail_url, headers=headers).get_json()["record"]
                listing = f"/costs?q={code}"
                listed, = self.client.get(listing, headers=headers).get_json()["result"]["records"]
                public, = viewer.get(listing + "&stage=finished&freight=1", headers=headers).get_json()["result"]["records"]
                price = ("6.88", "130.63", "6.88")[index]
                self.assertEqual((public["minimum_tax_price"], public["suggested_tax_price"]), (price, "150"))
                for record in (preview, saved, opened, listed):
                    values = (record["status"], record["minimum_tax_price"], record["suggested_tax_price"])
                    if items == [freight]:
                        check_sample(self, "仅运费5按已录金额出最低价", *values)
                    else:
                        self.assertEqual(values, ("ready", price, "150"))
                editor = self.client.get(detail_url).get_data(as_text=True)
                self.assertIn(f'data-costing-total="minimum_tax_price">{price}00</strong>', editor)
                html = self.client.get(listing).get_data(as_text=True)
                self.assertIn(f'data-col="minimum_price" class="costing-number">{price}00</td>', html)
                self.assertIn('data-col="suggested_price" class="costing-number">150.0000</td>', html)

    def test_freight_alone_produces_an_automatic_suggested_price(self):
        inputs = self.payload(items=[{"category": "成品运费", "name": "运费", "amount": "5"}])
        saved = self.post("/costs/new", inputs).get_json()["record"]
        self.assertEqual((saved["minimum_tax_price"], saved["suggested_tax_price"]), ("6.88", "6.88"))
        html = self.client.get(f"/costs?q={self.code}").get_data(as_text=True)
        self.assertIn('data-col="minimum_price" class="costing-number">6.8800</td>', html)
        self.assertIn('data-col="suggested_price" class="costing-number">6.8800</td>', html)

    def test_real_csrf_and_server_actor_price_and_conflict(self):
        token = self.csrf()
        self.web.app.config["TESTING"] = False
        denied = self.client.post("/costs/new", json=self.payload(), headers={"Accept": "application/json"})
        self.assertEqual(denied.status_code, 400)
        created = self.post("/costs/new", self.payload(actor="spoof", created_by="spoof"), token=token)
        self.assertEqual(created.status_code, 201)
        record = created.get_json()["record"]
        self.assertEqual((record["created_by"], record["minimum_tax_price"]), ("007", "137.5"))
        self.assertEqual(created.get_json()["url"], f"/costs/{record['id']}")
        response = self.post(f"/costs/{record['id']}", {"version": 1, "suggested_tax_price_override": "145",
                                                       "actor": "spoof"}, token=token)
        self.assertEqual(response.status_code, 200)
        updated = response.get_json()["record"]
        self.assertEqual((updated["updated_by"], updated["suggested_tax_price"]), ("007", "145"))
        self.assertEqual(self.post(f"/costs/{record['id']}", {"version": 1}, token=token).status_code, 409)
        invalid = self.post("/costs/preview", self.payload(suggested_tax_price_override="-1"), token=token)
        self.assertEqual(invalid.status_code, 422)
        self.assertEqual(invalid.get_json()["field"], "suggested_tax_price_override")
        self.assertEqual(self.client.get("/costs/missing", headers={"Accept": "application/json"}).status_code, 404)

    def test_reverted_amount_previews_and_saves_recompute_from_current_inputs(self):
        stored = self.service.create(self.payload(), actor="核算")
        token = self.csrf()
        self.web.app.config["TESTING"] = False
        url = f"/costs/{stored['id']}"
        line = {"id": stored["items"][0]["id"], "category": "焊接组件", "name": "更新后的项目名称", "mode": "fixed"}
        draft = {"id": stored["id"], "code": self.code, "version": 1}

        def amounts(record):
            return (record["items"][0]["line_total"], record["known_subtotal"], record["calculated_cost"],
                    record["effective_cost"], record["net_cost"], record["minimum_tax_price"],
                    record["suggested_tax_price"])

        copy_page = self.client.get(f"/costs/new?copy={stored['id']}").get_data(as_text=True)
        self.assertNotIn("approved_cost", copy_page)
        copied = json.loads(unescape(re.search(r'data-record="([^"]+)"', copy_page).group(1)))
        self.assertEqual(amounts(copied), ("100", "100", "100", "100", "100", "137.5", "137.5"))
        expected = ("100", "100", "100", "100", "100", "137.5", "137.5")
        for entered, totals in (("120", ("120", "120", "120", "120", "120", "165", "165")),
                                ("100", expected), ("100.000", expected)):
            with self.subTest(entered=entered):
                draft["items"] = [{**line, "amount": entered}]
                preview = self.post("/costs/preview", draft, token=token)
                self.assertEqual(preview.status_code, 200)
                self.assertEqual(amounts(preview.get_json()["record"]), totals)

        before_save = self.client.get(url, headers={"Accept": "application/json"}).get_json()["record"]
        self.assertEqual((before_save["version"], before_save["items"][0]["name"]), (1, "材料"))
        saved = self.post(url, draft, token=token)
        self.assertEqual(saved.status_code, 200)
        reopened = self.client.get(url, headers={"Accept": "application/json"}).get_json()["record"]
        self.assertEqual(saved.get_json()["record"], reopened)
        self.assertEqual(amounts(reopened), expected)
        self.assertEqual((reopened["version"], reopened["items"][0]["name"]), (2, line["name"]))
        self.assertEqual(self.post("/costs/preview", draft, token=token).status_code, 409)

    def test_code_and_packaging_spec_are_independent_and_round_trip(self):
        line = {"category": "外包装", "name": "外箱", "amount": "6.2", "spec": "31×23×15"}
        original = self.post("/costs/new", self.payload(items=[line])).get_json()["record"]
        url = f"/costs/{original['id']}"
        old_line = {**line, "id": original["items"][0]["id"]}
        self.assertFalse(original["items"][0].get("product_code"))
        for version, fields, expected in (
            (1, {"product_code": "0007-a"}, "0007-a"),
            (2, {}, "0007-a"),
            (3, {"product_code": ""}, ""),
        ):
            response = self.post(url, {"version": version, "items": [{**old_line, **fields}]})
            self.assertEqual(response.status_code, 200)
            item = self.client.get(url, headers={"Accept": "application/json"}).get_json()["record"]["items"][0]
            self.assertEqual((item["product_code"], item["spec"], item["line_total"]),
                             (expected, "31×23×15", "6.2"))

    def test_material_attribute_saved_copied_and_cleared_independently(self):
        line = {"category": "焊接组件", "name": "主板", "amount": "9.855", "product_code": "P-21"}
        original = self.post("/costs/new", self.payload(items=[line])).get_json()["record"]
        self.assertEqual(original["items"][0]["material_attribute"], "自制")
        line["id"] = original["items"][0]["id"]
        url = f"/costs/{original['id']}"
        for version, fields, expected in (
            (1, {"material_attribute": "自制"}, "自制"),
            (2, {"material_attribute": "外购"}, "外购"),
            (3, {"material_attribute": "委外加工"}, "委外加工"),
            (4, {}, "委外加工"),
        ):
            saved = self.post(url, {"version": version, "items": [{**line, **fields}]})
            self.assertEqual(saved.status_code, 200)
            item = self.client.get(url, headers={"Accept": "application/json"}).get_json()["record"]["items"][0]
            self.assertEqual((item["material_attribute"], item["product_code"], item["line_total"]), (expected, "P-21", "9.855"))
        invalid = self.post(url, {"version": 5, "items": [{**line, "material_attribute": "其他"}]})
        self.assertEqual(invalid.status_code, 422)
        self.assertEqual(invalid.get_json()["field"], "items.0.material_attribute")
        copy_page = self.client.get(f"/costs/new?copy={original['id']}").get_data(as_text=True)
        copy_record = json.loads(unescape(re.search(r'data-record="([^"]+)"', copy_page).group(1)))
        copy_record["code"] = self.code + "-COPY"
        copy = self.post("/costs/new", {"code": copy_record["code"], "items": copy_record["items"]}).get_json()["record"]
        self.assertEqual(copy["items"][0]["material_attribute"], "委外加工")
        cleared = self.post(url, {"version": 5, "items": [{**line, "material_attribute": ""}]})
        self.assertEqual(cleared.get_json()["record"]["items"][0]["material_attribute"], "")
        self.assertEqual(self.service.get(copy["id"])["items"][0]["material_attribute"], "委外加工")
