from __future__ import annotations

import sqlite3
import unittest
from io import BytesIO
from unittest.mock import patch

from PIL import Image
from werkzeug.datastructures import FileStorage

from tests.web_app_test_base import WebAppTestBase


class ProductRenameTests(WebAppTestBase):
    def login(self, username="007", password="test-admin-pw"):
        return self.client.post(
            "/login",
            data={"username": username, "password": password, "next": "/"},
            follow_redirects=False,
        )

    def _create_editor(self, username="editor-rename"):
        from app.modules.admin.persistence import save_user

        with self.web.connect(self.web.DB_PATH) as conn:
            save_user(
                conn,
                {
                    "username": username,
                    "display_name": "Editor Rename",
                    "password": "editor-pw",
                    "role": "editor",
                    "active": "1",
                },
                actor="tester",
            )

    def _insert_product(self, bld_no: str, image: bool = False, drawing: bool = False):
        from app.modules.products.persistence import upsert_product

        image_dir = self.root / "data" / "product_images"
        image_dir.mkdir(parents=True, exist_ok=True)
        drawing_dir = self.root / "data" / "drawings" / "pdf"
        drawing_dir.mkdir(parents=True, exist_ok=True)

        image_path = ""
        if image:
            image_file = image_dir / f"{bld_no}.png"
            Image.new("RGB", (80, 40), "white").save(image_file)
            image_path = f"data_product_images/{bld_no}.png"

        drawing_path = ""
        if drawing:
            drawing_file = drawing_dir / f"{bld_no}.pdf"
            drawing_file.write_bytes(b"%PDF-1.4 test")
            drawing_path = f"drawings/pdf/{bld_no}.pdf"

        with self.web.connect(self.web.DB_PATH) as conn:
            upsert_product(
                conn,
                {
                    "bld_no": bld_no,
                    "series": "TEST",
                    "item": "Test Item",
                    "oe_no_1": "OE-1",
                    "models": "MODEL-A",
                    "price_cny": "100.00",
                    "product_status": "量产",
                    "image_path": image_path,
                    "drawing_path": drawing_path,
                },
                actor="tester",
                commit=True,
            )

    def _insert_alias(self, source_code: str, bld_no: str):
        from app.platform.clock import now_text

        with self.web.connect(self.web.DB_PATH) as conn:
            conn.execute(
                """
                INSERT INTO aliases (source_code, bld_no, active, created_at, updated_at)
                VALUES (?, ?, 1, ?, ?)
                """,
                (source_code, bld_no, now_text(), now_text()),
            )
            conn.commit()

    def _insert_quote_record(self, bld_no: str):
        from app.platform.clock import now_text

        with self.web.connect(self.web.DB_PATH) as conn:
            conn.execute(
                """
                INSERT INTO quote_records
                  (customer_name, bld_no, product_model, tax_price, net_price, currency,
                   moq, quote_date, quoted_by, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    "Customer",
                    bld_no,
                    "MODEL-A",
                    120.0,
                    100.0,
                    "CNY",
                    100,
                    "2026-07-27",
                    "tester",
                    now_text(),
                    now_text(),
                ),
            )
            conn.commit()

    def _insert_customer_price(self, bld_no: str):
        from app.platform.clock import now_text

        with self.web.connect(self.web.DB_PATH) as conn:
            conn.execute(
                """
                INSERT INTO customer_price_records
                  (customer_name, record_date, bld_no, price_cny, currency, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                ("Customer", "2026-07-27", bld_no, 110.0, "CNY", now_text(), now_text()),
            )
            conn.commit()

    def _bld_exists(self, bld_no: str) -> bool:
        with self.web.connect(self.web.DB_PATH) as conn:
            row = conn.execute("SELECT 1 FROM products WHERE bld_no = ?", (bld_no,)).fetchone()
            return row is not None

    def _counts_for(self, old_bld: str, new_bld: str) -> dict[str, int]:
        with self.web.connect(self.web.DB_PATH) as conn:
            return {
                "products": conn.execute(
                    "SELECT COUNT(*) FROM products WHERE bld_no = ?", (new_bld,)
                ).fetchone()[0],
                "old_products": conn.execute(
                    "SELECT COUNT(*) FROM products WHERE bld_no = ?", (old_bld,)
                ).fetchone()[0],
                "aliases": conn.execute(
                    "SELECT COUNT(*) FROM aliases WHERE bld_no = ?", (new_bld,)
                ).fetchone()[0],
                "quote_records": conn.execute(
                    "SELECT COUNT(*) FROM quote_records WHERE bld_no = ?", (new_bld,)
                ).fetchone()[0],
                "customer_price_records": conn.execute(
                    "SELECT COUNT(*) FROM customer_price_records WHERE bld_no = ?", (new_bld,)
                ).fetchone()[0],
            }

    def test_admin_can_rename_bld_no_and_cascade_changes(self):
        self.login()
        self._insert_product("K-RENAME-OLD", image=True, drawing=True)
        self._insert_alias("OLD-CODE", "K-RENAME-OLD")
        self._insert_quote_record("K-RENAME-OLD")
        self._insert_customer_price("K-RENAME-OLD")

        response = self.client.post(
            "/products/K-RENAME-OLD/rename",
            data={"new_bld_no": "K-RENAME-NEW", "revision": self.edit_revision("/products/K-RENAME-OLD/rename")},
            follow_redirects=False,
        )
        self.assertEqual(response.status_code, 302)
        self.assertIn("/products", response.headers["Location"])

        counts = self._counts_for("K-RENAME-OLD", "K-RENAME-NEW")
        self.assertEqual(counts["products"], 1)
        self.assertEqual(counts["old_products"], 0)
        self.assertEqual(counts["aliases"], 1)
        self.assertEqual(counts["quote_records"], 1)
        self.assertEqual(counts["customer_price_records"], 1)

        image_dir = self.root / "data" / "product_images"
        self.assertFalse((image_dir / "K-RENAME-OLD.png").exists())
        self.assertTrue((image_dir / "K-RENAME-NEW_1.png").exists())

        drawing_dir = self.root / "data" / "drawings" / "pdf"
        self.assertFalse((drawing_dir / "K-RENAME-OLD.pdf").exists())
        self.assertTrue((drawing_dir / "K-RENAME-NEW.pdf").exists())

        with self.web.connect(self.web.DB_PATH) as conn:
            audit = conn.execute(
                "SELECT * FROM audit_logs WHERE action = ? AND target_key = ?",
                ("产品型号迁移", "K-RENAME-NEW"),
            ).fetchone()
            quote = conn.execute("SELECT id, version FROM quote_records WHERE bld_no='K-RENAME-NEW'").fetchone()
        self.assertIsNotNone(audit)
        self.assertEqual(quote["version"], 2)
        deleted = self.client.post(f"/quotes/{quote['id']}/delete", data={"version": "1"},
                                   headers={"Accept": "application/json"})
        self.assertEqual(deleted.status_code, 409)

    def test_stale_rename_does_not_move_the_latest_media(self):
        self.login()
        code = "K-STALE-RENAME"
        self._insert_product(code)
        path = f"/products/{code}/rename"
        version = self.edit_revision(path)
        self._insert_product(code, image=True)
        for revision in (version, ""):
            result = self.client.post(path, data={"revision": revision, "new_bld_no": "K-OUTDATED"},
                                      headers={"Accept": "application/json"})
            self.assertEqual(result.status_code, 409)
        self.assertTrue(self._bld_exists(code))
        self.assertTrue((self.root / "data/product_images/K-STALE-RENAME.png").exists())
        self.assertFalse(self._bld_exists("K-OUTDATED"))

    def test_editor_cannot_access_rename(self):
        self._create_editor("editor-rename-deny")
        self._insert_product("K-RENAME-EDITOR")
        self.login("editor-rename-deny", "editor-pw")

        response = self.client.get("/products/K-RENAME-EDITOR/rename")
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.headers["Location"].endswith("/products"))

        response = self.client.post(
            "/products/K-RENAME-EDITOR/rename",
            data={"new_bld_no": "K-RENAME-EDITOR-NEW"},
        )
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.headers["Location"].endswith("/products"))
        self.assertTrue(self._bld_exists("K-RENAME-EDITOR"))
        self.assertFalse(self._bld_exists("K-RENAME-EDITOR-NEW"))

    def test_rename_fails_when_target_bld_no_exists(self):
        self.login()
        self._insert_product("K-RENAME-SOURCE")
        self._insert_product("K-RENAME-TARGET")

        response = self.client.post(
            "/products/K-RENAME-SOURCE/rename",
            data={"new_bld_no": "K-RENAME-TARGET", "revision": self.edit_revision("/products/K-RENAME-SOURCE/rename")},
            follow_redirects=False,
        )
        self.assertEqual(response.status_code, 302)
        self.assertTrue(self._bld_exists("K-RENAME-SOURCE"))
        self.assertTrue(self._bld_exists("K-RENAME-TARGET"))

    def _competing_service(self):
        from app.modules.products.repository import SQLiteProductUnitOfWork
        from app.modules.products.service import ProductService

        def connect(path):
            conn = self.web.connect(path)
            conn.execute("PRAGMA busy_timeout=0")
            return conn

        return ProductService(
            lambda: SQLiteProductUnitOfWork(self.web.DB_PATH, connection_factory=connect),
            lambda: None, lambda: {},
        )

    def test_rename_cannot_move_files_before_failed_edit_restores_them(self):
        from app.modules.products.factory import get_product_service

        service = get_product_service()
        rival = self._competing_service()
        old, new = "RENAME-DURING-EDIT", "RENAMED-AFTER-EDIT"
        self._insert_product(old, image=True)
        product_id = self._product_id(old)
        original = FileStorage(stream=BytesIO(b"%PDF-original"), filename="original.pdf")
        service.save_drawing(product_id, original, actor="tester")
        backup = self.root / "before-edit-rename.sqlite3"

        # A competing writer must stop before the backup and file moves, not just
        # at the final SQL update. A zero timeout lets us check without sleeps.
        with service.unit_of_work_factory() as edit:
            pending = FileStorage(stream=BytesIO(b"%PDF-pending"), filename="pending.pdf")
            edit.repository.save_drawing(product_id, pending, actor="tester")
            edit.repository.delete_image(product_id, 1, actor="tester")
            with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                rival.rename_bld_no(old, new, actor="tester", backup_path=backup)
            self.assertFalse(backup.exists())
            # No commit, so both the pending PDF and the image deletion roll back.

        rival.rename_bld_no(old, new, actor="tester", backup_path=backup)
        updated = service.get(product_id)
        self.assertEqual(updated.bld_no, new)
        self.assertEqual(updated.drawing_original_name, "original.pdf")
        self.assertEqual((self.root / "data" / updated.drawing_path).read_bytes(), b"%PDF-original")
        self.assertTrue((self.root / "data/product_images" / f"{new}_1.png").is_file())

    def test_failed_rename_holds_writer_until_original_files_are_restored(self):
        from app.modules.products.factory import get_product_service
        from app.modules.products.repository_media_transactions import ProductRenameMediaTransaction

        service = get_product_service()
        rival = self._competing_service()
        old, new = "RENAME-FAIL", "RENAME-DISCARD"
        self._insert_product(old, image=True, drawing=True)
        product_id = self._product_id(old)
        rollback = ProductRenameMediaTransaction.rollback

        def interleave(transaction):
            with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                rival.delete_drawing(product_id, actor="tester")
            rollback(transaction)

        with patch.object(ProductRenameMediaTransaction, "rollback", interleave), patch(
            "app.modules.products.repository_writes.rename_persisted_bld_no", side_effect=RuntimeError("rename failed"),
        ):
            with self.assertRaisesRegex(RuntimeError, "rename failed"):
                service.rename_bld_no(old, new, actor="tester", backup_path=self.root / "rename-fail.sqlite3")
        self.assertEqual(service.get(product_id).bld_no, old)
        self.assertTrue((self.root / "data/product_images" / f"{old}.png").is_file())
        self.assertEqual((self.root / "data/drawings/pdf" / f"{old}.pdf").read_bytes(), b"%PDF-1.4 test")

    def test_rename_form_link_visible_to_admin_only(self):
        self.login()
        self._insert_product("K-RENAME-LINK")
        response = self.client.get(f"/products/{self._product_id('K-RENAME-LINK')}/edit")
        self.assertEqual(response.status_code, 200)
        body = response.get_data(as_text=True)
        self.assertIn("迁移型号", body)
        self.assertIn("/products/K-RENAME-LINK/rename", body)

    def test_rename_form_link_hidden_from_editor(self):
        self._create_editor("editor-rename-link")
        self._insert_product("K-RENAME-LINK-EDITOR")
        self.login("editor-rename-link", "editor-pw")
        response = self.client.get(f"/products/{self._product_id('K-RENAME-LINK-EDITOR')}/edit")
        self.assertEqual(response.status_code, 200)
        body = response.get_data(as_text=True)
        self.assertNotIn("迁移型号", body)

    def _product_id(self, bld_no: str) -> int:
        with self.web.connect(self.web.DB_PATH) as conn:
            row = conn.execute("SELECT id FROM products WHERE bld_no = ?", (bld_no,)).fetchone()
        self.assertIsNotNone(row)
        return int(row["id"])


if __name__ == "__main__":
    unittest.main()
