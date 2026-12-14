"""Each supply scope totals the selected lines and applies their scrap deduction once."""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from app.database import connect
from app.modules.costing.cost_basis import manufacturing_cost
from app.modules.costing.domain import calculate_cost
from app.modules.costing.quote_scenarios import Scope, scope_quote
from app.modules.costing.service import CostingService


def line(category, name, amount):
    return {"category": category, "name": name, "amount": amount}


def bare(stage="finished"):
    return Scope(stage=stage, ecoat=False, inner=False, outer=False, freight=False)


class ScopeCreditTest(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "main.sqlite3"
        connect(path).close()
        self.costs = CostingService(path)

    def test_zero_deductions_use_details_in_all_stages_and_list_views(self):
        for net, minimum in (("23", "31.63"), ("0", "0"), ("10", "13.75")):
            code = "P" + net
            record = self.costs.create({"code": code, "suggested_tax_price_override": "50", "items": [
                line("焊接组件", "主板", net), line("球头组件", "球头", "0"),
                line("衬套组件", "衬套", "0"), line("成品运费", "成品运费", "0"),
            ]}, actor="核算")
            for stage in ("finished", "without_ball", "without_bushing", "weld"):
                with self.subTest(net=net, stage=stage):
                    scope = bare(stage)
                    detail = self.costs.list(q=code, quote_scope=scope)["quotes"][code]
                    public = self.costs.list(q=code, quote_scope=scope, summary_only=True)["quotes"][code]
                    self.assertEqual((detail["net_cost"], detail["minimum_tax_price"]), (net, minimum))
                    self.assertEqual(public["minimum_tax_price"], minimum)
                    self.assertNotIn("net_cost", public)
            self.assertEqual(manufacturing_cost(record), net)
            self.assertEqual((record["minimum_tax_price"], record["suggested_tax_price"]), (minimum, "50"))
            self.assertEqual(self.costs.get(record["id"]), record)

    def test_stale_whole_sheet_totals_are_never_reused_even_after_removing_zero(self):
        for price in ("0", "0.01", "", None):
            record = calculate_cost({"code": "K1", "items": [
                line("焊接组件", "主板", "10"), line("球头组件", "球头", price)]})
            record.update(net_cost="23", minimum_tax_price="31.63")
            for stage in ("without_ball", "weld"):
                result = scope_quote(record, bare(stage), details=True)
                self.assertEqual((result["net_cost"], result["minimum_tax_price"]), ("10", "13.75"), price)
            self.assertEqual(scope_quote(record, bare(), details=True)["minimum_tax_price"],
                             {"0": "13.75", "0.01": "13.77"}.get(price))

    def test_free_stamping_still_contributes_scrap_when_included(self):
        # A free stamped part still contributed 2 yuan of scrap to the full sheet.
        record = calculate_cost({"code": "K2", "scrap_mode": "auto", "items": [
            line("焊接组件", "主板", "10"),
            {"name": "冲压支架", "category": "衬套组件", "product_code": "A1", "mode": "weight",
             "unit_price": "0", "quantity": "1", "weight_source": {
                 "kind": "stamping", "source_id": "steel", "name": "冲压支架", "product_code": "A1",
                 "spec": "S", "model": "K2", "pieces": "1", "gross_weight": "2.5",
                 "net_weight": "1", "scrap_weight": "1.5"}},
        ]})
        self.assertEqual((record["scrap_credit"], record["net_cost"]), ("2", "8"))
        self.assertEqual(scope_quote(record, bare(), details=True)["minimum_tax_price"], "11")
        for stage in ("without_bushing", "weld"):
            q = scope_quote(record, bare(stage), details=True)
            self.assertEqual((q["net_cost"], q["scrap_credit"], q["minimum_tax_price"]), ("10", "0", "13.75"))

    def test_dropped_stamping_recalculates_auto_credit_and_blocks_nonzero_manual_credit(self):
        def stamp(category, code, weight):
            return {"name": "冲压支架", "category": category, "product_code": code, "mode": "weight",
                    "unit_price": "4", "quantity": "1", "weight_source": {
                        "kind": "stamping", "source_id": code, "name": "冲压支架", "product_code": code,
                        "spec": "S", "model": "M1", "pieces": "1", "gross_weight": str(weight + 1),
                        "net_weight": "1", "scrap_weight": str(weight)}}

        rows = [stamp("焊接组件", "A1", 2), stamp("衬套组件", "B1", 1), line("成品运费", "运费", "4")]
        for override, credit, weld in [(None, "5", "9"), ("5", "5", None), ("0", "0", "12")]:
            sheet = calculate_cost({"code": "M1", "items": rows, "scrap_credit_override": override})
            self.assertEqual(sheet["scrap_credit"], credit)
            self.assertEqual(manufacturing_cost(sheet), "20" if credit == "0" else "15")
            for stage in ("weld", "without_bushing"):
                result = scope_quote(sheet, bare(stage), details=True)
                self.assertEqual(result["net_cost"], weld)
                if weld is None:
                    self.assertIn("废料抵减", result["problem"])
                    self.assertIsNone(scope_quote(sheet, bare(stage), details=False)["minimum_tax_price"])
