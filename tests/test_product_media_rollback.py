from __future__ import annotations

import sqlite3
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

from PIL import Image
from werkzeug.datastructures import FileStorage

from tests.web_app_test_base import WebAppTestBase


def image(color: str) -> FileStorage:
    stream = BytesIO()
    Image.new("RGB", (64, 64), color).save(stream, format="PNG")
    stream.seek(0)
    return FileStorage(stream=stream, filename="test.png")


def drawing(name: str) -> FileStorage:
    return FileStorage(stream=BytesIO(f"%PDF-1.4\n{name}\n%%EOF".encode()), filename=f"{name}.pdf")


class ProductMediaRollbackTests(WebAppTestBase):
    def setUp(self):
        from app.modules.products.factory import get_product_service

        self.service = get_product_service()
        self.code = f"ROLLBACK-{self._testMethodName}"
        self.original = self.service.save(
            {"bld_no": self.code, "item": "original"},
            image_files=[(1, image("blue")), (2, image("orange"))],
            drawing_file=drawing("original"), actor="tester",
        )
        self.before = self.files()

    def files(self):
        data = self.root / "data"
        return {
            path.relative_to(data).as_posix(): path.read_bytes()
            for folder in ("product_images", "drawings")
            for path in (data / folder).rglob("*") if path.is_file()
        }

    def replace_all(self):
        return self.service.save(
            {"bld_no": self.code, "item": "revised"},
            image_files=[(1, image("red")), (2, image("purple")), (3, image("yellow"))],
            drawing_file=drawing("new"), actor="tester",
        )

    def assert_unchanged(self):
        self.assertEqual(self.service.get(self.original.id), self.original)
        self.assertEqual(self.files(), self.before)

    def test_archive_error_keeps_unmoved_image_and_thumbnail(self):
        with patch("app.product_media._archive_path", side_effect=PermissionError("archive unavailable")):
            with self.assertRaises(PermissionError):
                self.replace_all()
        self.assert_unchanged()

    def test_error_archiving_second_image_restores_first_pair(self):
        from app.product_media import _archive_path

        def fail_second(code, path):
            if path.name.endswith("_2.webp"):
                raise PermissionError("second image")
            return _archive_path(code, path)

        with patch("app.product_media._archive_path", side_effect=fail_second):
            with self.assertRaises(PermissionError):
                self.replace_all()
        self.assert_unchanged()

    def test_thumbnail_staging_error_leaves_no_partial_image(self):
        from app.product_media import atomic_write_bytes

        def fail_thumbnail(path, payload):
            if path.parent.name == "thumbs":
                raise OSError("thumbnail")
            atomic_write_bytes(path, payload)

        with patch("app.product_media.atomic_write_bytes", side_effect=fail_thumbnail):
            with self.assertRaisesRegex(OSError, "thumbnail"):
                self.replace_all()
        self.assert_unchanged()

    def test_drawing_publish_error_after_archiving_restores_original(self):
        replace = Path.replace

        def fail_drawing(source, target):
            if source.name.endswith(".uploading.pdf"):
                raise OSError("publish PDF")
            return replace(source, target)

        with patch.object(Path, "replace", fail_drawing):
            with self.assertRaisesRegex(OSError, "publish PDF"):
                self.service.save_drawing(self.original.id, drawing("new"), actor="tester")
        self.assert_unchanged()

    def test_drawing_audit_error_restores_both_pairs_and_pdf_and_removes_new_files(self):
        from app.modules.products.repository import log_event

        def fail_drawing(connection, action, *args):
            if action == "上传图纸":
                raise OSError("cannot audit")
            return log_event(connection, action, *args)

        with patch("app.modules.products.repository.log_event", side_effect=fail_drawing):
            with self.assertRaisesRegex(OSError, "cannot audit"):
                self.replace_all()
        self.assert_unchanged()

    def test_commit_failure_restores_images_and_drawing(self):
        with patch("app.modules.products.repository.SQLiteProductUnitOfWork.commit", side_effect=OSError("commit")):
            with self.assertRaisesRegex(OSError, "commit"):
                self.replace_all()
        self.assert_unchanged()

    def test_failed_copy_with_overrides_restores_preexisting_media_and_history(self):
        target = "ORPHAN-TARGET"
        data = self.root / "data"
        for relative in (
            f"product_images/{target}_1.webp",
            f"product_images/thumbs/{target}_1.webp",
            f"product_images/archive/{target}/history.webp",
            f"drawings/pdf/{target}.pdf",
            f"drawings/archive/{target}/history.pdf",
        ):
            path = data / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(relative.encode())
        self.before = self.files()
        with patch("app.modules.products.repository.SQLiteProductUnitOfWork.commit", side_effect=OSError("commit")):
            with self.assertRaisesRegex(OSError, "commit"):
                self.service.copy_as_new(
                    self.original.id, {"bld_no": target}, actor="tester",
                    image_files=[(1, image("red"))], drawing_file=drawing("override"),
                )
        self.assertIsNone(self.service.find_by_bld(target))
        self.assert_unchanged()

    def test_concurrent_copy_claims_target_before_lookup_and_keeps_first_media(self):
        from app.modules.products.repository import SQLiteProductRepository, SQLiteProductUnitOfWork
        from app.modules.products.service import ProductService

        def no_wait(path):
            connection = self.web.connect(path)
            connection.execute("PRAGMA busy_timeout = 0")
            return connection

        rival = ProductService(
            lambda: SQLiteProductUnitOfWork(self.web.DB_PATH, connection_factory=no_wait),
            lambda: None, lambda: {},
        )
        target = "SAME-COPY-TARGET"
        lookup = SQLiteProductRepository.get_by_bld
        attempted = False

        def competing_copy():
            rival.copy_as_new(
                self.original.id, {"bld_no": target, "item": "second"}, actor="other",
                image_files=[(1, image("red"))], drawing_file=drawing("second"),
            )

        def interleaved_lookup(repository, code):
            nonlocal attempted
            result = lookup(repository, code)
            if code == target and result is None and not attempted:
                attempted = True
                # Inject the competing copy precisely between lookup and upsert.
                with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                    competing_copy()
            return result

        with patch.object(SQLiteProductRepository, "get_by_bld", interleaved_lookup):
            first = self.service.copy_as_new(
                self.original.id, {"bld_no": target, "item": "first"}, actor="tester",
                drawing_file=drawing("first"),
            )
        self.assertTrue(attempted)
        first_files = self.files()
        with self.assertRaisesRegex(ValueError, "已存在"):
            competing_copy()
        self.assertEqual(self.service.find_by_bld(target), first)
        self.assertEqual(self.files(), first_files)
        self.assertEqual(first_files[first.drawing_path], drawing("first").read())

    def test_standalone_drawing_and_deletions_roll_back_on_audit_failure(self):
        product_id = self.original.id
        for action in (
            lambda: self.service.save_drawing(product_id, drawing("new"), actor="tester"),
            lambda: self.service.delete_drawing(product_id, actor="tester"),
            lambda: self.service.delete_image(product_id, 1, actor="tester"),
        ):
            with patch("app.modules.products.repository.log_event", side_effect=OSError("audit")):
                with self.assertRaisesRegex(OSError, "audit"):
                    action()
            self.assert_unchanged()

    def test_success_keeps_archives_and_discards_temporary_files(self):
        updated = self.replace_all()
        self.assertEqual(updated.drawing_original_name, "new.pdf")
        self.assertEqual(updated.item, "revised")
        after = self.files()
        archives = [value for key, value in after.items() if f"/archive/{self.code}/" in key]
        self.assertEqual(len(archives), 3)
        for number in (1, 2):
            path = f"product_images/{self.code}_{number}.webp"
            self.assertIn(self.before[path], archives)
            self.assertNotEqual(after[path], self.before[path])
            thumb = f"product_images/thumbs/{self.code}_{number}.webp"
            self.assertNotEqual(after[thumb], self.before[thumb])
        self.assertIn(self.before[self.original.drawing_path], archives)
        self.assertEqual(after[updated.drawing_path], drawing("new").read())
        self.assertIn(f"product_images/thumbs/{self.code}_3.webp", after)
        self.assertFalse(any(name.endswith((".uploading", ".replaced", ".tmp")) for name in after))
