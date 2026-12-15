"""Application-level acceptance for recorded amounts, including immutable v8 data."""
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from app.database import connect
from app.modules.costing.cost_basis import manufacturing_cost
from app.modules.costing.service import CostingService
from app.modules.costing.transfer_service import CostingTransferService, snapshot_digest
from app.modules.costing.values import CostingValidationError
from tests.costing_examples import check_sample
from tests.test_costing_editor_roundtrip import _EditorCase
from tests.test_costing_intake import MigrationFixture
from tests.test_costing_refresh_dependencies import reference


def fee(category, value):
    return dict(name="同名项目", category=category, amount=value)


class RecordedAmountsWebTest(_EditorCase):
    def test_child_delivery_never_flows_to_parent_even_after_repricing(self):
        for kind, group in (("ball", "球头组件"), ("bushing", "衬套组件")):
            code = self.code + kind.upper()
            delivery = [fee("内包装", ".1"), fee("外包装", ".2"), fee("包装公共工费", ".3"), fee("成品运费", ".5")]
            lines = [fee(group, "10"), fee(group, "2"), fee("本体表面处理", "1"), fee(group, None), *delivery]
            child = self.post("/costs/new", dict(code=code, kind=kind, items=lines, scrap_credit_override=".5"), 201)["record"]
            self.assertEqual(child["minimum_tax_price"], "18.7")
            self.assertIsNone(child["items"][3]["line_total"])
            chosen = reference(self.service, code, "component", category=group)
            parent = self.post("/costs/new", dict(code=code + "-P", items=[chosen, *delivery]), 201)["record"]
            check_sample(self, "组件含交付13.60引用12.50父单交付一次", child["net_cost"], chosen["unit_price"], parent["net_cost"])
            lines[-3]["amount"] = "3.2"
            result = self.post("/costs/" + child["id"], dict(version=1, items=lines))
            self.assertEqual((result["record"]["net_cost"], result["manufacturing_cost"]), ("16.6", "12.5"))
            args = dict(scope="sheet", id=parent["id"], version=1)
            plan = self.post("/costs/refresh/preview", args)
            self.assertEqual((plan["blocked"], plan["updated_models"]), ([], 0))
            self.post("/costs/refresh/confirm", {**args, "token": plan["token"]})
            self.assertEqual(self.service.get(parent["id"]), parent)
            self.check_price("13.6", "18.7", "12.5", code=parent["code"])

    def test_surface_only_child_is_a_usable_five_yuan_manufacturing_source(self):
        line = dict(fee("本体表面处理", "5"), review_note="原始备注")
        child = self.post("/costs/new", {"code": self.code, "kind": "ball", "items": [line]}, 201)["record"]
        self.assertEqual((child["net_cost"], child["minimum_tax_price"]), ("5", "6.88"))
        link = reference(self.service, self.code, "component")
        result = self.post("/costs/new", {"code": self.code + "-P", "items": [link, fee("成品运费", "5")]}, 201)
        parent = self.check_price("10", "13.75", "5", code=result["record"]["code"])
        check_sample(self, "仅表面处理5可供父单取价", link["unit_price"], parent["net_cost"], parent["minimum_tax_price"])


class IntakeClassificationTest(MigrationFixture, _EditorCase):
    def test_category_only_keeps_weight_price_evidence_and_credit(self):
        self.prepare(self.web.DB_PATH)
        before = self.install(check_weight=True, actual="2", price="95")
        path = "/costs/" + self.key
        self.assertEqual(before["items"][0]["category"], "")
        edit = self.editor(path, """
import {createWeightLookup} from "./static/pages/costing_weight_lookup.js";
const weights = createWeightLookup({items, categoryGroup: item => choices.itemGroup(item),
  lookup: () => {throw Error("unexpected lookup")}, notify: () => {}});
enter(0, "焊接组件");
weights.reclassify(items[0]);
""")
        after = self.save(path, edit)
        self.assertEqual(after["items"][0]["category"], "焊接组件")
        for sheet in (before, after):
            row = sheet["items"][0]
            self.assertEqual((row["weight"], row["unit_price"], row["line_total"], row["weight_source"]), ("1", "95", "95", None))
            self.assertEqual((row["product_code"], row["review_note"]), ("ABC", "金额来源不明"))
            self.assertEqual((sheet["scrap_credit_override"], sheet["scrap_credit"], sheet["net_cost"]), ("2", "2", "98"))
            self.assertEqual(sheet["minimum_tax_price"], "134.75")
        self.assertEqual(manufacturing_cost(after), "93")
        self.assertTrue(self.transfer.preview(self.transfer.export_snapshot())["already_imported"])


class ImmutableDraftTest(TestCase):
    def test_v8_partial_and_no_body_replay_keeps_the_exact_versions(self):
        with TemporaryDirectory() as tmp:
            src, dst = [Path(tmp) / name for name in ("a.sqlite3", "b.sqlite3")]
            for path in (src, dst):
                connect(path).close()
            costs = CostingService(src)
            costs.create(dict(code="A", items=[fee("成品运费", "5")]), actor="qa")
            costs.create(dict(code="B", scrap_credit_override="2", items=[
                fee("焊接组件", "10"), fee("焊接组件", ""),
                dict(category="外包装", name="箱", mode="package", unit_price="8", units_per_box="11", strap_rate="0"),
            ]), actor="qa")
            package = CostingTransferService(src).export_snapshot()
            for row in package["records"]:
                row.update(status="draft", minimum_tax_price=None, suggested_tax_price=None)
                if row["code"] == "A":
                    row["issues"] = ["请添加产品本体制造明细"]
                else:
                    row.update(calculated_cost=None, effective_cost=None, net_cost=None, issues=["第 2 项：请填写金额"])
                    row.pop("net_cost_fraction")
                next(r for r in package["revisions"] if r["record_id"] == row["id"])["after"] = deepcopy(row)
            package["digest"] = snapshot_digest(package)
            transfer = CostingTransferService(dst)
            self.assertEqual([s["minimum_tax_price"] for s in transfer.preview(package)["totals"]], ["6.88", "12"])
            transfer.apply(package, actor="qa", expected_digest=package["digest"])
            self.assertEqual(transfer.export_snapshot(), package)
            current = CostingService(dst)
            for summary in (True, False):
                a, b = current.list(status="ready", summary_only=summary)["records"]
                self.assertEqual((a["minimum_tax_price"], b["minimum_tax_price"], b["net_cost_fraction"]), ("6.88", "12", "96/11"))
            updated = current.update(b["id"], {"remark": "修订"}, expected_version=1, actor="qa")
            self.assertEqual(updated["minimum_tax_price"], "12")
            self.assertEqual(transfer.export_snapshot()["revisions"][:2], package["revisions"])
            invalid = deepcopy(package)
            for row in (invalid["records"][1], invalid["revisions"][1]["after"]):
                row["known_subtotal"] = "0"
            invalid["digest"] = snapshot_digest(invalid)
            with self.assertRaises(CostingValidationError):
                transfer.preview(invalid)
