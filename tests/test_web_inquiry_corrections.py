from __future__ import annotations

from tests.web_app_test_base import WebAppTestBase


class TestInquiryCorrections(WebAppTestBase):
    def setUp(self):
        from app.modules.products.persistence import upsert_product

        self.login()
        with self.web.connect(self.web.DB_PATH) as db:
            for code, price in [("K8123LA-1", "80"), ("K8123RA-1", "82"), ("K8123RB-1", "70")]:
                upsert_product(db, {
                    "bld_no": code, "series": "TEST", "item": "Arm",
                    "oe_no_1": "OE-" + code, "price_cny": price, "active": "1",
                }, actor="tester")
            db.commit()

    def preview(self, model="K8123LA-1", price="88.25"):
        response = self.client.post("/match/catalog-price", data={"action": "preview", "bld_no": model, "price": price})
        self.assertEqual(response.status_code, 200)
        return response.get_json()

    def confirm(self, preview, paired="1"):
        return self.client.post("/match/catalog-price", data={
            "action": "confirm", "token": preview["token"], "paired": paired,
        })

    def test_opposite_models_keep_status_and_revision(self):
        from app.modules.products.inquiry_prices import opposite_model

        for suffix in ("", "A", "B", "C", "D", "E", "A-1"):
            self.assertEqual(opposite_model("K8053L" + suffix), "K8053R" + suffix)
            self.assertEqual(opposite_model("K8053R" + suffix), "K8053L" + suffix)
        self.assertEqual(opposite_model("ROLLER"), "")

    def test_explicit_confirm_pair_and_current_only(self):
        from app.modules.products.factory import get_product_service

        service = get_product_service()
        preview = self.preview("K8123RA-1")
        self.assertEqual([row["price"] for row in preview["rows"]], [82, 80])
        self.assertEqual(service.find_by_bld("K8123RA-1").price_cny, 82)
        self.assertEqual(self.confirm({"token": preview["token"] + "invalid"}).status_code, 400)
        self.assertEqual(self.confirm(preview).status_code, 200)
        self.assertEqual(self.confirm(preview).status_code, 409)
        self.assertEqual(service.find_by_bld("K8123LA-1").price_cny, 88.25)
        self.assertEqual(service.find_by_bld("K8123RA-1").price_cny, 88.25)
        single = self.preview("K8123RB-1")
        self.assertEqual(len(single["rows"]), 1)
        self.assertEqual(self.confirm(single).status_code, 400)
        self.assertEqual(service.find_by_bld("K8123RB-1").price_cny, 70)
        self.assertEqual(self.confirm(self.preview(price="0"), "0").status_code, 200)
        self.assertEqual(service.find_by_bld("K8123LA-1").price_cny, 0)
        self.assertEqual(service.find_by_bld("K8123RA-1").price_cny, 88.25)

    def test_peer_change_rolls_back_first_write(self):
        from app.modules.products.factory import get_product_service

        pair = self.preview()
        self.assertEqual(self.confirm(self.preview("K8123RA-1", "91.20"), "0").status_code, 200)
        self.assertEqual(self.confirm(pair).status_code, 409)
        self.assertEqual(get_product_service().find_by_bld("K8123LA-1").price_cny, 80)
        self.assertEqual(get_product_service().find_by_bld("K8123RA-1").price_cny, 91.2)

    def test_reject_invalid_price_and_missing_permission(self):
        from app.modules.admin.persistence import save_user

        for price in ("NaN", "-1", "1.001", "100000000", ""):
            response = self.client.post("/match/catalog-price", data={
                "action": "preview", "bld_no": "K8123LA-1", "price": price,
            })
            self.assertEqual(response.status_code, 400)
        with self.web.connect(self.web.DB_PATH) as db:
            save_user(db, {"username": "inquiry-user", "password": "inquiry-password",
                           "role": "user", "active": "1"}, actor="tester")
            db.commit()
        self.client.post("/logout")
        self.client.post("/login", data={"username": "inquiry-user", "password": "inquiry-password"})
        for url in ("/match/catalog-price", "/match/row"):
            response = self.client.post(url, data={"action": "preview"}, headers={"Accept": "application/json"})
            self.assertEqual(response.status_code, 403)
        self.client.post("/logout")

    def test_unmatched_number_is_editable_without_enabling_price(self):
        page = self.client.post("/match", data={"quick_oe": "NOT-MATCHED-92\nK8123LA-1"})
        html = page.get_data(as_text=True)
        first = html.split("<tr data-inquiry-result-row")[1].split("</tr>")[0]
        self.assertIn('data-source-key="sheet:1:row:2"', first)
        self.assertIn("data-edit-query", first)
        self.assertNotIn("data-adjustment-key", first)
        self.assertNotIn("data-inquiry-tax-price", first)

    def test_rematch_renders_conflict_choice_and_price_control(self):
        result = self.client.post("/match/row", data={
            "row": "2", "key": "sheet:1:row:2", "query": "OE-K8123LA-1，OE-K8123RA-1",
        })
        self.assertEqual(result.status_code, 200)
        html = result.get_json()["html"]
        self.assertIn("data-inquiry-conflict-select", html)
        self.assertIn("data-inquiry-tax-price disabled", html)
        self.assertIn("data-set-catalog-price", html)
        self.assertIn('data-adjustment-key="sheet:1:row:2"', html)
