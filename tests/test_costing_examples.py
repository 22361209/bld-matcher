"""Exercise the reviewed amount examples through actual saves and re-opened sheets."""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from app.database import connect
from app.modules.costing.cost_basis import manufacturing_cost
from app.modules.costing.cost_refresh import CostRefreshService
from app.modules.costing.parts_service import PartsService
from app.modules.costing.quote_scenarios import Scope, scope_quote
from app.modules.costing.service import CostingService
from app.modules.costing.values import CostingValidationError
from app.modules.tubes.cost_service import TubeCostService
from app.modules.tubes.repository import TubeUnitOfWork
from app.modules.tubes.service import TubeService
from tests.costing_examples import EXAMPLES


def line(group, name, amount, **fields):
    return dict(category=group, name=name, amount=amount, **fields)


def stamp(weight, net, scrap, price, quantity, group="焊接组件"):
    return dict(name="主板", category=group, product_code="KA1001", mode="weight",
                quantity=quantity, unit_price=price, weight=weight, weight_source=dict(
                    kind="stamping", source_id="qa-steel", model="1001", name="主板", spec="2 mm",
                    product_code="KA1001", gross_weight=weight, net_weight=net, scrap_weight=scrap, pieces="1"))


class CostingExamplesTest(TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "examples.sqlite3"
        connect(self.path).close()
        self.costs = CostingService(self.path)
        self.refresh = CostRefreshService(self.costs)
        self.verified_samples = set()

    def check(self, example, *values):
        self.assertEqual(values, EXAMPLES[example], example)
        self.verified_samples.add(example)

    def create(self, code, kind, *rows, **header):
        sheet = self.costs.create(dict(code=code, kind=kind, items=list(rows), **header), actor="核算")
        self.assertEqual(self.costs.get(sheet["id"]), sheet)
        return sheet

    def update(self, sheet, *rows, **header):
        if rows:
            header["items"] = list(rows)
        return self.costs.update(sheet["id"], header, expected_version=sheet["version"], actor="核算")

    def select(self, code, quantity, source="component", group="球头组件"):
        row, = [r for r in self.costs.lookup_prices(code)
                if r["code"] == code and r["cost_source"]["kind"] == source]
        return {"category": group, "product_code": code, "quantity": quantity, "mode": "unit",
                "picked_price_fraction": row.get("unit_price_fraction"),
                **{k: row[k] for k in ("name", "unit_price", "supplier", "material_attribute", "cost_source")}}

    def check_parent(self, example, sheet):
        group = "球头组件" if sheet["kind"] == "ball" else "衬套组件"
        row = self.select(sheet["code"], "2", group=group)
        self.assertEqual(row["cost_source"]["id"], sheet["id"])
        parent = self.create(f'ARM-{sheet["code"]}-{sheet["version"]}', "arm", row)
        self.check(example, sheet["net_cost"], manufacturing_cost(sheet), parent["net_cost"])

    def test_component_prices_exclude_only_delivery(self):
        def delivery(carton, labor, freight):
            return [line("外包装", "外箱", carton), line("包装公共工费", "装箱工费", labor),
                    line("成品运费", "运费", freight)]

        body = line("球头组件", "球销", "12.50")
        ball = self.create("BJ100", "ball", body, *delivery("1", ".50", "2"))
        self.check_parent("球头制造12.50加外箱1包装工费0.50运费2", ball)
        ball = self.update(ball, body, *delivery("1", ".50", "3"))
        self.check_parent("只把运费改为3", ball)
        ball = self.update(ball, body, *delivery("0", "0", "0"))
        self.check_parent("球头交付全零", ball)
        self.check_parent("球头未列交付", self.update(ball, body))

        child = self.create("BJ101", "ball", line("球头组件", "球销", "10"),
                            line("球头组件", "电泳", "4"), line("外包装", "外箱", "1"), line("成品运费", "运费", "2"))
        self.check_parent("球销10自身电泳4外箱1运费2", child)
        self.create("BJ102", "ball", line("球头组件", "球座", "8"), name="悬挂球头总成")
        nested = self.create("BJ103", "ball", line("球头组件", "球销", "9"), self.select("BJ102", "1"))
        self.check_parent("球销9加有制造来源的组件8", nested)

    def test_bushing_owns_its_processes_and_scrap_is_deducted_once(self):
        sheet = self.create("BX100", "bushing", stamp("2", "1.25", ".75", "2.5", "1", "衬套组件"),
                            line("衬套组件", "内管", "3"), line("衬套组件", "橡胶件", "3"),
                            line("衬套组件", "焊接工费", "1"), line("衬套组件", "电泳", "1"),
                            line("外包装", "外箱", "1"), line("包装公共工费", "装箱工费", ".5"),
                            line("成品运费", "运费", "2"))
        self.assertEqual((sheet["scrap_credit"], sheet["minimum_tax_price"]), ("0.5", "22"))
        self.check_parent("衬套制造13抵减0.5交付3.5", sheet)

    def test_purchase_name_does_not_change_its_outer_packaging_assignment(self):
        parts = PartsService(self.path)
        supplier = parts.save_supplier({"name": "甲厂"}, actor="采购")["id"]
        parts.save(dict(code="BS23", name="球座", supplier_id=supplier,
                        price={"supplier_id": supplier, "unit_price": "2.30"}), actor="采购")
        row = self.select("BS23", "1", source="part", group="外包装")
        self.assertEqual(row["name"], "球座")
        original = self.create("ARM23", "arm", line("焊接组件", "主板", "10"), row)
        body, packaging = original["items"]
        renamed = self.update(original, body, dict(packaging, name="电泳+运费"))
        self.assertEqual(renamed["items"][1]["name"], "电泳+运费")
        for record in (original, self.costs.get(renamed["id"])):
            self.assertEqual(record["items"][1]["cost_source"], row["cost_source"])
            self.assertEqual(record["items"][1]["category"], "外包装")
            include = scope_quote(record, Scope(ecoat=False, inner=False, freight=False), details=True)
            exclude = scope_quote(record, Scope(ecoat=False, inner=False, outer=False, freight=False), details=True)
            self.assertEqual(include["net_cost"], record["net_cost"])
            self.check("主板10外包装外购球座2.30改名后仍按外包装",
                       record["net_cost"], exclude["net_cost"], manufacturing_cost(record))

    def test_quoted_options_match_independent_allocations(self):
        def options(sheet, first, second):
            for a, b in ((True, True), (True, False), (False, True), (False, False)):
                scope = Scope(**{first: a, second: b})
                yield scope_quote(sheet, scope, details=True)["net_cost"]

        body = line("球头组件", "球销", "10")
        estimates = self.create("EX1", "ball", body, line("外包装", "外箱", "1.20", mode="estimate"),
                                line("成品运费", "运费", "1.80", mode="estimate"))
        plan = self.refresh.confirm(self.refresh.preview()["token"], actor="核算")
        self.assertEqual(plan["estimates"], 2)
        self.assertEqual(self.costs.get(estimates["id"]), estimates)
        self.check("无编码暂估外箱1.20运费1.80搭配10元球销", *options(estimates, "outer", "freight"))

        shared = self.create("EX2", "ball", body, line("包装公共工费", "装箱工费", "1"))
        self.check("共用包装工费1搭配10元球销", *options(shared, "inner", "outer"))

    def test_weld_scope_and_carton_precision(self):
        sheet = self.create("ARM", "arm", line("焊接组件", "加强板", "10"), line("焊接组件", "主板", "5"),
                            line("成品总装", "总装工费", "2"), line("球头组件", "球头", "5"))
        weld = scope_quote(sheet, Scope("weld", False, False, False, False), details=True)
        self.check("加强板10主板5总装2球头5的整件与焊接件及焊接最低含税",
                   sheet["net_cost"], weld["net_cost"], weld["minimum_tax_price"])
        box = dict(category="外包装", name="纸箱", mode="package", product_code="0012", spec="40×30×20 cm",
                   unit_price="8", units_per_box="11", strap_rate="0")
        saved = self.create("ARM02", "arm", line("焊接组件", "主板", "80"), box)
        row = self.costs.get(saved["id"])["items"][1]
        self.check("固定80加纸箱8装11只的最低含税", saved["minimum_tax_price"],
                   row["product_code"], row["spec"], row["units_per_box"])

    def test_stamp_quantities_and_approval(self):
        sheet = self.create("ARM", "arm", stamp("4.71", "3", "1.71", "5", "2"))
        self.check("主板下料4.71净重3用量2原价5", sheet["scrap_credit"], sheet["net_cost"], sheet["minimum_tax_price"])
        approved = self.update(sheet, approved_cost="9", scrap_credit_override="0")
        self.check("核定9人工抵减0不改制造价", approved["scrap_credit"], approved["net_cost"], manufacturing_cost(approved))
        updated = self.create("ARM02", "arm", stamp("4.71", "3", "1.71", "9", "2"))
        self.check("主板下料4.71净重3用量2新价9", updated["scrap_credit"], updated["net_cost"], updated["minimum_tax_price"])

    def test_cyclic_references_are_not_quotable(self):
        ball = self.create("A", "ball", line("球头组件", "球销", "2"))
        bush = self.create("B", "bushing", self.select("A", "3"))
        row = self.select("B", "5", group="衬套组件")
        with self.assertRaises(CostingValidationError) as preview:
            self.costs.preview({"items": [row]}, previous=ball)
        with self.assertRaises(CostingValidationError) as save:
            self.update(ball, row)
        self.assertEqual(self.costs.get(ball["id"]), ball)
        self.check("子单2元三件后反向引用五件", bush["net_cost"], preview.exception.field, save.exception.field,
                   len(self.costs.revisions(ball["id"])))

    def test_equal_codes_and_equal_prices_do_not_alias_sources(self):
        code = "KG1001"
        parts = PartsService(self.path)
        supplier = parts.save_supplier({"name": "甲厂"}, actor="采购")["id"]
        part = dict(code=code, name="球座", supplier_id=supplier)

        def purchase(price):
            record = parts.save(dict(part, price={"supplier_id": supplier, "unit_price": price}), actor="采购")
            part.update(id=record["id"], version=record["version"])

        tubes = TubeService(lambda: TubeUnitOfWork(self.path))
        tube = tubes.save(dict(code=code, tube_type="普通管", spec_text="Φ25×2×12",
                               weight_mode="manual", weight_kg=".2"), actor="采购")
        pricing = TubeCostService(tubes.unit_of_work_factory)

        def tube_price(price):
            pricing.save(tube, dict(pricing.get(tube), material_attribute="外购", purchase_price=price), actor="采购")

        purchase("7")
        tube_price("7")
        ball = self.create(code, "ball", line("球头组件", "球座", "7"))
        sources = ("part", "tube", "component")
        sheets = [self.create(f"Q{i}", "arm", self.select(code, "3", kind)) for i, kind in enumerate(sources)]
        identities = [sheet["items"][0]["cost_source"] for sheet in sheets]

        def check_rows(example):
            rows = [self.costs.get(s["id"]) for s in sheets]
            self.assertEqual([r["items"][0]["cost_source"] for r in rows], identities)
            self.check(example, *(r["net_cost"] for r in rows))

        check_rows("同码外购管件自制各7元三件")
        for value in ("5", "0"):
            sheets = [self.update(s, dict(s["items"][0], mode="estimate", amount=value)) for s in sheets]
            self.assertEqual(self.refresh.confirm(self.refresh.preview()["token"], actor="核算")["estimates"], 3)
            check_rows("同码三种来源暂估" + value)

        sheets = [self.update(s, dict(s["items"][0], mode="unit")) for s in sheets]
        check_rows("解除暂估恢复原来源")
        purchase("8")
        tube_price("9")
        self.update(ball, line("球头组件", "球座", "10"))
        self.assertEqual([self.costs.get(s["id"]) for s in sheets], sheets)
        self.refresh.confirm(self.refresh.preview()["token"], actor="核算")
        check_rows("同码三种来源分别更新为8元9元10元")
