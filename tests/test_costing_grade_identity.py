"""An explicit grade refresh must keep the material it priced, without deriving a source from a name."""
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from app.database import connect
from app.modules.costing.business_sync import current_stamping_source_ids
from app.modules.costing.cost_refresh import CostRefreshService
from app.modules.costing.domain import CostingConflict, CostingValidationError
from app.modules.costing.material_prices import MaterialPriceService
from app.modules.costing.service import CostingService
from app.modules.costing.transfer_service import CostingTransferService, snapshot_digest
from app.modules.costing.weight_lookup import CostWeightLookup
from app.modules.materials.item_store import get_material_item, upsert_material_item
from app.modules.materials.repository import SQLiteMaterialRepository
from tests.test_costing_editor_roundtrip import _EditorCase
from tests.test_costing_refresh_dependencies import reference


def set_price(costs, value):
    prices = MaterialPriceService(costs)
    request = prices.request("SPHC", value)
    prices.apply(request, prices.preview(request)["digest"], actor="采购")


def plate(product_code="", price="3", **extra):
    return {"name": "主板", "category": "衬套组件", "mode": "weight", "weight": "4",
            "product_code": product_code, "quantity": "1", "unit_price": price, "scrap_expected": True, **extra}


class GradeIdentityTest(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "source.sqlite3"
        self.conn = connect(self.path)
        self.addCleanup(self.conn.close)
        self.costs = CostingService(self.path)
        self.refresh = CostRefreshService(self.costs)
        self.original = self.material()
        self.source = {"kind": "stamping", "product_code": "P1", "source_id": self.identity(self.original)}
        set_price(self.costs, "5.123")

    def identity(self, key):
        row = get_material_item(self.conn, key)
        assert row is not None
        return row["sync_id"]

    def material(self, **changes):
        return upsert_material_item(self.conn, {"part": "主板", "model": "8057", "code": "P1",
                                               "spec_text": "2×300×1000", "pieces": "1", **changes})

    def replace(self):
        self.material(id=self.original, active="0")
        key = self.material(spec_text="2×400×1000")
        source = self.identity(key)
        self.assertNotEqual(source, self.source["source_id"])
        return source

    def child(self, code, item):
        return self.costs.create({"kind": "bushing", "code": code, "items": [item]}, actor="核算")

    def confirm(self, **scope):
        preview = self.refresh.preview(**scope)
        self.assertEqual(self.refresh.confirm(preview["token"], actor="核算", **scope), preview)
        return preview

    def test_confirmed_grade_source_blocks_replacement_and_ancestors(self):
        children = [self.child("K8057" + suffix, row) for suffix, row in (
            ("A", plate("p1")), ("B", plate("P1", name="喷塑费")), ("C", plate(product_code="P1")),
        )]
        self.assertEqual(self.confirm()["updated_rows"], 3)
        drafts = [self.costs.get(r["id"]) for r in children]
        self.assertEqual([r["calculated_cost"] for r in drafts], ["20.492"] * 3)
        self.assertEqual([r["items"][0]["grade_source"] for r in drafts], [self.source] * 3)
        # Use the entered 4 kg until a material weight is explicitly selected.
        saved = []
        lookup = CostWeightLookup("test", materials=SQLiteMaterialRepository(self.conn))
        candidate, = lookup.candidates("P1")
        for draft in drafts:
            self.assertEqual((draft["scrap_credit"], draft["net_cost"]), (None, "20.492"))
            self.assertFalse(draft["items"][0].get("weight_source"))
            component, = self.costs.lookup_prices(draft["code"])
            self.assertEqual(component["unit_price"], "20.492")
            rows = [dict(draft["items"][0], weight_choice=candidate["token"])]
            lookup.apply(rows)
            saved.append(self.costs.update(draft["id"], {"items": rows, "scrap_credit_override": "0"},
                                           expected_version=draft["version"], actor="核算"))
        self.assertEqual([r["net_cost"] for r in saved], ["24.12933"] * 3)
        parents = [self.costs.create({"code": "TOP" + r["code"], "items": [
            reference(self.costs, r["code"], "component", "2", category="衬套组件"),
        ]}, actor="核算") for r in saved]
        self.assertEqual([r["net_cost"] for r in parents], ["48.25866"] * 3)
        self.replace()
        self.material(model="8058", code="P2")
        other = self.child("OTHER", plate("P2"))
        set_price(self.costs, "9")
        for r in parents:
            detail = self.confirm(record_id=r["id"], version=1)
            # A parent alone consumes the saved child, never its replaced raw material.
            self.assertEqual((detail["updated_rows"], detail["blocked"]), (0, []))
            self.assertEqual(self.costs.get(r["id"]), r)
        for child in saved:
            direct = self.confirm(record_id=child["id"], version=child["version"])
            self.assertEqual([issue["codes"] for issue in direct["blocked"]], [child["code"]])
        plan = self.confirm()
        self.assertEqual({entry["codes"] for entry in plan["blocked"]}, {r["code"] for r in saved + parents})
        self.assertEqual((plan["updated_models"], plan["updated_rows"]), (1, 1))
        updated = self.costs.get(other["id"])
        self.assertEqual((updated["calculated_cost"], updated["net_cost"]), ("36", "36"))
        for before in saved + parents:
            self.assertEqual(self.costs.get(before["id"]), before)
            self.assertEqual(len(self.costs.revisions(before["id"])), before["version"])
        self.assertEqual([r["items"][0]["weight_source"]["source_id"] for r in saved], [self.source["source_id"]] * 3)

    def test_equal_rate_confirmation_records_identity_and_rejects_stale_preview(self):
        sheets = [self.child("K8057" + suffix, item) for suffix, item in (
            ("A", plate("P1", "5.123")), ("B", plate("P1", "5.123", name="外箱")), ("C", plate(price="5.123", product_code="p1")),
        )]
        stale = self.refresh.preview()
        self.assertEqual((stale["updated_models"], stale["updated_rows"]), (3, 3))
        for detail in stale["details"]:
            self.assertEqual((detail["old_total"], detail["new_total"]), ("20.492", "20.492"))
            self.assertEqual((detail["old_cost"], detail["new_cost"]), ("20.492", "20.492"))
            self.assertEqual(detail["rows"][0]["source"], "SPHC（首次绑定材料 P1，单价不变）")
        sheet = self.refresh.preview(record_id=sheets[0]["id"], version=1)
        self.assertEqual(sheet["details"][0]["rows"][0]["source"], "SPHC（首次绑定材料 P1，单价不变）")
        replacement = self.replace()
        with self.assertRaises(CostingConflict):
            self.refresh.confirm(stale["token"], actor="核算")
        self.assertEqual([self.costs.get(r["id"]) for r in sheets], sheets)
        self.assertEqual(self.confirm()["updated_rows"], 3)
        for sheet in sheets:
            current = self.costs.get(sheet["id"])
            row = current["items"][0]
            self.assertEqual(row["grade_source"], {**self.source, "source_id": replacement})
            self.assertTrue(row["auto_grade_price"])
            self.assertEqual({k: v for k, v in row.items() if k not in ("grade_source", "auto_grade_price")},
                             sheet["items"][0])
            self.assertEqual(current["version"], 2)
        self.assertEqual(self.confirm()["updated_rows"], 0)

    def test_source_identity_survives_transfer_and_metadata_edits(self):
        records = [self.child("K8057A", plate("p1")), self.child("K8057B", plate("p1", name="喷塑费"))]
        self.confirm()
        self.material(model="9999", code="P1")
        set_price(self.costs, "6")
        self.assertEqual(self.confirm()["updated_rows"], 2)
        for first in records:
            record = self.costs.get(first["id"])
            self.assertEqual((record["calculated_cost"], record["net_cost"]), ("24", "24"))
            row = record["items"][0]
            self.assertEqual(row["grade_source"], self.source)
            self.assertFalse(row.get("weight_source"))
            self.assertEqual(row.get("product_code"), first["items"][0].get("product_code"))
            noted = self.costs.update(first["id"], {"remark": "核实"}, expected_version=3, actor="核算")
            self.assertEqual(noted["items"], record["items"])
        snapshot = CostingTransferService(self.path).export_snapshot()
        self.assertEqual(snapshot["format_version"], 8)
        path = self.path.with_name("import.sqlite3")
        with connect(path) as conn:
            upsert_material_item(conn, {"model": "8057", "code": "P1", "part": "主板",
                                        "spec_text": "2×400×1000", "pieces": "1"})
        target = CostingService(path)
        set_price(target, "9")
        transfer = CostingTransferService(path)
        transfer.apply(snapshot, actor="接收", expected_digest=snapshot["digest"])
        self.assertEqual(transfer.export_snapshot(), snapshot)
        blocked = CostRefreshService(target).preview()
        self.assertEqual((blocked["updated_models"], len(blocked["blocked"])), (0, 2))
        bad = deepcopy(snapshot)
        for row in [*bad["records"], *(rev["after"] for rev in bad["revisions"] if rev["version"] == 4)]:
            if row["id"] == records[0]["id"]:
                row["items"][0]["grade_source"]["product_code"] = "P2"
        bad["digest"] = snapshot_digest(bad)
        with self.assertRaises(CostingValidationError):
            transfer.preview(bad)

    def test_automatic_price_without_identity_cannot_be_previewed_or_saved(self):
        for code, item in (("K8057A", plate("P1", "5.123")), ("K8057B", plate(price="5.123"))):
            body = {"code": code, "kind": "bushing", "items": [{**item, "auto_grade_price": True}]}
            with self.assertRaises(CostingValidationError):
                self.costs.preview(body)
            with self.assertRaises(CostingValidationError):
                self.costs.create(body, actor="核算")
        self.assertEqual(self.costs.list()["total"], 0)

    def test_uncoded_material_cannot_create_an_invalid_binding_at_the_same_price(self):
        self.conn.execute("UPDATE material_items SET code='' WHERE id=?", (self.original,))
        self.conn.commit()
        sheet = self.child("K8057A", plate(price="5.123"))
        plan = self.confirm()
        self.assertEqual((plan["updated_rows"], len(plan["reviews"])), (0, 1))
        self.assertEqual(self.costs.get(sheet["id"]), sheet)
        CostingTransferService(self.path).export_snapshot()

    def test_material_sync_protects_prices_and_parked_weights_but_not_released_history(self):
        self.child("K8057A", plate("P1"))
        self.confirm()
        second = self.material(model="8058", code="P2")
        parked = {"kind": "stamping", "source_id": self.identity(second),
                  "product_code": "P2", "name": "主板", "model": "8058", "spec": "2×300×1000",
                  "pieces": "1", "gross_weight": "4", "net_weight": "3", "scrap_weight": "1"}
        record = self.child("K8058A", plate(mode="estimate", estimate_mode="weight", amount="7",
                                           product_code="P2", estimate_weight=parked))
        self.assertEqual(record["items"][0]["estimate_weight"], parked)
        self.assertFalse(record["items"][0].get("grade_source"))
        self.assertEqual(current_stamping_source_ids(self.conn), {self.source["source_id"], parked["source_id"]})
        self.costs.update(record["id"], {"items": []}, actor="核算", expected_version=1)
        self.assertEqual(current_stamping_source_ids(self.conn), {self.source["source_id"]})


class GradeIdentityEditorTest(_EditorCase):
    def test_copied_rate_sources_survive_save_and_reopen(self):
        from app.modules.materials.factory import get_material_service

        materials = get_material_service()
        key = materials.save_item({"code": "P1", "model": "8057", "part": "主板",
                                   "spec_text": "2×300×1000", "pieces": "1"}, actor="007")
        set_price(self.service, "5.123")
        refresh = CostRefreshService(self.service)
        saved = []
        for code, item in (("K8057A", plate("P1")), ("K8057B", plate("p1", name="喷塑费"))):
            sheet = self.service.create({"code": code, "kind": "bushing", "items": [item]}, actor="007")
            scope = {"record_id": sheet["id"], "version": 1}
            refresh.confirm(refresh.preview(**scope)["token"], actor="007", **scope)
            url = "/costs/" + sheet["id"]
            noted = self.save(url, self.editor(url, 'record.remark="核对";'))
            source = noted["items"][0]["grade_source"]
            payload = self.editor("/costs/new?copy=" + sheet["id"], 'record.code="COPY-' + code + '";')
            self.assertTrue(payload["items"][0]["grade_choice"])
            self.assertNotIn("grade_source", payload["items"][0])
            tampered = deepcopy(payload)
            tampered["items"][0]["product_code"] = "P2"
            self.post("/costs/new", tampered, 422)
            copied = self.post("/costs/new", payload, 201)["record"]
            self.assertEqual((copied["calculated_cost"], copied["net_cost"]), ("20.492", "20.492"))
            row = copied["items"][0]
            self.assertEqual(row["grade_source"], source)
            self.assertNotIn("part_code", row)
            self.assertEqual(row.get("product_code"), item.get("product_code"))
            self.assertFalse(row.get("weight_source"))
            saved.extend((noted, copied))
        materials.deactivate_item(key, actor="007")
        materials.save_item({"code": "P1", "model": "8057", "part": "主板",
                             "spec_text": "2×400×1000", "pieces": "1"}, actor="007")
        set_price(self.service, "9")
        for sheet in saved:
            plan = refresh.preview(record_id=sheet["id"], version=sheet["version"])
            self.assertEqual((plan["updated_rows"], len(plan["blocked"])), (0, 1))
            self.assertEqual(self.service.get(sheet["id"]), sheet)
