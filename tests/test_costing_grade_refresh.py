"""Only explicit cost updates may apply saved steel prices to existing sheets."""
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from app.database import connect
from app.modules.costing.category_service import CategoryService
from app.modules.costing.cost_refresh import CostRefreshService
from app.modules.costing.domain import CostingConflict
from app.modules.costing.material_prices import MaterialPriceService
from app.modules.costing.service import CostingService
from app.modules.costing.transfer_service import CostingTransferService
from app.modules.costing.weight_lookup import CostWeightLookup
from app.modules.materials.item_store import get_material_item, upsert_material_item
from app.modules.materials.repository import SQLiteMaterialRepository
from tests.test_costing_material_category_safety import weighted


class GradeRefreshTest(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "costs.sqlite3"
        self.costs = CostingService(self.path)
        self.connection = connect(self.path)
        self.addCleanup(self.connection.close)
        self.material_id = self.material("P1")
        self.prices = MaterialPriceService(self.costs)
        self.set_price("5.123")
        self.refresh = CostRefreshService(self.costs)

    def material(self, code, **options):
        key = upsert_material_item(self.connection, {
            "model": "8057", "part": "主板", "code": code, "spec_text": "2×30×100", "pieces": "1", **options,
        })
        self.connection.commit()
        return key

    def set_price(self, price, grade="SPHC"):
        change = self.prices.request(grade, price)
        self.prices.apply(change, self.prices.preview(change)["digest"], actor="采购")

    def confirm(self):
        preview = self.refresh.preview()
        self.refresh.confirm(preview["token"], actor="核算")
        return preview

    def test_switching_steel_code_replaces_only_automatic_prices_before_and_after_save(self):
        self.material("C440", spec_text="2×300×1000")
        self.set_price("7", "SAPH440")
        lookup = CostWeightLookup("test", materials=SQLiteMaterialRepository(self.connection))
        candidates = [lookup.candidates(code, "stamping")[0] for code in ("P1", "C440")]
        self.costs.add_stamping_rates(candidates)
        script = """
          import fs from 'node:fs';
          import {createWeightLookup} from './static/pages/costing_weight_lookup.js';
          import {editableCostPayload} from './static/pages/costing_edit.js';
          const [row, candidates] = JSON.parse(fs.readFileSync(0, 'utf8'));
          const items = [row];
          const weights = createWeightLookup({items, notify(){},
            lookup: async code => ({candidates:candidates.filter(c => c.product_code === code)})});
          for (const candidate of candidates) {
            row.product_code = candidate.product_code;
            weights.changed(row);
            await weights.resolve(row, true);
            if (await weights.settle()) throw Error('unresolved');
          }
          console.log(JSON.stringify(editableCostPayload({items}).items));
        """

        def select(row, options):
            response = subprocess.run(
                ["node", "--input-type=module", "-e", script], input=json.dumps([row, options]), text=True,
                capture_output=True, timeout=15, cwd=Path(__file__).resolve().parents[1],
            )
            self.assertEqual(response.returncode, 0, response.stderr)
            items = json.loads(response.stdout)
            lookup.apply(items)
            return {"items": items}

        row = {"category": "焊接组件", "name": "主板", "mode": "weight", "quantity": "1"}
        inputs = {"code": "QA", "scrap_credit_override": "0"}
        draft = self.costs.preview({**inputs, **select(row, candidates)})
        first = self.costs.create({**inputs, **select(row, candidates[:1])}, actor="qa")
        prior = self.costs.get(first["id"])["items"][0]
        self.assertEqual((prior["unit_price"], prior["auto_grade_price"]), ("5.123", True))
        saved = self.costs.update(first["id"], select(prior, candidates[1:]), actor="qa", expected_version=1)
        for result in (draft, saved, self.costs.get(first["id"])):
            item = result["items"][0]
            self.assertEqual((item["weight"], item["unit_price"], item["weight_source"]["product_code"]),
                             ("4.71", "7", "C440"))
            self.assertEqual((result["net_cost"], result["minimum_tax_price"]), ("32.97", "45.34"))
        self.assertEqual(self.refresh.preview()["updated_rows"], 0)
        for price in ("0", "5.123", "9.87654"):
            manual = select({**row, "unit_price": price}, candidates)["items"][0]
            self.assertEqual(manual["unit_price"], price)
            self.assertNotIn("auto_grade_price", manual)
        package = CostingTransferService(self.path).export_snapshot()
        self.assertEqual(package["format_version"], 8)
        target = self.path.with_name("other.sqlite3")
        connect(target).close()
        CostingTransferService(target).apply(package, actor="qa", expected_digest=package["digest"])
        self.assertTrue(CostingService(target).get(first["id"])["items"][0]["auto_grade_price"])

    def test_shared_part_number_is_insufficient_to_reprice_processes_or_consumables(self):
        names = ("焊接物料", "焊丝", "焊接辅料", "磷化", "达克罗", "发黑", "阳极氧化", "硫化", "润滑脂", "橡胶", "特殊工序")
        items = [weighted("焊接组件" if i < 3 else "衬套组件", name, weight="0.2", unit_price="12",
                          processing_fee="0", quantity="1") for i, name in enumerate(names)]
        items.append(weighted("衬套组件", "冲压支架", weight="1", scrap_expected=True, processing_fee="0", quantity="1"))
        first = self.costs.create({"code": "ARM", "items": items}, actor="qa")
        for single, price in ((True, "5.123"), (False, "6")):
            before = self.costs.get(first["id"])
            if not single:
                self.set_price(price)
            args = {"record_id": first["id"], "version": before["version"]} if single else {}
            plan = self.refresh.preview(**args)
            self.assertEqual([r["name"] for r in plan["details"][0]["rows"]], ["冲压支架"])
            self.assertEqual(plan["reviews"], [])
            self.assertEqual(self.costs.get(first["id"]), before)
            self.refresh.confirm(plan["token"], actor="qa", **args)
            saved = self.costs.get(first["id"])["items"]
            self.assertEqual(saved[:-1], first["items"][:-1])
            self.assertEqual([r["line_total"] for r in saved], ["2.4"] * len(names) + [price])

    def test_shared_code_changes_only_stamped_material_not_charges(self):
        directory = CategoryService(self.path)
        rows = []
        for group, custom, name in (("外包装", "装箱物料", "珍珠棉"), ("内包装", "装袋物料", "PE袋"),
                                    ("本体表面处理", "本体喷涂", "工序1"), ("成品运费", "送货支出", "出货"),
                                    ("包装公共工费", "共用装箱", "人工")):
            directory.change("create", {"name": custom, "group_key": group}, actor="qa")
            rows.extend([weighted(group, name), weighted(custom, name)])
        rows.extend(weighted("衬套组件", name) for name in ("喷塑费", "镀锌费", "安装制造费", "冲压制造费"))
        rows.extend(weighted(group, name, scrap_expected=True) for group, name in (
            ("焊接组件", "主板"), ("衬套组件", "冲压支架"), ("球头组件", "冲压片")))
        before = self.costs.create({"code": "K8057LA", "items": rows}, actor="qa")
        preview = self.refresh.preview()
        self.assertEqual((preview["updated_models"], preview["updated_rows"], preview["reviews"]), (1, 3, []))
        self.assertEqual([row["position"] for row in preview["details"][0]["rows"]], [15, 16, 17])
        self.assertEqual(self.costs.get(before["id"]), before)
        self.refresh.confirm(preview["token"], actor="核算")
        after = self.costs.get(before["id"])
        self.assertEqual([item["unit_price"] for item in after["items"]], ["3"] * 14 + ["5.123"] * 3)
        self.assertEqual(after["items"][:14], before["items"][:14])
        self.assertEqual([item["line_total"] for item in after["items"][14:]], ["42.984"] * 3)
        self.assertEqual((after["calculated_cost"], after["scrap_credit"], after["net_cost"]),
                         ("492.952", None, "492.952"))
        revisions = self.costs.revisions(before["id"])
        self.assertEqual((len(revisions), revisions[0]["actor"]), (2, "核算"))
        self.assertEqual(revisions[0]["before"]["items"], before["items"])
        with self.assertRaises(CostingConflict):
            self.refresh.confirm(preview["token"], actor="核算")

    def test_custom_category_and_stamping_source_keep_fees_independent(self):
        source = get_material_item(self.connection, self.material_id)
        assert source
        stamp = {"kind": "stamping", "source_id": source["sync_id"], "product_code": "P1", "name": "主板",
                 "model": "8057", "spec": "2×30×100", "gross_weight": "4", "pieces": "1", "net_weight": "3",
                 "scrap_weight": "1"}
        directory = CategoryService(self.path)
        directory.change("create", {"name": "衬套钢件", "group_key": "衬套组件"}, actor="qa")
        fees = [weighted("内包装", "内盒"), weighted("外包装", "外箱"),
                weighted("成品运费", "客户快递费"), weighted("球头组件", "供应商快递费"),
                weighted("本体表面处理", "喷塑"), weighted("焊接组件", "焊接管")]
        parts = [weighted("衬套组件", "冲压支架", weight_source=stamp), weighted("衬套钢件", "冲压支架", scrap_expected=True)]
        old = self.costs.create({"code": "K8057LA", "items": fees + parts}, actor="qa")
        self.confirm()
        saved = self.costs.get(old["id"])
        self.assertEqual(saved["items"][:-2], old["items"][:-2])
        self.assertEqual([row["unit_price"] for row in saved["items"][-2:]], ["5.123"] * 2)
        self.assertEqual(saved["items"][-2]["weight_source"], stamp)
        self.assertEqual(saved["items"][-1]["category_group"], "衬套组件")
        self.assertEqual(saved["items"][-1]["category_id"], old["items"][-1]["category_id"])

    def test_fee_and_material_sheets_with_the_same_code_refresh_independently(self):
        sheets = [self.costs.create({"code": code, "items": [weighted("焊接组件", "主板", scrap_expected=True)]}, actor="qa")
                  for code in ("K8057LA", "K8057LB", "K8057RA", "K8057RB")]
        stale = self.refresh.preview()
        self.assertEqual(stale["updated_rows"], 4)
        for sheet in sheets[2:]:
            row = {**sheet["items"][0], "name": "出货", "category": "成品运费"}
            self.costs.update(sheet["id"], {"items": [row]}, expected_version=1, actor="qa")
        before = [self.costs.get(sheet["id"]) for sheet in sheets]
        with self.assertRaises(CostingConflict):
            self.refresh.confirm(stale["token"], actor="核算")
        self.assertEqual([self.costs.get(sheet["id"]) for sheet in sheets], before)
        plan = self.refresh.preview()
        self.assertEqual((plan["updated_rows"], plan["blocked"]), (2, []))
        self.assertEqual({entry["code"] for entry in plan["details"]}, {"K8057LA", "K8057LB"})
        independent = self.costs.create({"code": "A", "items": [weighted("焊接组件", "主板", scrap_expected=True)]}, actor="qa")
        mixed = self.confirm()
        self.assertEqual((mixed["updated_rows"], mixed["blocked"]), (3, []))
        self.assertEqual([self.costs.get(sheet["id"]) for sheet in sheets[2:]], before[2:])
        for sheet in sheets[:2]:
            self.assertEqual(self.costs.get(sheet["id"])["items"][0]["unit_price"], "5.123")
        self.assertEqual(self.costs.get(independent["id"])["items"][0]["unit_price"], "5.123")

    def test_different_grades_refresh_independently_but_ambiguous_materials_wait(self):
        self.material("C8057L")
        self.material("C440R")
        self.material("DUP")
        # Name and model match only the first row. Neither can break a code tie.
        self.material("DUP", model="9900", part="副板")
        self.material("GEN", model="8058", part="支架")
        self.material("C8059L", model="8059", part="主板")
        self.set_price("5.123", grade="SAPH440")
        plates = [self.costs.create({"code": code, "items": [
            weighted("焊接组件", "主板", scrap_expected=True, product_code=material),
        ]}, actor="qa") for code, material in (("K8057LA", "C8057L"), ("K8057RA", "C440R"))]
        duplicate = self.costs.create({"code": "K8057LB", "items": [
            weighted("焊接组件", "主板", scrap_expected=True, product_code="DUP"),
        ]}, actor="qa")
        by_name = [self.costs.create({"code": code, "items": [
            weighted("焊接组件", "支架", scrap_expected=True, product_code=""),
        ]}, actor="qa") for code in ("K8058RA", "K8058B")]
        # The only catalogue match is directional. A missing line code is
        # insufficient evidence even when the parent number has a side marker.
        unknown = self.costs.create({"code": "K8059RA", "items": [
            weighted("焊接组件", "主板", scrap_expected=True, product_code=""),
        ]}, actor="qa")
        result = self.confirm()
        self.assertEqual((result["updated_models"], result["updated_rows"]), (2, 2))
        self.assertEqual(result["blocked"], [])
        reasons = {r["code"]: r["reason"] for r in result["reviews"]}
        self.assertIn("多条", reasons["K8057LB"])
        self.assertIn("缺少材料编码", reasons["K8059RA"])
        self.assertEqual(self.costs.get(unknown["id"]), unknown)
        saved = [self.costs.get(sheet["id"]) for sheet in plates]
        self.assertEqual([r["version"] for r in saved], [2, 2])
        self.assertEqual([r["items"][0]["unit_price"] for r in saved], ["5.123", "5.123"])
        self.assertEqual([r["items"][0]["product_code"] for r in saved], ["C8057L", "C440R"])
        self.assertEqual(self.costs.get(duplicate["id"]), duplicate)
        for record in by_name:
            self.assertIn("缺少材料编码", reasons[record["code"]])
            self.assertEqual(self.costs.get(record["id"]), record)

    def test_inactive_confirmed_source_blocks_updates_even_with_a_live_duplicate(self):
        source = get_material_item(self.connection, self.material_id)
        assert source
        self.material("P1")
        stamp = {"kind": "stamping", "source_id": source["sync_id"], "product_code": "P1", "name": "主板",
                 "model": "8057", "spec": "2×30×100", "gross_weight": "4", "pieces": "1", "net_weight": "3",
                 "scrap_weight": "1"}
        saved = self.costs.create({"code": "K8057LA", "items": [
            weighted("焊接组件", "主板", weight_source=stamp),
        ]}, actor="qa")
        preview = self.refresh.preview()
        self.assertEqual(preview["updated_rows"], 1)
        self.material("P1", id=self.material_id, active="0")
        with self.assertRaises(CostingConflict):
            self.refresh.confirm(preview["token"], actor="核算")
        updated = self.refresh.preview()
        self.assertEqual(updated["updated_rows"], 0)
        self.assertIn("原取重材料已停用或不存在", updated["blocked"][0]["reason"])
        self.assertEqual(self.costs.get(saved["id"]), saved)

    def test_stale_grade_or_master_or_sheet_cannot_change_any_record(self):
        first, second = [self.costs.create({"code": code, "items": [weighted("焊接组件", "主板", scrap_expected=True)]}, actor="qa")
                         for code in ("A", "B")]
        stale = self.refresh.preview()
        self.set_price("6")
        with self.assertRaises(CostingConflict):
            self.refresh.confirm(stale["token"], actor="核算")
        stale = self.refresh.preview()
        self.material("P440", id=self.material_id)
        with self.assertRaises(CostingConflict):
            self.refresh.confirm(stale["token"], actor="核算")
        self.material("P1", id=self.material_id)
        stale = self.refresh.preview()
        self.costs.update(second["id"], {"remark": "核对"}, expected_version=1, actor="同事")
        with self.assertRaises(CostingConflict):
            self.refresh.confirm(stale["token"], actor="核算")
        self.assertEqual(self.costs.get(first["id"]), first)
        self.assertEqual(self.costs.get(second["id"])["items"], second["items"])
        self.confirm()
        for record in (first, second):
            self.assertEqual(self.costs.get(record["id"])["items"][0]["unit_price"], "6")

    def test_write_error_rolls_every_sheet_back(self):
        record = self.costs.create({"code": "A", "items": [weighted("焊接组件", "主板", scrap_expected=True)],
                                    "scrap_credit_override": "2", "suggested_tax_price_override": "121"},
                                   actor="qa")
        plates = [self.costs.create({"code": code, "items": [weighted("焊接组件", "主板", scrap_expected=True)]}, actor="qa")
                  for code in ("K8057LA", "K8057RA")]
        before = CostingTransferService(self.path).export_snapshot()
        save = self.costs._save_edit
        calls = []

        def fail_second(repo, old, new, actor):
            calls.append(old["code"])
            if len(calls) == 2:
                raise RuntimeError("模拟第二张修订写入失败")
            save(repo, old, new, actor)

        with patch.object(self.costs, "_save_edit", side_effect=fail_second), self.assertRaises(RuntimeError):
            self.confirm()
        self.assertEqual(len(calls), 2)
        self.assertEqual(CostingTransferService(self.path).export_snapshot(), before)
        self.confirm()
        saved = self.costs.get(record["id"])
        self.assertEqual(saved["items"][0]["line_total"], "42.984")
        self.assertEqual((saved["scrap_credit"], saved["net_cost"], saved["minimum_tax_price"], saved["suggested_tax_price"]),
                         ("2", "40.984", "56.36", "121"))
        self.assertEqual(saved["suggested_tax_price_override"], "121")
        changed = [self.costs.get(sheet["id"]) for sheet in plates]
        self.assertEqual([row["version"] for row in changed], [2, 2])
        self.assertEqual([row["items"][0]["unit_price"] for row in changed], ["5.123", "5.123"])
        self.assertEqual(changed[0]["updated_at"], changed[1]["updated_at"])
