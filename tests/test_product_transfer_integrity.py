"""Regression cases for copying a selected product and moving its media via the API."""
from __future__ import annotations

import json
import re
import sqlite3
from urllib.parse import quote
from unittest.mock import patch

from tests.test_product_media_rollback import drawing, image
from tests.web_app_test_base import WebAppTestBase


class ProductTransferIntegrityTests(WebAppTestBase):
    def setUp(self):
        from app.modules.products.factory import get_product_service

        self.products = get_product_service()
        self.login()

    def copy_data(self, code):
        html = self.client.get("/products", query_string={"bld": code}).get_data(as_text=True)
        source, = [json.loads(v) for v in re.findall(r"data-copy-product='([^']+)'", html)
                   if json.loads(v)["bld_no"] == code]
        self.assertIn('name="copy_source_revision"', html)
        return dict(copy_source_product_id=source["id"], copy_source_revision=source["copy_revision"],
                    bld_no=code + "R", price_cny=source["price_cny"], oe_no_1=source["oe_no_1"], active="1")

    def test_copy_uses_the_version_rendered_with_the_source_including_media(self):
        for index, change in enumerate(("price", "drawing", "image", "both")):
            with self.subTest(change=change):
                code = f"K188{index}"
                source = self.products.save(dict(bld_no=code, price_cny=80, oe_no_1="ABC123"), actor="first",
                                            image_files=[(1, image("red"))], drawing_file=drawing("old"))
                data = self.copy_data(code)
                if change == "price":
                    self.products.update_price(source.id, price_cny=180, expected_updated_at=source.updated_at, actor="other")
                elif change == "drawing":
                    self.products.save_drawing(source.id, drawing("NEW"), actor="other")
                elif change == "image":
                    self.products.save(source.web_payload(), actor="other", image_files=[(1, image("blue"))])
                else:
                    self.products.save(dict(bld_no=code, price_cny=180, oe_no_1="OTHER123"), actor="other",
                                       drawing_file=drawing("NEW"))
                headers = {"Accept": "application/json"}
                for revision in (data["copy_source_revision"], ""):
                    stale = self.client.post("/products/save", headers=headers,
                                             data=dict(data, copy_source_revision=revision))
                    self.assertEqual(stale.status_code, 409, stale.get_json())
                    self.assertIn("复制来源", stale.get_json()["error"])
                    self.assertIsNone(self.products.find_by_bld(code + "R"))
                fresh = self.client.post("/products/save", headers=headers, data=self.copy_data(code))
                self.assertEqual(fresh.status_code, 200, fresh.get_json())
                copy = self.products.find_by_bld(code + "R")
                current = self.products.get(source.id)
                self.assertEqual((copy.oe_no_1, copy.price_cny), (current.oe_no_1, current.price_cny))
                self.assertEqual((self.root / "data" / copy.drawing_path).read_bytes(),
                                 (self.root / "data" / current.drawing_path).read_bytes())

    def test_slash_space_and_plain_codes_can_be_renamed_from_the_edit_link_and_api(self):
        token = self.create_internal_api_token(scopes=["products:admin"])
        codes = ("K900L / K900R", "K905 LEFT", "K906", "/KQ241", "K100//K101", "K102/", "K%2F41")
        for index, code in enumerate(codes):
            with self.subTest(code=code):
                record = self.products.save(dict(bld_no=code), actor="first")
                edit = self.client.get(f"/products/{record.id}/edit").get_data(as_text=True)
                link = re.search(r'href="([^"]+/rename)"', edit)[1]
                self.assertEqual(link, f"/products/{quote(code, safe='')}/rename")
                self.assertEqual(self.client.get(link).status_code, 200)
                middle = code + "A"
                renamed = self.client.post(link, data=dict(revision=self.edit_revision(link), new_bld_no=middle),
                                           headers={"Accept": "application/json"})
                self.assertEqual(renamed.status_code, 200, renamed.get_json())
                self.assertEqual(self.products.get(record.id).bld_no, middle)
                reply = self.client.post(f"/api/v1/products/{quote(middle, safe='')}/rename",
                                         json={"new_bld_no": code + "B"},
                                         headers={"Authorization": f"Bearer {token}", "Idempotency-Key": f"rename-any-{index}"})
                self.assertEqual(reply.status_code, 200, reply.get_json())
                self.assertEqual(self.products.get(record.id).bld_no, code + "B")

    def test_rename_keeps_committed_media_when_commit_acknowledgement_fails(self):
        from app.database import _ClosingConnection

        token = self.create_internal_api_token(scopes=["products:admin"])
        source = self.products.save(dict(bld_no="K333"), actor="first", drawing_file=drawing("old"),
                                    image_files=[(1, image("red"))])
        original = _ClosingConnection.commit

        def commit(db):
            renamed = db.in_transaction and db.execute("SELECT 1 FROM products WHERE bld_no='K334'").fetchone()
            original(db)
            if renamed:
                raise sqlite3.OperationalError("commit reply lost")

        def send():
            headers = {"Authorization": f"Bearer {token}", "Idempotency-Key": "rename-lost-reply"}
            return self.client.post("/api/v1/products/K333/rename", headers=headers, json={"new_bld_no": "K334"})

        with patch.object(_ClosingConnection, "commit", commit), self.assertLogs(level="ERROR"):
            success = send()
        self.assertEqual(success.status_code, 200, success.get_json())
        self.assertEqual(self.products.get(source.id).bld_no, "K334")
        pdf, images = self.root / "data/drawings/pdf", self.root / "data/product_images"
        self.assertEqual((pdf / "K334.pdf").read_bytes(), drawing("old").read())
        self.assertFalse((pdf / "K333.pdf").exists())
        self.assertTrue((images / "K334_1.webp").is_file())
        self.assertTrue((images / "thumbs/K334_1.webp").is_file())
        self.assertFalse((images / "K333_1.webp").exists())
        replay = send()
        self.assertEqual(replay.headers["Idempotency-Replayed"], "true")
        self.assertEqual(replay.get_json(), success.get_json())

    def test_rename_rolls_back_files_and_key_before_releasing_writer_on_api_failure(self):
        from app.platform import idempotency
        from app.database import _ClosingConnection
        from app.modules.products.repository import SQLiteProductRepository

        token = self.create_internal_api_token(scopes=["products:admin"])
        restore = SQLiteProductRepository.rollback_rename_media

        def verify_lock(repository):
            with self.web.connect(self.web.DB_PATH) as contender:
                contender.execute("PRAGMA busy_timeout=0")
                with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                    contender.execute("BEGIN IMMEDIATE")
            restore(repository)

        for index, fault in enumerate(("audit", "response", "commit")):
            with self.subTest(fault=fault):
                old, new = f"K310{index}", f"K320{index}"
                source = self.products.save(dict(bld_no=old), actor="first", drawing_file=drawing("old"),
                                            image_files=[(1, image("red"))])
                pdf = self.root / "data/drawings/pdf"
                images = self.root / "data/product_images"

                def send():
                    headers = {"Authorization": f"Bearer {token}", "Idempotency-Key": f"rename-fault-{fault}"}
                    return self.client.post(f"/api/v1/products/{old}/rename", headers=headers, json={"new_bld_no": new})

                if fault == "commit":
                    original = _ClosingConnection.commit

                    def commit(db):
                        if db.in_transaction and db.execute("SELECT 1 FROM products WHERE bld_no=?", (new,)).fetchone():
                            raise sqlite3.OperationalError("commit failed")
                        return original(db)

                    failure = patch.object(_ClosingConnection, "commit", commit)
                else:
                    where = "record_api_mutation" if fault == "audit" else "_complete"
                    failure = patch.object(idempotency, where, side_effect=RuntimeError("write failed"))
                with (failure, patch.object(SQLiteProductRepository, "rollback_rename_media", verify_lock),
                      self.assertLogs("app.platform.api_errors", level="ERROR")):
                    self.assertEqual(send().status_code, 500)
                self.assertEqual(self.products.get(source.id), source)
                self.assertTrue((images / f"{old}_1.webp").is_file())
                self.assertTrue((images / "thumbs" / f"{old}_1.webp").is_file())
                self.assertEqual((pdf / f"{old}.pdf").read_bytes(), drawing("old").read())
                self.assertFalse((pdf / f"{new}.pdf").exists())
                self.assertFalse((images / f"{new}_1.webp").exists())
                success = send()
                self.assertEqual(success.status_code, 200, success.get_json())
                self.assertEqual(self.products.get(source.id).bld_no, new)
                self.assertEqual((pdf / f"{new}.pdf").read_bytes(), drawing("old").read())
                replay = send()
                self.assertEqual(replay.headers["Idempotency-Replayed"], "true")
                self.assertEqual(replay.get_json(), success.get_json())
