"""Each sheet owns its edits, prices and revisions. Paired writes are retired."""
from html import unescape
import json
import re
from uuid import uuid4

from tests.web_app_test_base import WebAppTestBase


class IndependentCostSheetTest(WebAppTestBase):
    def setUp(self):
        assert self.web is not None
        self.client = self.web.app.test_client()
        self.login()
        self.service = self.web.app.extensions["costing_service"]
        self.prefix = uuid4().hex[:8].upper() + "-7144"

    def create_sheet(self, side, amount, count):
        return self.service.create({"code": self.prefix + side, "items": [
            {"name": "焊接工费", "category": "焊接组件", "mode": "estimate", "amount": "8",
             "estimate_mode": "fixed", "estimate_amount": amount, "product_code": "001"},
            {"name": "纸箱", "category": "外包装", "mode": "package", "unit_price": "12",
             "units_per_box": count, "strap_rate": "0"},
        ]}, actor="原操作人")

    def independent_records(self):
        return self.create_sheet("LA", "2", "6"), self.create_sheet("RA", "4", "4")

    def post(self, path, **fields):
        return self.client.post(path, json=fields, headers={"Accept": "application/json"})

    def test_retired_routes_and_controls_are_gone_and_cached_writes_fail_closed(self):
        from app.modules.costing.trial_web import costing_trial
        from flask import Flask

        left, right = self.independent_records()
        trial = Flask(__name__)
        trial.register_blueprint(costing_trial)
        for app in (self.web.app, trial):
            self.assertFalse(any(rule.rule.startswith("/costs/pairs") for rule in app.url_map.iter_rules()))
        url = "/costs/" + left["id"]
        for path in ("/costs", "/costs/new", "/costs/rules", url):
            response = self.client.get(path)
            self.assertEqual(response.status_code, 200, path)
            page = response.get_data(as_text=True)
            for removed in ("左右件配对", "同时新建左右件", "/costs/pairs", "pair_kind", "peer_item_id",
                            "estimate_link", "peer_version", "costing_pair_edit", "create_pair"):
                self.assertNotIn(removed, page)
        for path in ("/costs/pairs", "/costs/pairs/" + left["id"]):
            self.assertEqual(self.client.get(path, headers={"Accept": "application/json"}).status_code, 404)
            self.assertEqual(self.post(path, version=1).status_code, 404)
        self.assertEqual(self.post("/costs/new", code=self.prefix + "LB", create_pair=True).status_code, 409)
        for key, value in (("peer_version", 1), ("peer_code", right["code"]), ("pair", {"peer_id": right["id"]})):
            self.assertEqual(self.post(url, version=1, remark="过期", **{key: value}).status_code, 409)
        for key, value in (("peer_item_id", right["items"][0]["id"]), ("pair_kind", "shared"), ("estimate_link", True)):
            item = {**left["items"][0], key: value}
            self.assertEqual(self.post(url, version=1, items=[item]).status_code, 409)
        self.assertEqual(self.service.list(q=self.prefix)["total"], 2)
        for sheet in (left, right):
            self.assertEqual([r["after"] for r in self.service.revisions(sheet["id"])], [sheet])

    def test_independent_changes_preserve_original_revisions_and_an_unedited_estimate(self):
        left, right = self.independent_records()
        old_right = self.service.revisions(right["id"])
        listed = self.service.list(q=self.prefix)["records"]
        self.assertEqual([r["net_cost"] for r in listed], ["10", "11"])
        for row in listed:
            self.assertNotIn("pair", row)
            self.assertTrue(all(not {"pair_kind", "peer_item_id", "estimate_link"} & item.keys()
                                for item in row["items"]))
        url = "/costs/" + left["id"]
        saved = self.post(url, version=1, remark="单独核对").get_json()["record"]
        self.assertEqual(saved["net_cost"], "10")
        self.assertNotIn("pair", saved)
        self.assertNotIn("estimate_link", saved["items"][0])
        revisions = self.service.revisions(left["id"])
        self.assertEqual(revisions[1]["after"], left)
        self.assertEqual(revisions[0]["before"], left)
        self.assertEqual(revisions[0]["after"]["items"], saved["items"])
        fee = dict(saved["items"][0], mode="fixed")
        restored = self.post(url, version=2, items=[fee]).get_json()["record"]
        self.assertEqual((restored["net_cost"], len(restored["items"])), ("2", 1))
        self.assertEqual(self.service.revisions(right["id"]), old_right)
        # The second editor can still commit the version opened before either change.
        right_url = "/costs/" + right["id"]
        other = self.client.get(right_url, headers={"Accept": "application/json"}).get_json()["record"]
        self.assertEqual((other["version"], other["net_cost"], other["items"][0]["estimate_amount"]), (1, "11", "4"))
        other["items"][0]["amount"] = "0"
        changed = self.post(right_url, version=1, items=other["items"]).get_json()["record"]
        self.assertEqual(changed["net_cost"], "3")
        self.assertEqual(self.service.get(left["id"]), restored)

    def test_type_changes_preserve_packaging_and_reject_stale_writes(self):
        left = self.create_sheet("LA", "2", "6")
        url = "/costs/" + left["id"]
        self.assertEqual(self.client.get(url).status_code, 200)
        saved = self.post(url, version=1, kind="bushing", code=self.prefix + "X").get_json()["record"]
        self.assertEqual((saved["kind"], saved["net_cost"]), ("bushing", "10"))
        self.assertEqual([row["category"] for row in saved["items"]], ["衬套组件", "外包装"])
        self.assertEqual(self.post(url, version=1, approved_cost="100").status_code, 409)
        self.assertEqual(self.service.get(left["id"]), saved)
        self.assertEqual(len(self.service.revisions(left["id"])), 2)
        self.assertEqual(self.service.list(q=self.prefix)["total"], 1)

    def test_normal_copy_and_manual_creation_have_no_side_effects(self):
        model = self.prefix + "LB"
        left = self.post("/costs/new", code=model, items=[
            {"category": "焊接组件", "name": "主板", "amount": "9"},
        ]).get_json()["record"]
        self.assertEqual(self.service.list(q=self.prefix)["total"], 1)
        page = self.client.get("/costs/new?copy=" + left["id"]).get_data(as_text=True)
        draft = json.loads(unescape(re.search(r'data-record="([^"]+)"', page).group(1)))
        self.assertEqual(draft["code"], "")
        self.assertEqual(draft["items"][0]["amount"], "9")
        draft["items"][0]["amount"] = "13"
        right = self.post("/costs/new", code=self.prefix + "RB", items=draft["items"]).get_json()["record"]
        self.assertEqual(right["net_cost"], "13")
        self.assertNotEqual(left["items"][0]["id"], right["items"][0]["id"])
        self.assertEqual(self.service.get(left["id"]), left)
        self.assertEqual(len(self.service.revisions(left["id"])), 1)
