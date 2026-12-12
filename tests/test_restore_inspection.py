from __future__ import annotations

import hashlib
import tempfile
import unittest
from pathlib import Path

from PIL import Image

from app.database import connect
from app.platform.restore_inspection import version_digest
from app.platform.runtime import RuntimeHealthService
from app.platform.runtime_config import RuntimeSettings


class RestoredFilesTests(unittest.TestCase):
    def setUp(self):
        workspace = self.enterContext(tempfile.TemporaryDirectory(prefix="bld-restore-"))
        self.root = Path(workspace).resolve() / "restored"
        self.db = self.root / "data/products.sqlite3"
        self.images = self.root / "data/product_images"
        (self.images / "thumbs").mkdir(parents=True)
        (self.root / "data/drawings/pdf").mkdir(parents=True)
        (self.root / "outputs").mkdir()
        self.health = RuntimeHealthService(self.db, RuntimeSettings())
        with connect(self.db) as db:
            db.execute("""INSERT INTO products(bld_no,image_path,drawing_path,created_at,updated_at)
                          VALUES ('X1','data_product_images/X1.webp','','2026-01-01','2026-01-01')""")
        for path in (self.images / "X1.webp", self.images / "thumbs/X1.webp"):
            Image.new("RGB", (12, 12), "green").save(path)
        (self.root / "data/drawings/pdf/X1.pdf").write_bytes(b"%PDF-1.4\n%%EOF")

    def test_isolated_only_and_checks_fallback_drawing_and_versions(self):
        with self.assertRaises(ValueError):
            self.health.inspect_restored_files(self.root.parent)
        report = self.health.inspect_restored_files(self.root)
        self.assertEqual(report["failures"], [])
        self.assertEqual(report["review"], [])
        self.assertEqual(report["counts"]["drawing_by_name"], 1)
        self.assertEqual(report["product_versions"], version_digest([(1, "2026-01-01")]))

    def test_reports_missing_invalid_unreadable_and_unreferenced_files_without_repairs(self):
        (self.images / "X1.webp").write_bytes(b"broken")
        (self.images / "thumbs/X1.webp").unlink()
        orphan = self.images / "old.png"
        orphan.write_bytes(b"never remove me")
        with connect(self.db) as db:
            db.execute("""UPDATE products SET image_path_2='data_product_images/missing.webp',
                       drawing_path='../outside.pdf'""")
            db.execute("""INSERT INTO contract_documents(contract_no,customer_name,source_snapshot_json,
                       source_snapshot_sha256,file_path,created_at) VALUES ('C','customer','{}','bad','C.pdf','today')""")
        (self.root / "outputs/C.pdf").write_bytes(b"%PDF-1.4")
        report = self.health.inspect_restored_files(self.root)
        self.assertEqual({(i["kind"], i["reason"]) for i in report["failures"]}, {
            ("image", "missing"), ("image", "unreadable"), ("drawing", "invalid_reference"),
            ("contract", "missing_pdf_end"), ("contract", "source_snapshot_mismatch"),
        })
        self.assertEqual({(i["kind"], i["reason"]) for i in report["review"]},
                         {("image", "unreferenced"), ("thumbnail", "missing"), ("drawing", "unreferenced")})
        self.assertEqual(orphan.read_bytes(), b"never remove me")
        self.assertFalse((self.images / "thumbs/X1.webp").exists())

    def test_documents_match_registered_size_and_checksum(self):
        directory = self.root / "data/customer_files"
        directory.mkdir()
        path = directory / "customer-file.bin"
        path.write_bytes(b"abcd")
        with connect(self.db) as db:
            db.execute("PRAGMA foreign_keys = OFF")
            db.execute("""INSERT INTO customer_document_files(group_id,sync_id,version_no,original_name,storage_path,
                       content_type,size_bytes,sha256,created_at)
                       VALUES (1,'sync',1,'doc',?,'application/octet-stream',4,?,'today')""",
                       (path.name, hashlib.sha256(path.read_bytes()).hexdigest()))
        for value, issue in ((b"abcd", None), (b"abc", "size_mismatch"), (b"abce", "checksum_mismatch")):
            path.write_bytes(value)
            errors = self.health.inspect_restored_files(self.root)["failures"]
            self.assertEqual([e["reason"] for e in errors], [issue] if issue else [])
