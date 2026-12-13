from __future__ import annotations

import re
from uuid import uuid4

from tests.web_app_test_base import WebAppTestBase


class CostPairWebTest(WebAppTestBase):
    def setUp(self):
        self.web.app.config["TESTING"] = True
        self.client = self.web.app.test_client()
        self.login()
        self.service = self.web.app.extensions["costing_service"]
        self.code = "WEB-" + uuid4().hex[:9].upper() + "-7144LB"
        self.token = re.search(r'name="csrf_token" value="([^"]+)"',
                               self.client.get("/costs/new").get_data(as_text=True)).group(1)
        self.web.app.config["TESTING"] = False

    def tearDown(self):
        self.web.app.config["TESTING"] = True

    def post_json(self, path, data):
        return self.client.post(path, json=data, headers={"Accept": "application/json", "X-CSRF-Token": self.token})

    def post_form(self, path, data):
        return self.client.post(path, data={**data, "csrf_token": self.token})

    def create(self, **options):
        return self.post_json("/costs/new", {"code": self.code, "kind": "arm", "items": [
            {"category": "衬套组件", "name": "胶套", "product_code": "C8022", "part_code": "BUSH", "amount": "9"},
            {"category": "焊接组件", "name": "左支架", "product_code": "F1144LB", "amount": "2"},
        ], **options}).get_json()["record"]

    def test_manual_mode_changes_do_not_turn_the_other_sides_carton_count_into_usage(self):
        left = self.create(create_pair=True, items=[
            {"category": "外包装", "name": "纸箱", "mode": "package", "quantity": "24", "unit_price": "2.5", "strap_rate": "0"},
        ])
        for mode, quantity, expected in (("unit", "3", "1"), ("package", "12", None)):
            row = {**left["items"][0], "mode": mode, "quantity": quantity, "unit_price": "2.5"}
            response = self.post_json("/costs/" + left["id"], {
                "version": left["version"], "peer_version": left["peer_version"], "items": [row],
            })
            self.assertEqual(response.status_code, 200, response.get_json())
            left = response.get_json()["record"]
            peer = self.service.get(left["pair"]["peer_id"])["items"][0]
            self.assertEqual((left["items"][0]["quantity"], peer["mode"], peer["quantity"]), (quantity, mode, expected))

    def test_pair_entry_preview_automatic_updates_and_conflict(self):
        self.assertIn("左右件配对", self.client.get("/costs").get_data(as_text=True))
        self.assertIn("同时新建左右件", self.client.get("/costs/new").get_data(as_text=True))
        left = self.create(create_pair=True, approved_cost="25")
        edit = "/costs/" + left["id"]
        right_edit = "/costs/" + left["pair"]["peer_id"]
        page = self.client.get(edit).get_data(as_text=True)
        self.assertIn(f'href="{right_edit}">对侧 ', page)
        self.assertIn("请分别核对两侧", page)
        self.assertNotIn('name="create_pair"', page)
        self.assertNotIn("配对 " + left["peer_code"], page)
        new_items = [{**row, "amount": "6", "product_code": "BUSH2" if i == 0 else "L2",
                      "part_code": "N" if i == 0 else "S"} for i, row in enumerate(left["items"])]
        data = {"version": left["version"], "peer_version": left["peer_version"], "items": new_items}
        response = self.post_json(edit, data)
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        right = self.client.get(right_edit, headers={"Accept": "application/json"}).get_json()["record"]
        self.assertEqual([(row["product_code"], row["amount"]) for row in right["items"]], [("BUSH2", "6"), ("F1144RB", "6")])
        self.assertEqual(right["items"][0]["part_code"], "N")
        fresh = response.get_json()["record"]
        self.assertEqual(self.post_json(edit, {**data, "version": fresh["version"]}).status_code, 409)

    def test_picked_shared_part_replaces_peer_identity_and_incompatible_units_only_on_explicit_selection(self):
        supplier = self.post_json("/costs/parts/suppliers", {"name": "配对测试供应商"}).get_json()["supplier"]
        code = "BLT-" + uuid4().hex[:8]
        registered = self.post_json("/costs/parts", {
            "name": "六角螺栓", "code": code, "price": {"unit_price": "0.25", "supplier_id": supplier["id"]},
        })
        self.assertEqual(registered.status_code, 201, registered.get_json())
        left = self.create(create_pair=True, items=[
            {"name": "纸箱", "mode": "package", "quantity": "24", "unit_price": "8",
             "category": "外包装", "supplier": "包装厂", "part_code": "BOX", "quote_role": "outer"},
            {"name": "电泳费", "amount": "3", "quote_role": "ecoat", "category": "表面处理"},
            {"category": "衬套组件", "name": "衬套", "mode": "unit", "unit_price": "2", "quantity": "3", "supplier": "原厂"},
            {"category": "焊接组件", "name": "主板", "mode": "weight", "quantity": "2", "unit_price": "5", "weight": "0.8"},
            {"category": "焊接组件", "name": "左支架", "product_code": "B6123L", "mode": "unit", "unit_price": "1",
             "quantity": "1", "supplier": "支架厂"},
        ])
        edit = "/costs/" + left["id"]
        rows = [{"id": row["id"], "name": "六角螺栓", "supplier": supplier["name"], "product_code": code,
                 "selected_part_code": code, "mode": "unit", "quantity": "4", "category": "配件",
                 "unit_price": "0.19", "pair_kind": row["pair_kind"], "part_code": "", "quote_role": ""}
                for row in left["items"]]
        data = {"version": left["version"], "peer_version": left["peer_version"], "items": rows}
        response = self.post_json(edit, data)
        self.assertEqual(response.status_code, 200, response.get_json())
        left = response.get_json()["record"]
        peer = self.service.get(left["pair"]["peer_id"])
        self.assertEqual((peer["status"], peer["calculated_cost"]), ("ready", "1.52"))
        self.assertEqual([row["quantity"] for row in peer["items"]], ["1", "1", "3", "2", "1"])
        self.assertEqual([row["quantity"] for row in left["items"]], ["4"] * 5)
        self.assertNotIn("selected_part_code", str(left["items"] + peer["items"]))
        for row in peer["items"][:-1]:
            self.assertEqual((row["name"], row["supplier"], row["unit_price"]), ("六角螺栓", supplier["name"], "0.19"))
            self.assertEqual((row["product_code"], row["part_code"], row.get("quote_role")), (code, "", None))
            self.assertIsNone(row["weight"])
        handed = peer["items"][-1]
        self.assertEqual((handed["name"], handed["product_code"], handed["supplier"], handed["unit_price"]),
                         ("右支架", "B6123R", "支架厂", "0.19"))
        # A subsequent hand edit does not replay that selection.
        left["items"][0].update(name="仅本侧", supplier="手填")
        self.assertEqual(self.post_json(edit, left).status_code, 200)
        after = self.service.get(peer["id"])["items"][0]
        self.assertEqual((after["name"], after["supplier"]), ("六角螺栓", supplier["name"]))

    def test_invalid_part_markers_and_cross_mode_handed_selection_leave_both_sheets_unchanged(self):
        code = "PART-" + uuid4().hex[:8]
        self.assertEqual(self.post_json("/costs/parts", {"name": "球座", "code": code}).status_code, 201)
        left = self.create(create_pair=True)
        peer = self.service.get(left["pair"]["peer_id"])
        edit = "/costs/" + left["id"]
        row = {"id": left["items"][0]["id"], "category": "球头组件", "name": "球座", "product_code": code, "selected_part_code": code,
               "supplier": "", "mode": "unit", "quantity": "1", "unit_price": "1.2"}
        data = {"version": left["version"], "peer_version": left["peer_version"]}
        for change, status in (({"selected_part_code": True}, 422), ({"selected_part_code": "OLD"}, 422),
                               ({"pair_kind": "local"}, 422), ({"mode": "fixed"}, 422), ({"name": "手填"}, 409),
                               ({"supplier": "旧厂"}, 409), ({"id": left["items"][1]["id"]}, 422)):
            with self.subTest(change=change):
                response = self.post_json(edit, {**data, "items": [{**row, **change}]})
                self.assertEqual(response.status_code, status, response.get_json())
        self.assertEqual(self.service.get(left["id"]), left)
        self.assertEqual(self.service.get(peer["id"]), peer)
        # A part with no quote can be priced on the sheet without changing the directory.
        response = self.post_json(edit, {**data, "items": [row, left["items"][1]]})
        self.assertEqual(response.status_code, 200, response.get_json())
        after = self.service.get(peer["id"])["items"][0]
        self.assertEqual((after["name"], after["unit_price"], after["quantity"]), ("球座", "1.2", "1"))

    def test_explicit_selection_replaces_the_peers_different_price_even_if_source_price_did_not_change(self):
        code = "P-" + uuid4().hex[:8]
        self.assertEqual(self.post_json("/costs/parts", {"name": "球座", "code": code}).status_code, 201)
        row = {"mode": "unit", "category": "配件", "name": "旧零件", "product_code": "OLD", "unit_price": "1.2"}
        left = self.create(items=[{**row, "quantity": "2"}])
        right = self.create(code=self.code[:-2] + "RB", items=[{**row, "unit_price": "5", "quantity": "3"}])
        item_id = left["items"][0]["id"]
        paired = self.post_form("/costs/pairs/" + left["id"], {
            "action": "link", "version": "1", "other_version": "1", "row": [item_id],
            f"target-{item_id}": right["items"][0]["id"], f"kind-{item_id}": "shared",
        })
        self.assertEqual(paired.status_code, 302)
        left = self.service.get(left["id"])
        left["items"][0].update(name="球座", selected_part_code=code, product_code=code)
        response = self.post_json("/costs/" + left["id"], left)
        self.assertEqual(response.status_code, 200, response.get_json())
        peer = self.service.get(right["id"])["items"][0]
        self.assertEqual((peer["name"], peer["unit_price"], peer["quantity"], peer["line_total"]),
                         ("球座", "1.2", "3", "3.6"))

    def test_explicit_handed_selection_syncs_unchanged_prices_without_replacing_peer_parts(self):
        supplier = self.post_json("/costs/parts/suppliers", {"name": "兴达五金厂"}).get_json()["supplier"]
        quoted = self.post_json("/costs/parts", {
            "name": "左衬套", "code": "B-" + uuid4().hex[:8],
            "price": {"unit_price": "1.2", "supplier_id": supplier["id"]},
        }).get_json()["part"]
        unquoted = self.post_json("/costs/parts", {
            "name": "左支座", "code": "S-" + uuid4().hex[:8],
        }).get_json()["part"]
        row = {"mode": "unit", "category": "配件", "name": "左支架", "quantity": "2", "supplier": "左厂"}
        left = self.create(items=[{**row, "product_code": f"L{i}", "unit_price": price}
                                  for i, price in enumerate(("1.2", "0", None, "8"))])
        right = self.create(code=self.code[:-2] + "RB", items=[
            {**row, "name": "右支架", "product_code": f"R{i}", "part_code": f"支架{i}", "quantity": "3",
             "supplier": "右厂", "unit_price": "5"} for i in range(4)
        ])
        form = {"action": "link", "version": "1", "other_version": "1", "row": [r["id"] for r in left["items"]]}
        for item_id, peer in zip(form["row"], right["items"], strict=True):
            form[f"target-{item_id}"] = peer["id"]
            form[f"kind-{item_id}"] = "handed"
        self.assertEqual(self.post_form("/costs/pairs/" + left["id"], form).status_code, 302)
        left = self.service.get(left["id"])
        # The unquoted rows retain a manual zero and a blank price. The last row has no selection.
        for item, part in zip(left["items"][:3], (quoted, unquoted, unquoted), strict=True):
            item.update(name=part["name"], product_code=part["code"], selected_part_code=part["code"],
                        supplier=part["supplier"])
        response = self.post_json("/costs/" + left["id"], left)
        self.assertEqual(response.status_code, 200, response.get_json())
        saved = response.get_json()["record"]["items"]
        peers = self.service.get(right["id"])["items"]
        self.assertEqual([(r["unit_price"], r["line_total"]) for r in peers],
                         [("1.2", "3.6"), ("0", "0"), (None, None), ("5", "15")])
        for before, after in ((left["items"], saved), (right["items"], peers)):
            for original, current in zip(before, after, strict=True):
                self.assertEqual(current["pair_kind"], "handed")
                for key in ("id", "name", "product_code", "part_code", "supplier", "quantity"):
                    self.assertEqual(current[key], original[key])

    def test_preview_batch_and_existing_manual_match(self):
        one = self.create()
        review_url = "/costs/pairs/" + one["id"]
        self.assertIn("建立对侧并配对", self.client.get(review_url).get_data(as_text=True))
        self.assertNotIn("pair", self.service.get(one["id"]))
        # Both records now exist. A stale batch selection must not overwrite the peer.
        peer = self.create(code=self.code[:-2] + "RB")
        selection = {"candidate": f"{one['id']}:{one['version']}"}
        self.assertIn("核对两单并配对", self.client.get("/costs/pairs?q=" + self.code).get_data(as_text=True))
        self.assertEqual(self.post_form("/costs/pairs", selection).status_code, 409)
        self.assertIn("的现有明细", self.client.get(review_url).get_data(as_text=True))
        item, other = one["items"][0], peer["items"][0]
        form = {"row": [row["id"] for row in one["items"]], "action": "link", "version": "1", "other_version": "1",
                f"target-{item['id']}": other["id"], f"kind-{item['id']}": "shared"}
        self.assertEqual(self.post_form(review_url, form).status_code, 302)
        paired = self.service.get(one["id"])
        self.assertEqual([row["pair_kind"] for row in paired["items"]], ["shared", "local"])
        self.assertEqual(self.client.post("/costs/pairs", data=selection, headers={"Accept": "application/json"}).status_code, 400)

    def test_per_row_mirror_and_checked_batch(self):
        record = self.create()
        other = self.create(code=self.code + "-44")
        review_url = "/costs/pairs/" + record["id"]
        first, second = record["items"]
        data = {"action": "mirror", "version": "1", "row": [first["id"], second["id"]],
                f"kind-{first['id']}": "local", f"kind-{second['id']}": "handed",
                f"product-{second['id']}": "OPP", f"part-{second['id']}": "OPP-PART"}
        self.assertEqual(self.post_form(review_url, data).status_code, 302)
        self.assertEqual(self.post_form("/costs/pairs", {"candidate": f"{other['id']}:1"}).status_code, 302)
        paired = self.service.get(record["id"])
        peer = self.service.get(paired["pair"]["peer_id"])
        self.assertEqual([(row["product_code"], row["part_code"]) for row in peer["items"]], [("OPP", "OPP-PART")])
        self.assertIn("pair", self.service.get(other["id"]))

    def test_directory_finds_either_hand_after_pairing_and_limits_batch_selection(self):
        left = self.create(create_pair=True)
        pending = self.create(code=self.code + "-01")
        code_fragment = self.code[:-2]

        def table(**filters):
            response = self.client.get("/costs/pairs", query_string={"q": code_fragment, **filters})
            self.assertEqual(response.status_code, 200)
            return response.get_data(as_text=True).split("<tbody>")[1].split("</tbody>")[0]

        both = table()
        self.assertIn(pending["code"], both)
        self.assertIn(f'href="/costs/pairs/{left["id"]}">查看配对关系</a>', both)
        self.assertNotIn(f'name="candidate" value="{left["id"]}', both)
        self.assertIn(f'name="candidate" value="{pending["id"]}', both)
        for code in (left["code"], left["peer_code"]):
            linked = table(status="paired", q=code)
            self.assertEqual(linked.count("<tr>"), 1)
            self.assertIn(left["code"], linked)
            self.assertIn(left["peer_code"], linked)
            self.assertNotIn(pending["code"], linked)
        self.assertNotIn(f'href="/costs/pairs/{left["id"]}"', table(status="pending"))

    def test_existing_pair_keeps_review_entry_on_both_sheets_and_saves_full_mapping(self):
        left = self.create(create_pair=True)
        right = self.service.get(left["pair"]["peer_id"])
        a, b = left["items"]
        one, two = right["items"]
        for sheet, peer in ((left, right), (right, left)):
            review = "/costs/pairs/" + sheet["id"]
            page = self.client.get("/costs/" + sheet["id"]).get_data(as_text=True)
            self.assertIn(f'href="{review}">左右件配对</a>', page)
            self.assertIn(f'href="/costs/{peer["id"]}">对侧 ', page)
            reopened = self.client.get(review)
            self.assertEqual(reopened.status_code, 200)
            body = reopened.get_data(as_text=True)
            self.assertIn("保存配对关系", body)
            self.assertNotIn("建立对侧并配对", body)
            for entry in sheet["items"]:
                self.assertRegex(body, rf'value="{entry["peer_item_id"]}"[^>]* selected>')
        review = "/costs/pairs/" + left["id"]
        form = {"action": "revise", "version": str(left["version"]), "other_version": str(right["version"]),
                "row": [a["id"], b["id"]], f"target-{a['id']}": "", f"target-{b['id']}": two["id"],
                f"kind-{b['id']}": "handed"}
        missing = {key: value for key, value in form.items() if key != f"target-{a['id']}"}
        self.assertEqual(self.post_form(review, missing).status_code, 422)
        self.assertEqual(self.service.get(left["id"])["version"], left["version"])
        saved = self.post_form(review, form)
        self.assertEqual((saved.status_code, saved.location), (302, review))
        reopened = self.client.get(review).get_data(as_text=True)
        self.assertIn(right["code"] + " 的独有明细", reopened)
        right_after = self.service.get(right["id"])
        self.assertEqual([(r["id"], r["pair_kind"]) for r in right_after["items"]],
                         [(one["id"], "local"), (two["id"], "handed")])
        self.assertEqual(self.post_form(review, form).status_code, 409)

    def test_cost_viewer_can_read_saved_pair_but_cannot_create_or_change_pairing(self):
        from app.modules.admin.factory import get_admin_service

        left = self.create(create_pair=True)
        pending = self.create(code=self.code + "-2")
        with self.client.session_transaction() as session:
            admin_id = session["user_id"]
        username = "pair-viewer-" + uuid4().hex[:8]
        get_admin_service().save_user(
            {"username": username, "display_name": username, "password": "review-view-only", "role": "viewer",
             "active": "1", "permission_overrides": {"view_costs": "allow", "view_cost_list_full": "allow", "view_cost_details": "allow", "manage_costs": "deny"}},
            actor="007", actor_user_id=admin_id,
        )
        client = self.web.app.test_client()
        csrf = re.search(r'name="csrf_token" value="([^"]+)"', client.get("/login").get_data(as_text=True)).group(1)
        login = client.post("/login", data={"username": username, "password": "review-view-only", "csrf_token": csrf})
        self.assertEqual(login.status_code, 302)
        review = "/costs/pairs/" + left["id"]
        page = client.get(review)
        self.assertEqual(page.status_code, 200)
        body = page.get_data(as_text=True)
        self.assertIn("已配对 · 只读", body)
        self.assertIn("左右共用件", body)
        self.assertIn("左右对应件", body)
        self.assertNotIn("保存配对关系", body)
        token = re.search(r'name="csrf_token" value="([^"]+)"', body).group(1)
        blocked = client.post(review, data={"csrf_token": token, "action": "revise"}, headers={"Accept": "application/json"})
        self.assertEqual(blocked.status_code, 403)
        self.assertEqual(client.get("/costs/pairs/" + pending["id"]).status_code, 403)
