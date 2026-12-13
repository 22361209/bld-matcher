"""Category safeguards for grade-wide price updates and historical cost-line maintenance."""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from app.database import connect
from app.modules.costing.category_service import CategoryService
from app.modules.costing.domain import CostingConflict
from app.modules.costing.material_prices import MaterialPriceService
from app.modules.costing.repository import initialize_costing_database
from app.modules.costing.service import CostingService
from app.modules.costing.transfer_service import CostingTransferService
from app.modules.materials.item_store import get_material_item, upsert_material_item


def weighted(category, name, **fields):
    return {"name": name, "category": category, "mode": "weight", "product_code": "P1",
            "unit_price": "3", "processing_fee": "1", "quantity": "2", "weight": "4", **fields}


class MaterialCategorySafetyTest(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "costs.sqlite3"
        self.costs = CostingService(self.path)
        connection = connect(self.path)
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

    def test_same_code_updates_only_stamped_parts_across_standard_and_custom_groups(self):
        directory = CategoryService(self.path)
        fees = [("外包装", "装箱物料", "珍珠棉"), ("内包装", "装袋物料", "PE袋"),
                ("本体表面处理", "本体喷涂", "喷塑"), ("成品运费", "送货支出", "出货"),
                ("包装公共工费", "共用装箱", "人工")]
        rows = []
        for group, custom, name in fees:
            directory.change("create", {"name": custom, "group_key": group}, actor="qa")
            rows.extend([weighted(group, name), weighted(custom, name)])
        rows.extend(weighted(group, name) for group, name in (
            ("焊接组件", "主板"), ("衬套组件", "冲压支架"), ("球头组件", "冲压片")))
        before = self.costs.create({"code": "K8057LA", "items": rows}, actor="qa")
        preview = self.prices.preview(self.change)
        self.assertEqual(self.costs.get(before["id"]), before)
        self.prices.apply(self.change, preview["digest"], actor="qa")
        after = self.costs.get(before["id"])
        self.assertEqual([item["unit_price"] for item in after["items"]], ["3"] * 10 + ["5.123"] * 3)
        self.assertEqual(after["items"][:10], before["items"][:10])
        self.assertEqual([item["line_total"] for item in after["items"][10:]], ["42.984"] * 3)
        self.assertEqual((preview["matched"], preview["updated_rows"], preview["reviews"]), (3, 3, []))
        self.assertEqual([row["position"] for row in preview["details"][0]["rows"]], [11, 12, 13])
        self.assertEqual(self.prices.catalog()["counts"]["SPHC"], 3)
        self.assertEqual(self.costs.revisions(before["id"])[0]["before"], before)

    def test_weight_source_cannot_override_expenses_tubes_or_manual_fee_assignments(self):
        tube = {**self.stamp, "kind": "tube", "pieces": None, "net_weight": None, "scrap_weight": None}
        fees = [
            weighted("装箱物料", "珍珠棉", category_id="a" * 32, category_group="外包装", weight_source=self.stamp),
            weighted("本体表面处理", "喷塑", weight_source=self.stamp),
            weighted("管件", "焊接管", weight_source=self.stamp),
            weighted("焊接组件", "主板", weight_source=tube),
            *(weighted("旧明细", "工序", quote_role=role, weight_source=self.stamp)
              for role in ("ecoat", "inner", "outer", "packing_mixed", "packing_shared", "freight")),
        ]
        parts = [
            weighted("衬套", "冲压支架", weight_source=self.stamp),
            weighted("管件", "冲压支架", category_id="b" * 32, category_group="衬套组件"),
        ]
        before = self.costs.create({"code": "K8057LA", "items": fees + parts}, actor="qa", source="excel")
        preview = self.prices.preview(self.change)
        self.prices.apply(self.change, preview["digest"], actor="qa")
        saved = self.costs.get(before["id"])
        self.assertEqual([item["unit_price"] for item in saved["items"]], ["3"] * len(fees) + ["5.123"] * 2)
        self.assertEqual(saved["items"][:-2], before["items"][:-2])
        self.assertEqual([row["evidence"] for row in preview["details"][0]["rows"]], ["已确认取重来源", "唯一材料编码"])
        self.assertEqual(saved["items"][-1]["category_group"], "衬套组件")
        self.assertEqual(saved["items"][-1]["category_id"], "b" * 32)

    def test_identifiable_old_packaging_and_delivery_lines_inside_a_component_are_not_stampings(self):
        fees = [weighted("球头1", name) for name in
                ("内袋", "内盒", "外箱", "客户快递费", "内盒+外箱", "供应商快递费", "配送费", "喷塑")]
        fees.extend([weighted("管件", "管料"), weighted("球头1", "外箱", weight_source=self.stamp)])
        before = self.costs.create({"code": "K8057LA", "items": fees}, actor="qa", source="excel")
        preview = self.prices.preview(self.change)
        self.assertEqual((preview["matched"], preview["updated_rows"], preview["reviews"]), (0, 0, []))
        with self.assertRaises(CostingConflict):
            self.prices.apply(self.change, preview["digest"], actor="qa")
        self.assertEqual(self.costs.get(before["id"]), before)

    def test_mixed_pair_blocks_both_members_and_a_stale_preview_cannot_update_either_side(self):
        pairs = []
        for code, kind in (("K8057LA", "shared"), ("K8057LB", "handed")):
            row = weighted("焊接组件", "主板", pair_kind=kind, peer_product_code="P1")
            left = self.costs.create({"code": code, "create_pair": True, "items": [row]}, actor="qa")
            pairs.append((left["id"], left["pair"]["peer_id"]))
        stale = self.prices.preview(self.change)
        self.assertEqual(stale["updated_rows"], 4)
        for _, peer_id in pairs:
            right = self.costs.get(peer_id)
            row = {**right["items"][0], "name": "出货", "category": "成品运费"}
            self.costs.update(peer_id, {"items": [row], "peer_version": 1}, expected_version=1, actor="qa")
        before = [self.costs.get(key) for pair in pairs for key in pair]
        with self.assertRaises(CostingConflict):
            self.prices.apply(self.change, stale["digest"], actor="qa")
        preview = self.prices.preview(self.change)
        self.assertEqual((preview["matched"], preview["updated_rows"], len(preview["blocked"])), (2, 0, 2))
        with self.assertRaises(CostingConflict):
            self.prices.apply(self.change, preview["digest"], actor="qa")
        independent = self.costs.create({"code": "A", "items": [weighted("焊接组件", "主板")]}, actor="qa")
        preview = self.prices.preview(self.change)
        self.assertEqual((preview["updated_rows"], len(preview["blocked"])), (1, 2))
        self.prices.apply(self.change, preview["digest"], actor="qa")
        self.assertEqual(self.costs.get(independent["id"])["items"][0]["unit_price"], "5.123")
        self.assertEqual([self.costs.get(key) for pair in pairs for key in pair], before)

    def test_transferred_rows_keep_identity_and_use_their_pricing_group_for_maintenance(self):
        source = self.path.with_name("trial.sqlite3")
        initialize_costing_database(source)
        rows = []
        for group, custom, name, key in (
            ("本体表面处理", "本体喷涂", "工序1", "a"),
            ("外包装", "装箱物料", "珍珠棉", "b"),
            ("内包装", "装袋物料", "PE袋", "c"),
            ("外包装", "装箱物料", "31×21×23", "b"),
        ):
            rows.extend([{"name": name, "category": group, "amount": "1"},
                         {"name": name, "category": custom, "category_id": key * 32,
                          "category_group": group, "amount": "1"}])
        rows.append({**rows[1], "material_attribute": "自制"})
        rows.append({"name": "支架 XB1234", "category": "外包装旧称", "category_group": "焊接组件",
                     "category_id": "d" * 32, "amount": "2"})
        before = CostingService(source).create({"code": "K8057LA", "items": rows}, actor="qa", source="excel")
        package = CostingTransferService(source).export_snapshot()
        self.assertEqual(package["format_version"], 5)
        CostingTransferService(self.path).apply(package, actor="qa", expected_digest=package["digest"])
        preview = self.costs.preview_line_codes()
        self.assertEqual(self.costs.get(before["id"]), before)
        self.assertEqual(self.costs.apply_line_codes(preview["digest"], actor="qa"), preview)
        saved = self.costs.get(before["id"])
        self.assertEqual([item["material_attribute"] for item in saved["items"]],
                         ["委外加工"] * 2 + ["外购"] * 6 + ["自制"] * 2)
        self.assertEqual(preview["attributes"], {"委外加工": 2, "外购": 6, "自制": 1})
        self.assertEqual((preview["cartons"], preview["codes"]), (2, 1))
        for item in saved["items"][6:8]:
            self.assertEqual((item["name"], item["product_code"]), ("纸箱", "31×21×23"))
        self.assertEqual(saved["items"][-1]["product_code"], "XB1234")
        for old, new in zip(before["items"], saved["items"], strict=True):
            for key in ("category", "category_id", "category_group", "id", "line_total"):
                self.assertEqual(old.get(key), new.get(key))
        self.assertEqual(saved["net_cost"], before["net_cost"])
        self.assertEqual(self.costs.revisions(before["id"])[0]["before"], before)
        self.assertEqual(self.costs.preview_line_codes()["items"], 0)
