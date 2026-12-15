"""Only confirmed stamping rows may use a grade rate."""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from app.database import connect
from app.modules.costing.category_service import CategoryService
from app.modules.costing.material_prices import MaterialPriceService
from app.modules.costing.domain import CostingValidationError
from app.modules.costing.service import CostingService
from app.modules.costing.transfer_service import CostingTransferService
from app.modules.materials.item_store import get_material_item, upsert_material_item
from tests.test_costing_material_prices import projected_matches


def weighted(category, name, **fields):
    return {"name": name, "category": category, "mode": "weight", "product_code": "P1",
            "unit_price": "3", "processing_fee": "1", "quantity": "2", "weight": "4", **fields}


class MaterialCategorySafetyTest(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "costs.sqlite3"
        self.costs = CostingService(self.path)
        self.connection = connection = connect(self.path)
        self.addCleanup(connection.close)
        material = upsert_material_item(connection, {
            "model": "8057", "part": "主板", "code": "P1", "spec_text": "2×30×100", "pieces": "1",
            "material_grade": "SPHC",
        })
        connection.commit()
        source = get_material_item(connection, material)
        assert source is not None
        self.stamp = {"kind": "stamping", "source_id": source["sync_id"],
                      "product_code": "P1", "name": "主板", "model": "8057", "spec": "2×30×100",
                      "gross_weight": "4", "pieces": "1", "net_weight": "3", "scrap_weight": "1"}
        self.prices = MaterialPriceService(self.costs)
        self.change = self.prices.request("SPHC", "5.123")

    def test_same_code_matches_only_stamped_parts_across_standard_and_custom_groups(self):
        directory = CategoryService(self.path)
        fees = [("外包装", "装箱物料", "珍珠棉"), ("内包装", "装袋物料", "PE袋"),
                ("本体表面处理", "本体喷涂", "喷塑"), ("成品运费", "送货支出", "出货"),
                ("包装公共工费", "共用装箱", "人工")]
        rows = []
        for group, custom, name in fees:
            directory.change("create", {"name": custom, "group_key": group}, actor="qa")
            rows.extend([weighted(group, name), weighted(custom, name)])
        rows.extend(weighted(group, name, scrap_expected=True) for group, name in (
            ("焊接组件", "主板"), ("衬套组件", "冲压支架"), ("球头组件", "冲压片")))
        before = self.costs.create({"code": "K8057LA", "items": rows}, actor="qa")
        preview = self.prices.preview(self.change)
        self.assertEqual(self.costs.get(before["id"]), before)
        self.prices.apply(self.change, preview["digest"], actor="qa")
        after = self.costs.get(before["id"])
        self.assertEqual(after, before)
        matched = projected_matches(self.connection)
        self.assertEqual([row["position"] for row, material, _ in matched if material], [11, 12, 13])
        self.assertEqual([m["material_grade"] for _, m, _ in matched if m], ["SPHC"] * 3)
        self.assertEqual([reason for _, m, reason in matched if not m], [""] * 10)
        self.assertEqual(len(self.costs.revisions(before["id"])), 1)

    def test_weight_source_cannot_override_delivery_or_surface_categories(self):
        directory = CategoryService(self.path)
        directory.change("create", {"name": "装箱物料", "group_key": "外包装"}, actor="qa")
        fees = [("装箱物料", "珍珠棉"), ("本体表面处理", "喷塑"),
                ("成品运费", "客户快递费"), ("内包装", "内盒"), ("包装公共工费", "装箱工费")]
        for group, name in fees:
            item = weighted(group, name, weight_source=self.stamp)
            with self.subTest(group=group), self.assertRaises(CostingValidationError):
                self.costs.create({"code": "K8057LA", "items": [item]}, actor="qa")
        self.assertEqual(self.costs.list()["total"], 0)

    def test_component_charges_do_not_match_stamping_prices(self):
        charges = [weighted("球头组件", name) for name in
                   ("内袋", "主板", "外箱", "客户快递费", "内盒+外箱", "配送费", "喷塑", "供应商快递费", "内管")]
        before = self.costs.create({"code": "K8057LA", "items": charges}, actor="qa")
        preview = self.prices.preview(self.change)
        self.assertEqual([(material, reason) for _, material, reason in projected_matches(self.connection)],
                         [(None, "")] * len(charges))
        self.prices.apply(self.change, preview["digest"], actor="qa")
        self.assertEqual(self.costs.get(before["id"]), before)

    def test_grade_price_change_preserves_material_and_fee_sheets(self):
        sheets = [self.costs.create({"code": code, "items": [weighted("焊接组件", "主板", scrap_expected=True)]}, actor="qa")
                  for code in ("K8057LA", "K8057LB", "K8057RA", "K8057RB")]
        self.assertEqual(len([m for _, m, _ in projected_matches(self.connection) if m]), 4)
        for sheet in sheets[2:]:
            row = {**sheet["items"][0], "name": "出货", "category": "成品运费"}
            self.costs.update(sheet["id"], {"items": [row]}, expected_version=1, actor="qa")
        before = [self.costs.get(sheet["id"]) for sheet in sheets]
        self.assertEqual([row["code"] for row, material, _ in projected_matches(self.connection) if material],
                         ["K8057LA", "K8057LB"])
        independent = self.costs.create({"code": "A", "items": [weighted("焊接组件", "主板", scrap_expected=True)]}, actor="qa")
        preview = self.prices.preview(self.change)
        self.prices.apply(self.change, preview["digest"], actor="qa")
        self.assertEqual(self.costs.get(independent["id"]), independent)
        self.assertEqual([self.costs.get(sheet["id"]) for sheet in sheets], before)

    def test_transferred_rows_retain_custom_pricing_groups_and_codes_without_local_categories(self):
        source = self.path.with_name("active.sqlite3")
        connect(source).close()
        directory = CategoryService(source)
        directory.change("create", {"name": "装箱物料", "group_key": "外包装"}, actor="qa")
        directory.change("create", {"name": "耐用胶套", "group_key": "衬套组件"}, actor="qa")
        rows = [weighted("装箱物料", "珍珠棉", spec="31×21×23"), weighted("耐用胶套", "冲压支架", scrap_expected=True)]
        before = CostingService(source).create({"code": "K8057LA", "items": rows}, actor="qa")
        package = CostingTransferService(source).export_snapshot()
        self.assertEqual(package["format_version"], 8)
        CostingTransferService(self.path).apply(package, actor="qa", expected_digest=package["digest"])
        self.assertEqual(self.costs.get(before["id"]), before)
        matched = projected_matches(self.connection)
        self.assertEqual([row["position"] for row, material, _ in matched if material], [2])
        self.assertEqual([row["category_group"] for row in before["items"]], ["外包装", "衬套组件"])
        self.assertEqual(before["items"][0]["spec"], "31×21×23")
