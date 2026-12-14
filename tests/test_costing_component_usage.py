"""The selected child and its use on an arm must agree before a component can be omitted."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from app.database import connect
from app.modules.costing.cost_basis import manufacturing_cost
from app.modules.costing.quote_scenarios import Scope
from app.modules.costing.service import CostingService
from app.modules.costing.transfer_service import CostingTransferService
from tests.test_costing_editor_roundtrip import _EditorCase


class ComponentUsageTest(_EditorCase):
    def setUp(self):
        super().setUp()
        self.parts = {}
        for kind, group, name in (("ball", "球头组件", "球头总成"), ("bushing", "衬套组件", "大衬套")):
            code = self.code + kind.upper()
            self.service.create({"kind": kind, "name": name, "code": code,
                                 "items": [{"category": group, "name": "支架", "amount": "8"}]}, actor="qa")
            self.parts[kind], = self.service.lookup_prices(code)

    def arm(self, category="衬套组件", reference=None):
        row = {"category": category, "name": "原件", "amount": "3"}
        if reference:
            part = self.parts[reference]
            row = dict(category=category, mode="unit", quantity="1", name=part["name"],
                       picked_price_fraction=part.get("unit_price_fraction"),
                       product_code=part["code"], cost_source=part["cost_source"], unit_price=part["unit_price"])
        sheet = self.service.create({"code": self.code, "items": [
            {"category": "焊接组件", "name": "主板", "amount": "10"}, row,
            {"category": "衬套组件", "name": "小衬套", "amount": "4"},
            {"category": "球头组件", "name": "球头压装工费", "amount": "1"},
        ]}, actor="qa")
        return "/costs/" + sheet["id"]

    def pick(self, url, kind, extra=""):
        return self.editor(url, """
import {applyCostPart} from "./static/pages/costing_part_picker.js";
const item = items[1];
applyCostPart(item, PART, {categoryGroup:choices.itemGroup(item), matchCategory:name=>choices.match(name,item),
  defaultCategory:choices.defaultName,onPicked:choices.partSelected,confirmReplace:()=>true});
