from __future__ import annotations

import io
import json
import tarfile
import tempfile
import unittest
from pathlib import Path
from typing import TypedDict
from unittest.mock import Mock, patch

from PIL import Image
from werkzeug.datastructures import FileStorage

from app.database import connect
from app.modules.business_sync.infrastructure import BusinessSyncRepository
from app.modules.costing.detail_migration import migrate_detail_costs
from app.modules.costing.repository import SQLiteCostingRepository
from app.modules.costing.service import CostingService
from app.modules.costing.transfer_codec import read_transfer, transfer_chunks
from app.modules.costing.transfer_service import CostingTransferService, snapshot_digest
from tests.costing_examples import check_sample
from app.modules.development.document_service import DevelopmentDocumentService
from app.modules.development.file_store import DevelopmentFileStore
from app.modules.development.repository import SQLiteDevelopmentUnitOfWork
from app.modules.development.service import DevelopmentService
from app.modules.development.worksheet import default_worksheet


class PackagePreview(TypedDict):
    token: str
    manifest: dict
    summary: dict


def read_member(archive: tarfile.TarFile, name: str | tarfile.TarInfo):
    stream = archive.extractfile(name)
    assert stream is not None, f"同步包中 {name} 不是可读取的文件"
    with stream:
        return json.load(stream)


class CostingPackageTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.source = root / "source.sqlite3"
        self.target = root / "target.sqlite3"
        self.backup = root / "before.sqlite3"
        self.package = root / "business-data.tar.gz"
        self.source_images, self.target_images = root / "source-images", root / "target-images"
        self.source_images.mkdir()
        self.target_images.mkdir()
        self.source_sync = BusinessSyncRepository(self.source, allow_costing=True, image_dir=self.source_images,
                                                  development_file_dir=root / "source-files")
        self.target_sync = BusinessSyncRepository(self.target, allow_costing=True, image_dir=self.target_images,
                                                  development_file_dir=root / "target-files")
        with connect(self.source) as connection:
            connection.execute(
                """INSERT INTO products(bld_no, image_path, created_at, updated_at)
                   VALUES('QA-PART', 'data_product_images/QA-PART_1.webp', '2030-01-01', '2030-01-01')"""
            )
        Image.new("RGB", (960, 720), "blue").save(self.source_images / "QA-PART_1.webp", format="WEBP")
        with connect(self.target):
            pass
        self.costs = CostingService(self.source)
        self.sheet = self.costs.create({"code": "QA-PART", "items": [
            {"name": "测试配件", "category": "焊接组件", "product_code": "007", "spec": "12×8",
             "material_attribute": "外购", "amount": "12.34"},
        ]}, actor="测试建档")
        self.sheet = self.costs.update(self.sheet["id"], {"remark": "备注修订"}, expected_version=1, actor="测试维护")

    def export(self, *datasets, **options):
        return self.source_sync.export(output_path=self.package, selected=datasets, actor="exporter", **options)

    def preview(self) -> PackagePreview:
        preview = self.target_sync.preview(self.package)
        token, manifest, summary = (preview[key] for key in ("token", "manifest", "summary"))
        assert isinstance(token, str) and token
        assert isinstance(manifest, dict) and isinstance(summary, dict)
        return {"token": token, "manifest": manifest, "summary": summary}

    def apply(self, token, **options):
        return self.target_sync.apply(self.package, backup_path=self.backup, expected_token=token,
                                      actor="importer", selected_conflicts={}, **options)

    def test_detail_only_migration_roundtrips_the_archived_amount_without_using_it(self):
        old = self.costs.create({"code": "MIG", "items": [
            {"category": "焊接组件", "name": "本体", "amount": "95"},
            {"category": "成品运费", "name": "运费", "amount": "5"},
        ]}, actor="核算")
        # Known pre-cutover v8 values, independent of the new replay implementation.
        approved = dict(old, version=2, approved_cost="80", effective_cost="80", net_cost="80",
                        minimum_tax_price="110", suggested_tax_price="110")
        with connect(self.source) as db:
            repo = SQLiteCostingRepository(db)
            self.assertTrue(repo.update(approved, expected_version=1))
            repo.add_revision(old, approved, actor="核算", action="update")
            migrate_detail_costs(db)
        self.export("costing")
        self.assertEqual(self.apply(self.preview()["token"])["costing"]["new"], 2)
        target = CostingService(self.target)
        current = target.get(old["id"])
        migrated, archive, original = target.revisions(old["id"])
        self.assertEqual((migrated["before"], archive["after"], original["after"]), (approved, approved, old))
        self.assertNotIn("approved_cost", current)
        draft, _ = target.copy_draft(old["id"], target.category_catalog())
        self.assertNotIn("approved_cost", draft)
        saved = target.create({"code": "MIG-COPY", "items": draft["items"]}, actor="复制人", source="copy")
        self.assertEqual(self.apply(self.preview()["token"])["costing"]["unchanged"], 2)
        check_sample(self, "历史核定只留档并按明细同步", archive["after"]["minimum_tax_price"], current["net_cost"],
                     current["minimum_tax_price"], target.get(saved["id"])["minimum_tax_price"])
        snapshot = CostingTransferService(self.target).export_snapshot()
        receiver = CostingTransferService(self.target.parent / "empty.sqlite3")
        with connect(receiver.db_path):
            pass
        receiver.apply(snapshot, actor="接入", expected_digest=receiver.preview(snapshot)["digest"])
        restored = CostingService(receiver.db_path)
        self.assertEqual(restored.get(old["id"]), current)
        self.assertEqual(restored.revisions(old["id"]), target.revisions(old["id"]))

    def test_mixed_package_roundtrips_history_codes_attributes_and_structured_product_images(self):
        def development_unit_of_work():
            return SQLiteDevelopmentUnitOfWork(self.source)

        assert self.source_sync.development_file_dir is not None
        documents = DevelopmentDocumentService(development_unit_of_work, DevelopmentFileStore(self.source_sync.development_file_dir))
        project = DevelopmentService(development_unit_of_work).create_project({"core_number": "8686", "title": "同步测试"}, actor="owner")["project"]
        content = b"%PDF-1.4\nsynthetic costing sync fixture\n%%EOF"
        revision = documents.upload(project["id"], {"kind": "drawing", "number": "QA-TEST", "title": "测试图",
                                    "label": "A", "change_note": "同步测试", "state": "released"},
                                    FileStorage(stream=io.BytesIO(content), filename="fixture.pdf", content_type="application/pdf"),
                                    actor="owner", expected_version=project["version"])
        self.export("products", "costing", "development", include_images=True)
        self.assertEqual(BusinessSyncRepository.package_datasets(self.package), ("products", "costing", "development"))
        with tarfile.open(self.package) as archive:
            self.assertEqual(read_member(archive, "manifest.json")["version"], 24)
            self.assertNotIn("costing", read_member(archive, "data.json"))
            cost_wire = read_member(archive, "costing.json")
            self.assertNotIn("records", cost_wire)
            self.assertEqual(len(cost_wire["revisions"]), 2)
            self.assertTrue(all("before" not in row for row in cost_wire["revisions"]))
            self.assertEqual({row["record_id"] for row in cost_wire["revisions"]}, {self.sheet["id"]})
        preview = self.preview()
        self.assertEqual(preview["summary"]["costing"]["counts"]["new"], 1)
        self.assertEqual(self.apply(preview["token"], include_images=True)["costing"]["new"], 1)
        target = CostingService(self.target)
        self.assertEqual(target.get(self.sheet["id"]), self.sheet)
        self.assertEqual(target.revisions(self.sheet["id"]), self.costs.revisions(self.sheet["id"]))
        with connect(self.target) as connection:
            image = connection.execute("SELECT image_path FROM products WHERE bld_no='QA-PART'").fetchone()[0]
        self.assertTrue((self.target_images / Path(image).name).is_file())
        expected_file = self.target_sync.development_file_dir / project["id"] / revision["id"] / (revision["sha256"] + ".pdf")
        self.assertEqual(expected_file.read_bytes(), content)
        preview = self.preview()
        self.assertEqual(self.apply(preview["token"])["costing"]["unchanged"], 1)

    def test_current_stamping_references_protect_local_material_identity_during_sync(self):
        from app.modules.costing.cost_refresh import CostRefreshService
        from app.modules.costing.material_prices import MaterialPriceService
        from app.modules.materials.item_store import upsert_material_item

        part = {"code": "PART440", "model": "QA", "part": "主板", "spec_text": "2x100x100", "pieces": "1"}
        with connect(self.source) as connection:
            identifier = upsert_material_item(connection, {**part, "spec_text": "2x110x100"})
            upsert_material_item(connection, {**part, "id": identifier})
            incoming_id = connection.execute("SELECT sync_id FROM material_items").fetchone()[0]
        with connect(self.target) as connection:
            upsert_material_item(connection, part)
            local_id = connection.execute("SELECT sync_id FROM material_items").fetchone()[0]
        self.assertNotEqual(incoming_id, local_id)
        self.export("materials")
        adoptable = self.preview()
        self.assertEqual(adoptable["summary"]["materials"]["counts"]["updated"], 1)

        costs = CostingService(self.target)
        source = {"kind": "stamping", "product_code": "PART440", "name": "主板", "model": "QA", "spec": "2.0×100×100",
                  "source_id": local_id, "pieces": "1", "gross_weight": "4", "net_weight": "3", "scrap_weight": "1"}
        sheet = costs.create({"code": "QA-ARM", "items": [{"category": "焊接组件", "name": "主板", "mode": "weight", "product_code": "PART440",
                            "weight": "4", "unit_price": "3", "weight_source": source}]}, actor="qa")
        with self.assertRaisesRegex(ValueError, "本机数据已变化"):
            self.apply(adoptable["token"])
        protected = None
        for _ in range(2):
            protected = self.preview()
            conflict, = protected["summary"]["materials"]["conflicts"]
            self.assertIs(conflict["selectable"], False)
            self.assertIn("正在使用这条材料取重", conflict["reason"])
            self.assertEqual(self.apply(protected["token"])["materials"]["conflict"], 1)
        assert protected is not None
        with self.assertRaisesRegex(ValueError, "正在使用这条材料取重"):
            self.target_sync.apply(self.package, backup_path=self.backup, actor="qa", expected_token=protected["token"],
                                   selected_conflicts={"materials": {incoming_id}})
        with connect(self.target) as connection:
            self.assertEqual([row[0] for row in connection.execute("SELECT sync_id FROM material_items")], [local_id])
        prices = MaterialPriceService(costs)
        change = prices.request("SAPH440", "6")
        plan = prices.preview(change)
        prices.apply(change, plan["digest"], actor="qa")
        self.assertEqual(prices.catalog()["rates"]["SAPH440"], "6")
        self.assertEqual(costs.get(sheet["id"]), sheet)
        refresh = CostRefreshService(costs)
        preview = refresh.preview()
        self.assertEqual(preview["updated_rows"], 1)
        refresh.confirm(preview["token"], actor="qa")
        updated = costs.get(sheet["id"])
        self.assertEqual(updated["items"][0]["unit_price"], "6")
        self.assertEqual(updated["items"][0]["weight_source"]["source_id"], local_id)

        manual = costs.update(sheet["id"], {"items": [{**updated["items"][0], "weight_source": None}]},
                              expected_version=updated["version"], actor="qa")
        self.assertEqual(manual["items"][0]["grade_source"]["source_id"], local_id)
        protected = self.preview()
        self.assertEqual(self.apply(protected["token"])["materials"]["conflict"], 1)
        released = {**manual["items"][0], "grade_source": None, "auto_grade_price": False}
        costs.update(sheet["id"], {"items": [released]}, expected_version=manual["version"], actor="qa")
        with self.assertRaisesRegex(ValueError, "本机数据已变化"):
            self.apply(protected["token"])
        refreshed = self.preview()
        self.assertEqual(self.apply(refreshed["token"])["materials"]["updated"], 1)
        self.assertEqual(self.preview()["summary"]["materials"]["counts"]["unchanged"], 1)

    def test_derived_grade_and_weighted_cost_snapshot_roundtrip(self):
        from app.modules.materials.item_store import upsert_material_item

        with connect(self.source) as conn:
            upsert_material_item(conn, {"model": "QA", "code": "QA-STAMP", "part": "主板", "spec_text": "2×100×100",
                                       "pieces": "1", "net_weight": "0.1"})
        auto = self.costs.create({"code": "QA-WEIGHT", "scrap_mode": "auto", "scrap_credit_override": "0",
                                  "items": [{"category": "焊接组件", "name": "主板", "mode": "weight", "unit_price": "4", "weight": "1"}]}, actor="qa")
        self.export("materials", "costing")
        with tarfile.open(self.package) as archive:
            self.assertEqual(read_member(archive, "manifest.json")["version"], 24)
            self.assertEqual(read_member(archive, "costing.json")["format_version"], 8)
        preview = self.preview()
        self.apply(preview["token"])
        self.assertEqual(CostingService(self.target).get(auto["id"]), auto)
        with connect(self.target) as conn:
            self.assertEqual(conn.execute("SELECT net_weight FROM material_items WHERE code='QA-STAMP'").fetchone()[0], "0.1")

    def test_mixed_worksheet_grade_and_category_history_survive_roundtrip(self):
        from app.modules.materials.item_store import upsert_material_item

        with connect(self.source) as conn:
            upsert_material_item(conn, {"model": "QA", "code": "QA-440-STAMP", "part": "主板", "spec_text": "2×100×100",
                                       "pieces": "1"})
        rows = [dict(self.sheet["items"][0], category="衬套组件")]
        tagged = self.costs.update(self.sheet["id"], {"items": rows}, expected_version=2, actor="qa")
        self.assertEqual(tagged["items"][0]["category"], "衬套组件")
        final = self.costs.update(tagged["id"], {"items": [dict(tagged["items"][0], category="焊接组件")]},
                                  expected_version=3, actor="qa")
        self.assertEqual(tagged["calculated_cost"], final["calculated_cost"])
        self.assertNotIn("quote_role", final["items"][0])
        development = DevelopmentService(lambda: SQLiteDevelopmentUnitOfWork(self.source))
        development.create_worksheet({"core_code": "8274", "started": False, "rows": []}, actor="qa")
        self.export("materials", "costing", "development")
        preview = self.preview()
        self.assertEqual(preview["manifest"]["version"], 24)
        with tarfile.open(self.package) as archive:
            self.assertEqual(read_member(archive, "costing.json")["format_version"], 8)
        self.apply(preview["token"])
        with connect(self.target) as conn:
            self.assertEqual(conn.execute("SELECT material_grade FROM material_items WHERE code='QA-440-STAMP'").fetchone()[0], "SAPH440")
        self.assertEqual(CostingService(self.target).revisions(tagged["id"]), self.costs.revisions(tagged["id"]))

        new = development.create_worksheet(dict(default_worksheet(), core_code="8275"), actor="qa")
        self.export("materials", "costing", "development")
        preview = self.preview()
        self.assertEqual(preview["manifest"]["version"], 24)
        self.assertEqual(self.apply(preview["token"])["development"]["new"], 1)
        target = DevelopmentService(lambda: SQLiteDevelopmentUnitOfWork(self.target))
        self.assertEqual(target.detail(new["project"]["id"])["worksheet"], new["worksheet"])

    def test_keeps_mixed_costs_and_structured_product_images(self):
        development = DevelopmentService(lambda: SQLiteDevelopmentUnitOfWork(self.source))
        sheet = {"core_code": "8274", "started": False, "rows": [{"name": "主体", "material": "铸铁"}]}
        development.create_worksheet(sheet, actor="owner")
        self.export("costing", "development", "products", include_images=True)
        preview = self.preview()
        self.assertEqual(preview["manifest"]["version"], 24)
        result = self.apply(preview["token"], include_images=True)
        self.assertEqual(result["development"]["new"], 1)
        self.assertEqual(result["costing"]["new"], 1)
        with connect(self.target) as connection:
            image = connection.execute("SELECT image_path FROM products WHERE bld_no='QA-PART'").fetchone()[0]
        self.assertTrue((self.target_images / Path(image).name).is_file())

    def test_costs_roundtrip_bushing_and_custom_categories_with_and_without_bom(self):
        from app.modules.costing.category_service import CategoryService
        from app.modules.materials.bom_store import update_bom

        bushing = self.costs.create({"kind": "bushing", "code": "QA-B", "items": [
            {"name": "内套", "category": "衬套组件", "amount": "3"},
        ]}, actor="qa")
        self.export("costing")
        manifest, payload = self.source_sync.read(self.package)
        self.assertEqual((manifest["version"], payload["costing"][0]["format_version"]), (24, 8))
        self.assertEqual(self.apply(self.preview()["token"])["costing"]["new"], 2)
        self.assertEqual(CostingService(self.target).get(bushing["id"]), bushing)

        category = CategoryService(self.source).change(
            "create", {"name": "硫化车间", "keywords": "车间一", "group_key": "衬套组件"}, actor="qa")
        custom = self.costs.create({"code": "QA-C", "items": [
            {"name": "工费", "category": category["name"], "amount": "8"},
        ]}, actor="qa")
        with connect(self.source) as connection:
            update_bom(connection, dict(action="create", code="W", name="母件", model="M1", kind="焊接件", qty=1))
        self.export("costing", "materials")
        preview = self.preview()
        self.assertEqual(preview["manifest"]["version"], 24)
        self.assertEqual(self.apply(preview["token"])["costing"]["new"], 1)
        self.assertEqual(CostingService(self.target).get(custom["id"]), custom)
        self.assertEqual(custom["items"][0]["category_id"], category["id"])
        with connect(self.target) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM costing_line_categories").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT model FROM bom_parts WHERE code='W'").fetchone()[0], "M1")

    def test_estimate_history_roundtrips_with_bom_and_cannot_claim_older_package(self):
        from app.modules.materials.bom_store import update_bom

        estimate = self.costs.create({"kind": "bushing", "code": "QA-EST", "items": [
            {"name": "内套", "category": "衬套组件", "mode": "estimate", "amount": "3.007"},
        ]}, actor="qa")
        self.export("costing")
        manifest, payload = self.source_sync.read(self.package)
        self.assertEqual((manifest["version"], payload["costing"][0]["format_version"]), (24, 8))
        with tarfile.open(self.package) as archive:
            files = {member.name: read_member(archive, member) for member in archive}
        files["manifest.json"]["version"] = 23
        with tarfile.open(self.package, "w:gz") as archive:
            for name, data in files.items():
                content = json.dumps(data).encode()
                entry = tarfile.TarInfo(name)
                entry.size = len(content)
                archive.addfile(entry, io.BytesIO(content))
        with self.assertRaisesRegex(ValueError, "旧成本"):
            self.preview()
        self.assertFalse(self.backup.exists())
        self.costs.update(estimate["id"], {"items": []}, expected_version=1, actor="qa")
        with connect(self.source) as connection:
            update_bom(connection, dict(action="create", code="W", name="母件", model="M1", kind="焊接件", qty=1))
        self.export("costing", "materials")
        preview = self.preview()
        self.assertEqual(preview["manifest"]["version"], 24)
        self.assertEqual(self.apply(preview["token"])["costing"]["new"], 2)
        # Local autoincrement IDs depend on the order in which independent sheets arrive.
        def revisions(service):
            rows = service.revisions(estimate["id"])
            self.assertEqual([row["version"] for row in rows], [2, 1])
            self.assertEqual(len({row["id"] for row in rows}), 2)
            return [{k: v for k, v in row.items() if k != "id"} for row in rows]

        self.assertEqual(revisions(CostingService(self.target)), revisions(self.costs))
        with connect(self.target) as db:
            self.assertEqual(db.execute("SELECT model FROM bom_parts WHERE code='W'").fetchone()[0], "M1")

    def test_writes_share_transaction_and_media_rollback(self):
        self.export("costing", "products", include_images=True)
        preview = self.preview()
        # Audit runs after the cost rows and product image have been written.
        code = self.target_sync.apply.__func__.__globals__["apply_package"].__globals__
        with patch.dict(code, {"log_event": Mock(side_effect=RuntimeError("audit"))}):
            with self.assertRaisesRegex(RuntimeError, "audit"):
                self.apply(preview["token"], include_images=True)
        with connect(self.target) as connection:
            for table in ("products", "costing_records", "costing_revisions"):
                self.assertEqual(connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0], 0)
        self.assertFalse(any(self.target_images.rglob("*.webp")))
        self.assertTrue(self.backup.is_file())
        self.assertEqual(self.apply(preview["token"], include_images=True)["costing"]["new"], 1)

    def test_local_cost_edits_after_preview_reject_whole_mixed_import(self):
        self.export("products", "costing")
        preview = self.preview()
        CostingService(self.target).create({"code": "QA-LOCAL"}, actor="本机管理员")
        with self.assertRaisesRegex(ValueError, "变化"):
            self.apply(preview["token"])
        with connect(self.target) as connection:
            self.assertIsNone(connection.execute("SELECT 1 FROM products WHERE bld_no='QA-PART'").fetchone())
            self.assertEqual([r[0] for r in connection.execute("SELECT code FROM costing_records")], ["QA-LOCAL"])

    def test_costs_are_opt_in_and_existing_non_cost_exports_remain_v5(self):
        self.export("products")
        with tarfile.open(self.package) as archive:
            self.assertNotIn("costing.json", archive.getnames())
            self.assertEqual(read_member(archive, "manifest.json")["version"], 5)
        denied = BusinessSyncRepository(self.target)
        with self.assertRaisesRegex(ValueError, "权限"):
            denied.export(output_path=self.package, selected=("costing",), actor="viewer")
        self.export("costing")
        token = self.preview()["token"]
        with self.assertRaisesRegex(ValueError, "权限"):
            denied.preview(self.package)
        with self.assertRaisesRegex(ValueError, "权限"):
            denied.apply(self.package, backup_path=self.backup, expected_token=token, actor="viewer", selected_conflicts={})
        self.assertFalse(self.backup.exists())

    def test_cost_member_and_manifest_must_agree_and_validate_before_other_data(self):
        self.export("products", "costing")
        token = self.preview()["token"]
        with tarfile.open(self.package) as archive:
            files = {name: read_member(archive, name) for name in archive.getnames() if name != "costing.json"}
            with archive.extractfile("costing.json") as stream:
                files["costing.json"] = read_transfer(stream)
        old_snapshots = [f"snapshot-{v}" for v in range(1, 8)]
        old_packages = [f"manifest-{v}" for v in range(1, 24)]
        for mode in ("missing", "unexpected", "altered", "inline", "approved", *old_packages, *old_snapshots):
            with self.subTest(mode=mode):
                members = {**files, "manifest.json": dict(files["manifest.json"]), "data.json": dict(files["data.json"])}
                if mode == "missing":
                    del members["costing.json"]
                elif mode == "unexpected":
                    members["manifest.json"]["datasets"] = ["products"]
                elif mode.startswith("manifest-"):
                    members["manifest.json"]["version"] = int(mode.split("-")[1])
                elif mode.startswith("snapshot-"):
                    old = {**members["costing.json"], "format_version": int(mode.split("-")[1])}
                    members["costing.json"] = {**old, "digest": snapshot_digest(old)}
                elif mode == "approved":
                    # Even a consistent old total with a fresh checksum must not enter as the current revision.
                    old = members["costing.json"]
                    last = dict(old["records"][0], approved_cost="80", effective_cost="80",
                                net_cost="80", minimum_tax_price="110", suggested_tax_price="110")
                    changed = {**old, "records": [last], "revisions": [old["revisions"][0],
                               dict(old["revisions"][1], after=last)]}
                    members["costing.json"] = {**changed, "digest": snapshot_digest(changed)}
                elif mode == "inline":
                    members["data.json"]["costing"] = [members.pop("costing.json")]
                else:
                    members["costing.json"] = {**members["costing.json"], "digest": "0" * 64}
                with tarfile.open(self.package, "w:gz") as archive:
                    for name, data in members.items():
                        content = b"".join(transfer_chunks(data)) if name == "costing.json" else json.dumps(data).encode()
                        entry = tarfile.TarInfo(name)
                        entry.size = len(content)
                        archive.addfile(entry, io.BytesIO(content))
                with self.assertRaises(ValueError):
                    self.preview()
                with self.assertRaises(ValueError):
                    self.apply(token)
                self.assertFalse(self.backup.exists())
        with connect(self.target) as db:
            for table in ("products", "costing_records", "costing_revisions"):
                self.assertEqual(db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0], 0)
