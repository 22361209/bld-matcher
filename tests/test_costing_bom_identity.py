"""A local BOM code cannot be recycled while it still identifies a current cost source."""
import sqlite3

from app.modules.costing.cost_refresh import CostRefreshService
from app.modules.materials.bom_query import MaterialBOM
from app.modules.materials.bom_store import install, migrate_rows, update_bom
from app.modules.materials.item_store import upsert_material_item
from tests.test_costing_editor_roundtrip import _EditorCase
from tests.test_costing_estimate_copy import _LOOKUP, _PARK, _RESTORE
from tests.test_costing_grade_identity import plate, set_price
from tests.test_costing_refresh_dependencies import reference


class CostingBomIdentityTest(_EditorCase):
    def setUp(self):
        super().setUp()
        self.material = self.code.replace("4", "P") + "-PLATE"
        self.values = dict(code=self.material, kind="冲压件", name="主板",
                           spec="2×300×1000", pieces="1", net_weight="3")

    def change(self, action, **data):
        response = self.client.post("/materials/bom/save", data={"action": action, **data}, follow_redirects=True)
        self.assertEqual(response.status_code, 200)
        return response.get_data(as_text=True)

    def database(self):
        assert self.web is not None
        return self.web.connect(self.web.DB_PATH)

    def delete(self, code):
        with self.database() as conn:
            revision = MaterialBOM(conn).delete_revision(code)
        return self.change("delete", code=code, revision=revision)

    def lookup(self):
        candidate, = self.client.get("/costs/weight-lookup", query_string={
            "code": self.material, "kind": "stamping",
        }).get_json()["candidates"]
        return candidate

    def park(self):
        snapshot = dict(kind="stamping", source_id="bom/" + self.material, product_code=self.material,
                        name="主板", model="", spec="2×300×1000", pieces="1", gross_weight="4.71",
                        net_weight="3", scrap_weight="1.71")
        parked = self.service.create({"code": self.code + "-PARKED", "items": [
            plate(mode="estimate", estimate_mode="weight", amount="8", weight="4.71",
                  product_code=self.material, estimate_weight=snapshot),
        ]}, actor="核算")
        row, = parked["items"]
        self.assertEqual(row["estimate_weight"], snapshot)
        self.assertFalse(row.get("weight_source") or row.get("grade_source"))
        return parked

    def bind_weight(self):
        option = self.lookup()
        item = plate(product_code=self.material, weight=option["gross_weight"], weight_choice=option["token"])
        record = self.post("/costs/new", {"code": self.code, "items": [item]}, 201)["record"]
        self.assertEqual(record["items"][0]["weight_source"]["source_id"], option["source_id"])
        return record

    def release(self, record):
        self.service.update(record["id"], {"items": []}, expected_version=record["version"], actor="核算")

    def test_grade_reference_blocks_bom_deletion_until_released(self):
        self.assertIn("生产 BOM 已保存", self.change("create", **self.values))
        set_price(self.service, "5.123")
        record = self.post("/costs/new", {"code": self.code, "kind": "bushing",
                                          "items": [plate(self.material)]}, 201)["record"]
        updates = CostRefreshService(self.service)
        scope = dict(record_id=record["id"], version=1)
        updates.confirm(updates.preview(**scope)["token"], actor="核算", **scope)
        child = self.service.get(record["id"])
        row, = child["items"]
        self.assertEqual(row["grade_source"]["source_id"], "bom/" + self.material)
        self.assertFalse(row.get("weight_source"))
        self.assertEqual(child["calculated_cost"], "20.492")
        self.assertEqual((child["scrap_credit"], child["net_cost"]), (None, "20.492"))
        candidate, = self.service.lookup_prices(self.code)
        self.assertEqual(candidate["unit_price"], "20.492")
        blocked = self.delete(self.material)
        self.assertIn("成本单仍在引用", blocked)
        self.assertNotIn("20.492", blocked)
        replacement = {**self.values, "spec": "2×400×1000"}
        self.assertIn("编码已存在", self.change("create", **replacement))
        self.assertEqual(self.lookup()["gross_weight"], "4.71")
        self.assertEqual(self.service.get(child["id"]), child)
        copied = self.editor("/costs/new?copy=" + child["id"], _LOOKUP + 'record.code="PARKED";' + _PARK)
        parked = self.post("/costs/new", copied, 201)["record"]
        self.release(child)
        self.assertIn("成本单仍在引用", self.delete(self.material))
        url = "/costs/" + parked["id"]
        restored = self.save(url, self.editor(url, _LOOKUP + _RESTORE))
        self.assertEqual(restored["calculated_cost"], "20.492")
        self.assertEqual((restored["scrap_credit"], restored["net_cost"]), (None, "20.492"))
        self.assertEqual(restored["items"][0]["grade_source"], row["grade_source"])
        # A material weight additionally supplies the scrap calculation.
        option = self.lookup()
        plate_row = plate(self.material, "5.123", weight=option["gross_weight"], weight_choice=option["token"])
        complete = self.post("/costs/new", {"code": self.code + "-COMPLETE", "kind": "bushing",
                                             "items": [plate_row]}, 201)["record"]
        parent = self.service.create({"code": self.code + "-PARENT", "items": [
            reference(self.service, complete["code"], "component", "2", category="衬套组件"),
        ]}, actor="核算")
        self.assertEqual((complete["net_cost"], parent["net_cost"]), ("21.70933", "43.41866"))
        self.assertNotIn(parent["code"], self.delete(self.material))
        self.release(complete)
        self.release(restored)
        self.service.create({"code": self.code + "-UNBOUND", "items": [plate(self.material)]}, actor="核算")
        self.assertIn("材料明细已删除", self.delete(self.material))
        self.assertIn("生产 BOM 已保存", self.change("create", **replacement))
        self.assertEqual(self.lookup()["gross_weight"], "6.28")

    def test_active_and_parked_weights_protect_their_source(self):
        self.assertIn("生产 BOM 已保存", self.change("create", **self.values))
        active = self.bind_weight()
        self.assertIn("成本单仍在引用", self.delete(self.material))
        with self.database() as conn:
            revision = MaterialBOM(conn).parts[self.material]["updated_at"]
        edited = {**self.values, "name": "主板复核", "revision": revision}
        self.assertIn("生产 BOM 已保存", self.change("edit", **edited))
        self.assertEqual(self.lookup()["name"], "主板复核")
        parked = self.park()
        self.release(active)
        self.assertIn("成本单仍在引用", self.delete(self.material))
        self.assertEqual(self.service.get(parked["id"]), parked)
        self.release(parked)
        self.assertIn("材料明细已删除", self.delete(self.material))

    def test_orphaned_bom_identity_cannot_be_reused(self):
        self.park()
        self.assertIn("成本单仍在引用", self.change("create", **self.values))
        self.assertIn("成本单仍在引用", self.change("create", **{**self.values, "code": self.material.lower()}))
        other = {**self.values, "code": self.material + "-OTHER"}
        self.assertIn("生产 BOM 已保存", self.change("create", **other))
        self.assertIn("成本单仍在引用", self.change("copy", source=other["code"], **self.values))
        self.assertIn("成本单仍在引用", self.change(
            "assembly_save", code=self.code, name="母件", child_code=[self.material], child_qty=["1"],
            new_name=["主板"], new_kind=["冲压件"], new_spec=["2×400×1000"], new_pieces=["1"],
        ))
        with self.database() as conn:
            self.assertNotIn(self.code, MaterialBOM(conn).parts)
            upsert_material_item(conn, {"code": self.material, "model": self.code, "part": "主板",
                                         "spec_text": "2×400×1000", "pieces": "1"})
            migrate_rows(conn)
            self.assertNotIn(self.material, MaterialBOM(conn).parts)

    def test_archived_material_identity_is_protected(self):
        with self.database() as conn:
            upsert_material_item(conn, {"code": self.material, "model": self.code, "part": "主板",
                                         "spec_text": "2×300×1000", "pieces": "1", "net_weight": "3"})
            migrate_rows(conn)
        self.assertFalse(self.lookup()["source_id"].startswith("bom/"))
        active = self.bind_weight()
        self.assertIn("成本单仍在引用", self.delete(self.material))
        self.assertIn("成本单仍在引用", self.delete(self.code))
        self.assertEqual(self.lookup()["source_id"], active["items"][0]["weight_source"]["source_id"])
        self.release(active)
        self.assertIn("材料明细已删除", self.delete(self.material))

    def test_material_only_database_can_create_and_delete(self):
        conn = sqlite3.connect(":memory:")
        self.addCleanup(conn.close)
        conn.row_factory = sqlite3.Row
        conn.execute("CREATE TABLE material_items(code TEXT, model TEXT)")
        install(conn)
        update_bom(conn, {"action": "create", **self.values})
        update_bom(conn, {"action": "delete", "code": self.material})
        self.assertIsNone(conn.execute("SELECT 1 FROM bom_parts WHERE code=?", (self.material,)).fetchone())