""".replace("PART", json.dumps(self.parts[kind])) + extra)

    def assert_quotes(self, ball, bush, *, code=None, weld="10", service=None):
        from decimal import Decimal, ROUND_CEILING

        code = code or self.code
        for stage, amount in (("finished", "23"), ("weld", weld), ("without_ball", ball), ("without_bushing", bush)):
            scope = Scope(stage, False, False, False, False)
            detail, summary = ((service or self.service).list(q=code, quote_scope=scope, summary_only=short)["quotes"][code]
                               for short in (False, True))
            self.assertEqual(detail["net_cost"], amount, (stage, detail))
            price = (Decimal(amount) * Decimal("1.375")).quantize(Decimal(".01"), ROUND_CEILING) if amount else None
            self.assertEqual(detail["minimum_tax_price"], str(price) if amount else None)
            self.assertEqual(summary["minimum_tax_price"], detail["minimum_tax_price"])
            if not amount:
                self.assertIn("第2行", detail["problem"])
                self.assertNotIn("球头总成", str(summary))

    def test_cross_group_pick_follows_the_new_component_in_both_directions(self):
        url = self.arm()
        updated = self.save(url, self.pick(url, "ball"))
        self.assertEqual(updated["items"][1]["category"], "球头组件")
        self.assert_quotes("14", "19")
        updated = self.save(url, self.pick(url, "bushing"))
        self.assertEqual(updated["items"][1]["category"], "衬套组件")
        self.assert_quotes("22", "11")

    def test_unconfirmed_mismatch_cannot_be_saved_or_previewed(self):
        url = self.arm("球头组件", reference="ball")
        before = self.service.get(url.split("/")[-1])
        body = self.editor(url, 'enter(1,"衬套组件");')
        body["items"][1].pop("confirm_component_use")
        for target in ("/costs/preview", url):
            self.post(target, body, 422)
        self.assertEqual(self.service.get(before["id"]), before)
        self.assert_quotes("14", "19")

    def test_same_group_custom_category_is_preserved_but_copy_replacement_changes_group(self):
        self.admin.change("create", {"name": "客户胶芯", "group_key": "衬套组件"}, actor="qa")
        url = self.arm("客户胶芯")
        first = self.save(url, self.pick(url, "bushing"))
        self.assertEqual(first["items"][1]["category"], "客户胶芯")
        self.assertEqual(first["items"][1]["category_group"], "衬套组件")
        self.assert_quotes("22", "11")
        code = self.code + "-COPY"
        copy = self.pick("/costs/new?copy=" + first["id"], "ball", f'record.code="{code}";')
        saved = self.post("/costs/new", copy, 201)["record"]
        self.assertEqual(saved["items"][1]["category"], "球头组件")
        self.assert_quotes("14", "19", code=code)
        self.assertEqual(self.service.get(first["id"]), first)

    def test_explicit_special_use_is_bound_to_this_source_and_category(self):
        url = self.arm("球头组件", reference="ball")
        chosen = self.save(url, self.editor(url, 'enter(1,"衬套组件");'))
        self.assert_quotes("22", "11")
        self.save(url, self.editor(url, 'items[1].remark="核实";'))
        self.assert_quotes("22", "11")
        snap = CostingTransferService(self.service.db_path).export_snapshot()
        self.assertNotIn("confirm_component_use", json.dumps(snap))
        self.assertEqual(self.service.get(chosen["id"])["items"][1]["category"], "衬套组件")
        self.save(url, self.pick(url, "bushing"))
        self.assert_quotes("22", "11")
        self.save(url, self.pick(url, "ball"))
        self.assert_quotes("14", "19")

    def test_confirmed_weld_use_overrides_assembly_name_even_after_transfer(self):
        url = self.arm("球头组件", reference="ball")
        self.save(url, self.editor(url, 'enter(1,"焊接组件");'))
        self.assert_quotes("22", "19", weld="18")
        self.save(url, self.pick(url, "ball"))
        self.assert_quotes("22", "19", weld="18")
        snapshot = CostingTransferService(self.service.db_path).export_snapshot()
        with TemporaryDirectory() as directory:
            target = Path(directory) / "target.sqlite3"
            connect(target).close()
            transfer = CostingTransferService(target)
            transfer.apply(snapshot, actor="qa", expected_digest=snapshot["digest"])
            self.assertEqual(transfer.export_snapshot(), snapshot)
            self.assert_quotes("22", "19", weld="18", service=CostingService(target))
        self.save(url, self.pick(url, "bushing"))
        self.assert_quotes("22", "11")

    def test_copy_requires_new_confirmation_of_special_use_without_guessing_from_the_name(self):
        url = self.arm("球头组件", reference="ball")
        original = self.save(url, self.editor(url, 'enter(1,"焊接组件");'))
        self.assert_quotes("22", "19", weld="18")
        copy = "/costs/new?copy=" + original["id"]
        draft = self.editor(copy, f'record.code="{self.code}-COPY";')
        self.assertEqual(draft["items"][1]["category"], "")
        self.assertNotIn("confirm_component_use", draft["items"][1])
        preview = self.post("/costs/preview", draft)["record"]
        self.assertEqual(preview["status"], "draft")
        self.assertIsNone(preview["minimum_tax_price"])
        self.assertIsNone(preview["manufacturing_cost"])
        self.post("/costs/new", draft, 422)
        for label, suffix, ball, weld in (("焊接组件", "-W", "22", "18"), ("球头组件", "-B", "14", "10")):
            code = self.code + suffix
            confirmed = self.editor(copy, f'record.code="{code}"; enter(1,"{label}");')
            result = self.post("/costs/new", confirmed, 201)["record"]
            self.assertNotEqual(result["items"][1]["id"], original["items"][1]["id"])
            self.assert_quotes(ball, "19", code=code, weld=weld)
        self.assertEqual(self.service.get(original["id"]), original)

    def test_actual_component_is_never_a_delivery_cost_even_if_named_by_its_number(self):
        for i, name in enumerate(("球头总成", "悬挂球头总成", "BJ1001")):
            code = self.code + "-C" + str(i)
            self.service.create({"kind": "ball", "code": code, "name": name,
                                 "items": [{"category": "球头组件", "name": "球座", "amount": "8"}]}, actor="qa")
            self.parts["ball"], = self.service.lookup_prices(code)
            base = self.service.create({"kind": "ball", "code": self.code + "-D" + str(i),
                                        "items": [{"category": "球头组件", "name": "球销", "amount": "9"},
                                                  {"category": "外包装", "name": "纸箱", "amount": "1"}]}, actor="qa")
            url = "/costs/" + base["id"]
            for group in ("外包装", "内包装", "成品运费", "包装公共工费"):
                bad = self.pick(url, "ball", f'enter(1,"{group}");')
                for target in ("/costs/preview", url):
                    self.post(target, bad, 422)
            self.assertEqual(self.service.get(base["id"]), base)
            updated = self.save(url, self.pick(url, "ball", 'enter(1,"球头组件");'))
            self.assertEqual(updated["net_cost"], "17")
            self.assertEqual(self.service.lookup_prices(base["code"])[0]["unit_price"], "17")
            self.assert_parent_cost(base["code"], "34")

    def assert_parent_cost(self, code, expected):
        candidate, = self.service.lookup_prices(code)
        parent = self.service.create({"code": "TOP-" + code, "items": [
            {"name": candidate["name"], "product_code": code, "category": "球头组件",
             "cost_source": candidate["cost_source"], "unit_price": candidate["unit_price"],
             "picked_price_fraction": candidate.get("unit_price_fraction"),
             "mode": "unit", "quantity": "2"}]}, actor="qa")
        self.assertEqual(parent["net_cost"], expected)

    def test_manual_split_controls_what_the_parent_references(self):
        code = self.code + "-SPLIT"
        first = {"category": "球头组件", "name": "球销", "amount": "10"}
        data = {"kind": "ball", "code": code, "items": [first, {
            "category": "成品运费", "name": "外箱+电泳+成品运费", "mode": "estimate", "amount": "7"}]}
        preview = self.post("/costs/preview", data, 200)
        self.assertEqual(preview["record"]["net_cost"], "17")
        self.assertEqual(manufacturing_cost(preview["record"]), "10")
        self.assertEqual(self.service.lookup_prices(code), [])
        data["items"] = [first, {"category": "外包装", "name": "纸箱", "amount": "1"},
                         {"category": "球头组件", "name": "电泳", "amount": "4"},
                         {"category": "成品运费", "name": "运费", "amount": "2"}]
        self.assertEqual(self.post("/costs/new", data, 201)["record"]["net_cost"], "17")
        self.assert_parent_cost(code, "28")
