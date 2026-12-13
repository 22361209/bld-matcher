"""Wire-format fixtures from the original v1 and v20 writers, using synthetic business data."""
from __future__ import annotations

import hashlib
import io
import json
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.database import connect
from app.modules.business_sync import _preview
from app.modules.business_sync.infrastructure import BusinessSyncRepository
from tests.web_app_test_base import WebAppTestBase


def _quote(index=1):
    # 092d127 emitted a price mirror and had neither quote_no nor customer_id.
    return dict(
        customer_name="CLIENT", bld_no=f"K{index}", customer_product_code="", product_model=f"K{index}",
        price=12.5, tax_price=12.5, net_price=None, currency="CNY", moq=None, quote_date="2026-12-01",
        quoted_by="source", source_type="manual", source_text="", attachment_path="", remark="", version=1,
        created_at="2026-12-01 10:00:00", updated_at="2026-12-01 10:00:00", sync_id=f"remote-line-{index}",
    )


def _numbered(index=1):
    row = _quote(index)
    row.pop("price")
    row["quote_no"] = "Q261201001"
    return row


def _write(root, version, payload, **extra):
    manifest = dict(package_type="bld_business_data", version=version, created_at="2026-12-12 10:00:00",
                    datasets=list(payload), **extra)
    if version >= 5:
        manifest["media"] = dict(drawings=False, product_images=False, material_drawings=False,
                                 files=dict(drawings=0, product_images=0, material_drawings=0), product_image_slots=[])
    path = root / "archive.tar.gz"
    with tarfile.open(path, "w:gz") as archive:
        for name, obj in (("manifest.json", manifest), ("data.json", payload)):
            data = json.dumps(obj).encode("utf-8")
            member = tarfile.TarInfo(name)
            member.size = len(data)
            archive.addfile(member, io.BytesIO(data))
    return path


def _date_package(root, index, deletions=(), **extra):
    # f0f3038 emitted only date_changes and the per-line change fields.
    day = f"2026-12-0{index}"
    row = dict(_numbered(index), customer_id="", change_at=f"{day} 10:00:00",
               change_kind="added" if index == 1 else "modified")
    return _write(root, 20, {"quotes": [row]}, date_changes=dict(start=day, end=day, deletions=list(deletions)), **extra)


class LegacyQuotePackageTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.local = self.root / "local.sqlite3"
        self.repo = BusinessSyncRepository(self.local)
        with connect(self.local) as db:
            db.execute("""
                INSERT INTO quote_records(sync_id, customer_name, bld_no, product_model, currency,
                                          quote_date, created_at, updated_at, quote_no)
                VALUES ('local-line','CLIENT','LOCAL','LOCAL','CNY','2026-12-01',CURRENT_TIMESTAMP,
                        CURRENT_TIMESTAMP,'Q261201001')
            """)

    def apply(self, path, preview):
        return self.repo.apply(
            path, backup_path=self.root / "backup.sqlite3", actor="tester", expected_token=preview["token"],
            selected_conflicts={}, customer_mappings={name: None for name in preview["unresolved_customers"]},
        )

    def test_v1_without_numbers_assigns_individual_lines_once_and_round_trips_as_full_package(self):
        path = _write(self.root, 1, {"quotes": [_quote(), _quote(2)]})
        preview = self.repo.preview(path)
        self.assertEqual([change["target"] for change in preview["summary"]["quotes"]["number_changes"]],
                         ["Q261201002", "Q261201003"])
        self.assertEqual(self.apply(path, preview)["quotes"]["new"], 2)
        self.assertEqual(self.repo.preview(path)["summary"]["quotes"]["counts"]["unchanged"], 2)
        exported = self.repo.export(output_path=self.root / "full.tar.gz", selected=("quotes",), actor="test")
        manifest, data = self.repo.read(exported)
        self.assertEqual(manifest["version"], 5)
        self.assertNotIn("quote_batch_peers", manifest)
        self.assertEqual([(row["bld_no"], row["quote_no"], row["tax_price"]) for row in data["quotes"]],
                         [("LOCAL", "Q261201001", None), ("K1", "Q261201002", 12.5), ("K2", "Q261201003", 12.5)])
        self.assertEqual(self.repo.preview(exported)["summary"]["quotes"]["counts"]["unchanged"], 3)

    def test_v1_numbered_quotes_and_early_customers_preserve_local_customer_fields(self):
        # c85d3bb already issued quote numbers, but customer code/status/owner did not exist.
        with connect(self.local) as db:
            db.execute("""
                INSERT INTO customers(name, sync_id, code, status, owner_username, updated_at)
                VALUES ('CLIENT','customer-id','C001','inactive','local-user','2025-01-01')
            """)
        customer = dict(name="CLIENT", sync_id="customer-id", created_at="2026-01-01", updated_at="2026-01-01")
        path = _write(self.root, 1, {"customers": [customer], "quotes": [_numbered(), _numbered(2)]})
        preview = self.repo.preview(path)
        change, = preview["summary"]["quotes"]["number_changes"]
        self.assertEqual((change["target"], change["count"]), ("Q261201002", 2))
        self.apply(path, preview)
        with connect(self.local) as db:
            self.assertEqual(tuple(db.execute("SELECT code, status, owner_username FROM customers").fetchone()),
                             ("C001", "inactive", "local-user"))

    def test_old_disjoint_dates_warn_and_never_silently_merge_same_number(self):
        for index in (1, 2):
            path = _date_package(self.root, index)
            preview = self.repo.preview(path)
            self.assertTrue(preview["summary"]["quotes"]["legacy_date_warning"])
            self.assertEqual(self.apply(path, preview)["quotes"]["new"], 1)
            repeated = self.repo.preview(path)
            self.assertFalse(repeated["summary"]["quotes"]["legacy_date_warning"])
            self.assertEqual(repeated["summary"]["quotes"]["counts"]["unchanged"], 1)
        with connect(self.local) as db:
            self.assertEqual([row[0] for row in db.execute("SELECT quote_no FROM quote_records ORDER BY id")],
                             ["Q261201001", "Q261201002", "Q261201003"])
        full = _write(self.root, 5, {"quotes": [dict(_numbered(i), customer_id="") for i in (1, 2)]})
        with self.assertRaisesRegex(ValueError, "对应不唯一"):
            self.repo.preview(full)

    def test_old_date_then_complete_package_then_new_date_stays_one_batch(self):
        old = _date_package(self.root, 1)
        self.apply(old, self.repo.preview(old))
        full = _write(self.root, 5, {"quotes": [dict(_numbered(i), customer_id="") for i in (1, 2)]})
        preview = self.repo.preview(full)
        self.assertFalse(preview["summary"]["quotes"]["legacy_date_warning"])
        self.assertEqual(self.apply(full, preview)["quotes"]["new"], 1)
        with connect(self.local) as db:
            db.execute("UPDATE business_date_changes SET changed_at='2026-11-01' WHERE dataset='quotes'")
            db.execute("UPDATE business_date_changes SET changed_at='2026-12-02 10:00:00' WHERE identity='remote-line-2'")
        fresh = self.repo.export(output_path=self.root / "new.tar.gz", actor="test", selected=("quotes",),
                                 date_range=("2026-12-02", "2026-12-02"))
        manifest, data = self.repo.read(fresh)
        self.assertEqual(manifest["version"], 20)
        self.assertEqual(manifest["quote_batch_peers"], {"Q261201002": [hashlib.sha256(b"remote-line-1").hexdigest()]})
        self.assertEqual([r["sync_id"] for r in data["quotes"]], ["remote-line-2"])
        self.assertFalse(self.repo.preview(fresh)["summary"]["quotes"]["legacy_date_warning"])

    def test_rejects_deleted_peers_numeric_identities_and_date_rows_disguised_as_full_package(self):
        deleted = dict(dataset="quotes", identity="local-line", deleted_at="2026-12-01 09:00:00")
        peers = {"Q261201001": [hashlib.sha256(b"local-line").hexdigest()]}
        path = _date_package(self.root, 1, [deleted], quote_batch_peers=peers)
        with self.assertRaisesRegex(ValueError, "报价批次标识"):
            self.repo.preview(path)
        path = _write(self.root, 1, {"quotes": [dict(_numbered(), sync_id=True)]})
        with self.assertRaisesRegex(ValueError, "无效同步标识"):
            self.repo.preview(path)
        path = _write(self.root, 5, {"products": [dict(bld_no="PART", change_kind="added")]})
        with self.assertRaisesRegex(ValueError, "日期变更明细"):
            self.repo.preview(path)

    def test_quote_only_preview_binds_customer_resolution_even_during_preview(self):
        path = _date_package(self.root, 1)
        original = _preview.state_token

        def create_customer_then_capture(*args, **kwargs):
            with connect(self.local) as db:
                db.execute("INSERT INTO customers(name, sync_id) VALUES ('CLIENT','other-id')")
            return original(*args, **kwargs)

        with patch.object(_preview, "state_token", side_effect=create_customer_then_capture):
            preview = self.repo.preview(path)
        self.assertEqual(preview["unresolved_customers"], ["CLIENT"])
        with self.assertRaisesRegex(ValueError, "重新上传预览"):
            self.apply(path, preview)
        with connect(self.local) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM quote_records").fetchone()[0], 1)

    def test_changing_only_peer_information_invalidates_the_preview(self):
        path = _date_package(self.root, 1)
        preview = self.repo.preview(path)
        _date_package(self.root, 1, quote_batch_peers={})
        with self.assertRaisesRegex(ValueError, "重新上传预览"):
            self.apply(path, preview)


class LegacyQuoteWebTest(WebAppTestBase):
    def test_date_preview_warns_when_customer_master_and_identity_are_both_missing(self):
        self.login()
        day = "2026-12-01"
        row = dict(_numbered(), customer_id="", change_at=f"{day} 10:00:00", change_kind="added")
        for extra, warning in (({}, True), ({"quote_customer_ids": {"client": "client-id"}}, False)):
            path = _write(self.root, 20, {"customers": [], "quotes": [row]},
                          date_changes=dict(start=day, end=day, deletions=[]), **extra)
            response = self.client.post("/business-data-sync/preview",
                                        data={"package": (io.BytesIO(path.read_bytes()), path.name)})
            self.assertEqual(response.status_code, 200)
            self.assertEqual("只能按名称匹配" in response.get_data(as_text=True), warning)

    def test_only_old_date_package_warns_about_split_batches(self):
        self.login()
        for extra, expected in (({}, True), ({"quote_batch_peers": {}}, False)):
            path = _date_package(self.root, 1, **extra)
            response = self.client.post("/business-data-sync/preview",
                                        data={"package": (io.BytesIO(path.read_bytes()), path.name)})
            self.assertEqual(response.status_code, 200)
            html = response.get_data(as_text=True)
            self.assertIn("请先将接收端升级", html)
            self.assertEqual("可能被拆成多张" in html, expected)
