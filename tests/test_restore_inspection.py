from __future__ import annotations

import hashlib
import tempfile
import unittest
from pathlib import Path
from uuid import uuid4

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

    def test_legacy_quote_attachment_uses_the_same_unique_file_as_history(self):
        saved = f"u1-admin/re261212-admin-报价 A-{uuid4().hex}.xlsx"
        stored = self.root / "outputs" / saved
        stored.parent.mkdir()
        actual = stored.with_name(stored.name.replace("报价 A", "报价  A"))
        actual.write_bytes(b"workbook")
        with connect(self.db) as db:
            db.execute("""INSERT INTO quote_records(sync_id,customer_name,product_model,bld_no,quote_no,
                          tax_price,currency,quote_date,created_at,updated_at,attachment_path)
                          VALUES ('q1','customer','X1','X1','Q261212001',96,'CNY','2026-12-12',
                                  CURRENT_TIMESTAMP,CURRENT_TIMESTAMP,?)""", (saved,))
        report = self.health.inspect_restored_files(self.root)
        self.assertEqual((report["failures"], report["review"]), ([], []))
        self.assertFalse(stored.exists())
        actual.write_bytes(b"")
        report = self.health.inspect_restored_files(self.root)
        self.assertEqual(report["failures"], [{"id": "1", "kind": "attachment", "reason": "empty"}])
        actual.unlink()
        actual.symlink_to(self.db)
        report = self.health.inspect_restored_files(self.root)
        self.assertEqual(report["review"], [{"id": "1", "kind": "attachment", "reason": "missing"}])
        stored.symlink_to(self.db)
        report = self.health.inspect_restored_files(self.root)
        self.assertEqual(report["failures"], [{"id": "1", "kind": "attachment", "reason": "invalid_reference"}])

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
        path = directory / "customer01/group001/v0001/customer-file.bin"
        path.parent.mkdir(parents=True)
        path.write_bytes(b"abcd")
        with connect(self.db) as db:
            db.execute("INSERT INTO customers(id,name,sync_id) VALUES (1,'customer','customer01')")
            db.execute("""INSERT INTO customer_document_groups(id,customer_id,sync_id,category,title,created_at,updated_at)
                       VALUES (1,1,'group001','label','A','today','today')""")
            db.execute("""INSERT INTO customer_document_files(group_id,sync_id,version_no,original_name,storage_path,
                       content_type,size_bytes,sha256,created_at)
                       VALUES (1,'sync',1,'doc',?,'application/octet-stream',4,?,'today')""",
                       (path.relative_to(directory).as_posix(), hashlib.sha256(path.read_bytes()).hexdigest()))
        for value, issue in ((b"abcd", None), (b"abc", "size_mismatch"), (b"abce", "checksum_mismatch")):
            path.write_bytes(value)
            errors = self.health.inspect_restored_files(self.root)["failures"]
            self.assertEqual([e["reason"] for e in errors], [issue] if issue else [])
        path.write_bytes(b"abcd")
        with connect(self.db) as db:
            db.execute("UPDATE customer_document_groups SET sync_id='group002'")
        errors = self.health.inspect_restored_files(self.root)["failures"]
        self.assertEqual([e["reason"] for e in errors], ["ownership_mismatch"])

    def test_registered_drawing_and_development_files_must_resolve_for_their_owners(self):
        project, revision, document = (str(uuid4()) for _ in range(3))
        digest = hashlib.sha256(b"test").hexdigest()
        drawing = "customer01/drawings/drawing01/v0001/file.pdf"
        development = f"{project}/{revision}/{digest}.pdf"
        for root, name in (("customer_files", drawing), ("development_files", development)):
            path = self.root / "data" / root / name
            path.parent.mkdir(parents=True)
            path.write_bytes(b"test")
        with connect(self.db) as db:
            db.execute("INSERT INTO customers(id,name,sync_id) VALUES (1,'customer','customer01')")
            db.execute("""INSERT INTO customer_products(id,customer_id,sync_id,bld_no,created_at,updated_at)
                       VALUES (1,1,'product01','X1','now','now')""")
            db.execute("""INSERT INTO customer_drawing_groups(id,customer_product_id,customer_id,sync_id,kind,
                       current_version,created_at,updated_at) VALUES (1,1,1,'drawing01','bld',1,'now','now')""")
            db.execute("""INSERT INTO customer_drawing_files(group_id,sync_id,version_no,original_name,storage_path,
                       content_type,size_bytes,sha256,created_at) VALUES (1,'file01',1,'test',?,'application/pdf',4,?,'now')""",
                       (drawing, digest))
            db.execute("""INSERT INTO development_projects(id,core_number,title,created_by,created_at,updated_at)
                       VALUES (?,'X1','X1','owner','now','now')""", (project,))
            db.execute("""INSERT INTO development_documents(id,project_id,kind,number,title,created_by,created_at)
                       VALUES (?,?,'drawing','1','test','owner','now')""", (document, project))
            db.execute("""INSERT INTO development_document_revisions(id,document_id,project_id,revision_no,label,
                       change_note,state,original_name,extension,content_type,size_bytes,sha256,storage_path,created_by,created_at)
                       VALUES (?,?,?,1,'V1','','released','file.pdf','.pdf','application/pdf',4,?,?,'owner','now')""",
                       (revision, document, project, digest, development))
        self.assertEqual(self.health.inspect_restored_files(self.root)["failures"], [])
        with connect(self.db) as db:
            db.execute("UPDATE customer_drawing_groups SET sync_id='drawing02'")
            other = f"{project}/{uuid4()}/{digest}.pdf"
            bad = self.root / "data/development_files" / other
            bad.parent.mkdir()
            bad.write_bytes(b"test")
            db.execute("""INSERT INTO development_document_revisions(id,document_id,project_id,revision_no,label,
                       change_note,state,original_name,extension,content_type,size_bytes,sha256,storage_path,created_by,created_at)
                       VALUES (?,?,?,2,'V2','','released','file.pdf','.pdf','application/pdf',4,?,?,'owner','now')""",
                       (str(uuid4()), document, project, digest, other))
        errors = self.health.inspect_restored_files(self.root)["failures"]
        self.assertEqual({(e["kind"], e["reason"]) for e in errors}, {
            ("customer_drawing_files", "ownership_mismatch"),
            ("development_document_revisions", "ownership_mismatch"),
        })

    def test_fallback_follows_case_rules_of_the_restored_volume(self):
        (self.images / "x1_2.PNG").write_bytes(b"broken")
        report = self.health.inspect_restored_files(self.root)
        if (self.images / "X1_2.png").is_file():
            self.assertEqual(report["failures"], [{"id": "1/2", "kind": "image", "reason": "unreadable"}])
            self.assertNotIn("unreferenced", [f["reason"] for f in report["review"]])
        else:
            self.assertEqual(report["failures"], [])
            self.assertEqual([f["reason"] for f in report["review"]], ["unreferenced"])

    def test_fallback_images_follow_display_order_and_keep_real_orphans_separate(self):
        (self.images / "X1_1.png").write_bytes(b"unused")
        (self.images / "X1-2.jpg").write_bytes(b"broken")
        (self.images / "X1_3.png").write_bytes(b"legacy")
        Image.new("RGB", (8, 8), "green").save(self.images / "X1_3.webp")
        report = self.health.inspect_restored_files(self.root)
        self.assertEqual(report["failures"], [{"id": "1/2", "kind": "image", "reason": "unreadable"}])
        warnings = [(i["id"], i["reason"]) for i in report["review"]]
        self.assertIn(("1/3", "ambiguous_fallback"), warnings)
        self.assertIn(("X1_1.png", "unreferenced"), warnings)
        self.assertNotIn(("X1-2.jpg", "unreferenced"), warnings)
        self.assertNotIn(("X1_3.png", "unreferenced"), warnings)
        self.assertEqual(report["counts"]["image_by_name"], 2)
