"""Whole-sheet pricing, read-only list projections and shared manufacturing deductions."""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from app.database import connect
from app.modules.costing.cost_basis import manufacturing_cost
from app.modules.costing.domain import calculate_cost
from app.modules.costing.grid import EMPTY_FILTER_VALUE
from app.modules.costing.repository import SQLiteCostingRepository
from app.modules.costing.transfer_service import CostingTransferService
from app.modules.costing.service import CostingService


def line(category, name, amount):
    return {"category": category, "name": name, "amount": amount}


class SingleSheetTest(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "main.sqlite3"
        connect(self.path).close()
        self.costs = CostingService(self.path)

    def test_each_calculable_line_prices_independently_of_body_and_manual_suggestion(self):
        for i, row in enumerate([line("成品运费", "主板", "5"), line("外包装", "主板", "5"),
                                 line("本体表面处理", "电泳", "5"), dict(line("焊接组件", "调整", "5"), mode="adjustment"),
                                 line("焊接组件", "主板", "")]):
            code = f"ONLY{i}"
            data = dict(code=code, items=[row], suggested_tax_price_override="150", minimum_tax_price="6.88")
            preview = self.costs.preview(data)
            saved = self.costs.create(data, actor="核算")
            copied, _ = self.costs.copy_draft(saved["id"], self.costs.category_catalog())
            for r in (preview, saved, copied, self.costs.get(saved["id"]),
                      self.costs.list(q=code, summary_only=True)["records"][0]):
                expected = ("ready", "6.88", "150") if row["amount"] else ("draft", None, "150")
                self.assertEqual((r["status"], r["minimum_tax_price"], r["suggested_tax_price"]), expected)
            self.assertEqual(saved["issues"], [])
            self.assertEqual(saved["net_cost"], row["amount"] or None)
        self.assertEqual(self.costs.list(status="ready")["total"], 4)
        self.assertEqual(self.costs.list(column_filters={"minimum_price": [EMPTY_FILTER_VALUE]})["total"], 1)
        self.assertEqual(self.costs.list(column_filters={"minimum_price": ["6.88"]})["total"], 4)
        self.assertEqual(len(CostingTransferService(self.path).export_snapshot()["records"]), 5)

    def test_price_only_summary_never_loads_full_sheets_or_modifies_revisions(self):
        records = []
        for code, net, minimum in (("A", "23", "31.63"), ("B", "0", "0"), ("C", "10", "13.75")):
            record = self.costs.create({"code": code, "suggested_tax_price_override": "50", "items": [
                line("焊接组件", "主板", net), line("球头组件", "球头", "0"),
                line("衬套组件", "衬套", "0"), line("成品运费", "成品运费", "0"),
            ]}, actor="核算")
            records.append(record)
            self.assertEqual(manufacturing_cost(record), net)
            self.assertEqual((record["minimum_tax_price"], record["suggested_tax_price"]), (minimum, "50"))
        with patch.object(SQLiteCostingRepository, "get_many", side_effect=AssertionError):
            page = self.costs.list(page_size=2, page=2, summary_only=True)
        self.assertNotIn("quotes", page)
        last, = page["records"]
        self.assertNotIn("items", last)
        self.assertNotIn("_has_body", last)
        self.assertEqual((last["code"], last["minimum_tax_price"], last["suggested_tax_price"]), ("C", "13.75", "50"))
        with self.assertRaises(TypeError):
            self.costs.list(quote_scope="weld")
        for record in records:
            self.assertEqual(self.costs.get(record["id"]), record)
            self.assertEqual(len(self.costs.revisions(record["id"])), 1)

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
        self.assertEqual((manufacturing_cost(record), record["minimum_tax_price"]), ("8", "11"))

    def test_auto_and_manual_scrap_applied_once_with_delivery(self):
        def stamp(category, code, weight):
            return {"name": "冲压支架", "category": category, "product_code": code, "mode": "weight",
                    "unit_price": "4", "quantity": "1", "weight_source": {
                        "kind": "stamping", "source_id": code, "name": "冲压支架", "product_code": code,
                        "spec": "S", "model": "M1", "pieces": "1", "gross_weight": str(weight + 1),
                        "net_weight": "1", "scrap_weight": str(weight)}}

        rows = [stamp("焊接组件", "A1", 2), stamp("衬套组件", "B1", 1), line("成品运费", "运费", "4")]
        for override, credit, net, price in [(None, "5", "19", "26.13"), ("5", "5", "19", "26.13"),
                                             ("0", "0", "24", "33")]:
            sheet = calculate_cost({"code": "M1", "items": rows, "scrap_credit_override": override})
            self.assertEqual(sheet["scrap_credit"], credit)
            self.assertEqual(manufacturing_cost(sheet), "20" if credit == "0" else "15")
            self.assertEqual((sheet["net_cost"], sheet["minimum_tax_price"]), (net, price))
