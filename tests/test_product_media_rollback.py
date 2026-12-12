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

    def test_delete_preserves_drawing_in_archive_instead_of_reusing_by_name(self):
        from app.drawings import product_drawing_path

        self.service.delete(self.original.id, actor="tester")
        fresh = self.service.save({"bld_no": self.code}, actor="tester")
        self.assertIsNone(product_drawing_path(fresh.web_payload()))
        self.assertTrue(any("/archive/" in name and data == self.before[self.original.drawing_path]
                            for name, data in self.files().items()))

    def test_product_delete_rolls_media_back_with_failed_audit(self):
        with patch("app.modules.products.repository.log_event", side_effect=RuntimeError("audit unavailable")):
            with self.assertRaises(RuntimeError):
                self.service.delete(self.original.id, actor="tester")
        self.assert_unchanged()

    def test_deleted_product_images_and_legacy_files_do_not_reappear_on_recreation(self):
        from app.helpers import _data_product_image_name

        legacy = self.root / "data" / "product_images" / f"{self.code}-3.png"
        legacy.write_bytes(image("green").read())
        self.assertEqual(_data_product_image_name(self.code, 3), legacy.name)
        self.service.delete(self.original.id, actor="tester")
        fresh = self.service.save({"bld_no": self.code}, actor="tester")
        for slot in (1, 2, 3):
            self.assertEqual(_data_product_image_name(fresh.bld_no, slot), "")
        after = self.files()
        archived = [data for path, data in after.items() if path.startswith(f"product_images/archive/{self.code}/")]
        self.assertIn(image("green").read(), archived)
        for slot in (1, 2):
            name = f"{self.code}_{slot}.webp"
            self.assertIn(self.before[f"product_images/{name}"], archived)
            self.assertNotIn(f"product_images/thumbs/{name}", after)
        self.assertFalse(any(name.endswith(".replaced") for name in after))

    def test_empty_slots_on_new_or_renamed_products_cannot_pick_up_another_products_images(self):
        target = self.code + "_2"
        with self.assertRaisesRegex(ValueError, "图片归属"):
            self.service.save({"bld_no": target}, actor="tester")
        self.assertIsNone(self.service.find_by_bld(target))
        old = self.service.save({"bld_no": "RENAME-EMPTY"}, actor="tester", image_files=[(2, image("green"))])
        before = self.files()
        with self.assertRaisesRegex(ValueError, "图片归属"):
            self.service.rename_bld_no(old.bld_no, target, actor="tester", backup_path=self.root / "rename.sqlite3")
        self.assertIsNone(self.service.find_by_bld(target))
        self.assertEqual(self.service.get(old.id), old)
        self.assertEqual(self.files(), before)

    def _legacy_images(self):
        images = self.root / "data" / "product_images"
        for directory in (images, images / "thumbs"):
            (directory / f"{self.code}_2.webp").rename(directory / f"{self.code}-2.webp")
        with self.web.connect(self.web.DB_PATH) as connection:
            connection.execute("UPDATE products SET image_path='', image_path_2='' WHERE id=?", (self.original.id,))
        return images

    def test_empty_slots_copy_and_rename_legacy_images_and_thumbnails(self):
        from app.helpers import _data_product_image_name

        images = self._legacy_images()
        copied = self.service.copy_as_new(self.original.id, {"bld_no": "K9011"}, actor="tester")
        self.assertEqual(_data_product_image_name(self.code, 2), f"{self.code}-2.webp")
        backup = self.root / "legacy-rename.sqlite3"
        self.service.rename_bld_no(self.code, "K9020", actor="tester", backup_path=backup)
        renamed = self.service.get(self.original.id)
        for product in (copied, renamed):
            for slot, reference in enumerate((product.image_path, product.image_path_2), 1):
                name = f"{product.bld_no}_{slot}.webp"
                self.assertEqual(reference, f"data_product_images/{name}")
                for folder in (images, images / "thumbs"):
                    with Image.open(folder / name) as photo:
                        self.assertEqual(photo.format, "WEBP")
        with sqlite3.connect(backup) as database:
            self.assertEqual(database.execute("SELECT image_path, image_path_2 FROM products WHERE id=?",
                                              (self.original.id,)).fetchone(), ("", ""))
        old = self.service.save({"bld_no": self.code}, actor="tester")
        for slot in (1, 2):
            self.assertEqual(_data_product_image_name(old.bld_no, slot), "")
            self.assertEqual((images / f"K9020_{slot}.webp").read_bytes(),
                             self.before[f"product_images/{self.code}_{slot}.webp"])

    def test_legacy_rename_rolls_back_and_shared_or_duplicate_sources_cannot_move(self):
        images = self._legacy_images()
        before = self.files()
        old = self.service.get(self.original.id)
        backup = self.root / "rollback-legacy.sqlite3"
        with patch("app.modules.products.persistence.log_event", side_effect=RuntimeError("audit unavailable")):
            with self.assertRaisesRegex(RuntimeError, "audit"):
                self.service.rename_bld_no(self.code, "K9021", actor="tester", backup_path=backup)
        self.assertEqual(self.files(), before)
        self.assertEqual(self.service.get(self.original.id), old)
        duplicate = images / f"{self.code}_2.webp"
        duplicate.write_bytes((images / f"{self.code}-2.webp").read_bytes())
        with self.assertRaisesRegex(ValueError, "多张旧图片"):
            self.service.rename_bld_no(self.code, "K9021", actor="tester", backup_path=backup)
        duplicate.unlink()
        other = self.service.save({"bld_no": "SHARED-LEGACY"}, actor="tester")
        with self.web.connect(self.web.DB_PATH) as db:
            db.execute("UPDATE products SET image_path=? WHERE id=?",
                       (f"data_product_images/{self.code}-2.webp", other.id))
        with self.assertRaisesRegex(ValueError, "图片归属"):
            self.service.rename_bld_no(self.code, "K9021", actor="tester", backup_path=backup)
        with self.assertRaisesRegex(ValueError, "图片归属"):
            self.service.copy_as_new(self.original.id, {"bld_no": "K9021"}, actor="tester")
        self.assertIsNone(self.service.find_by_bld("K9021"))
        self.assertEqual(self.files(), before)

    def test_explicit_image_path_cannot_reassign_another_product_slot(self):
        with self.assertRaisesRegex(ValueError, "图片归属"):
            self.service.save({"bld_no": "OTHER", "image_path": self.original.image_path_2}, actor="tester")
        self.assertIsNone(self.service.find_by_bld("OTHER"))
        self.assert_unchanged()

    def test_deleting_product_preserves_images_and_thumbnails_still_owned_by_a_survivor(self):
        other = self.service.save({"bld_no": "OLD-SHARED"}, actor="tester")
        with self.web.connect(self.web.DB_PATH) as connection:
            connection.execute("UPDATE products SET image_path=? WHERE id=?", (self.original.image_path_2, other.id))
        self.service.delete(self.original.id, actor="tester")
        after = self.files()
        for folder in ("product_images", "product_images/thumbs"):
            name = f"{folder}/{self.code}_2.webp"
            self.assertEqual(after[name], self.before[name])
            self.assertNotIn(f"{folder}/{self.code}_1.webp", after)

    def test_media_name_collision_never_overwrites_another_product(self):
        for kind in ("drawing", "image"):
            code = f"KA/{kind}"
            files = {"drawing_file": drawing("one")} if kind == "drawing" else {"image_files": [(1, image("red"))]}
            self.service.save({"bld_no": code}, actor="tester", **files)
            before = self.files()
            other = code.replace("/", "_")
            files = {"drawing_file": drawing("two")} if kind == "drawing" else {"image_files": [(1, image("blue"))]}
            with self.assertRaisesRegex(ValueError, "冲突|占用"):
                self.service.save({"bld_no": other}, actor="tester", **files)
            self.assertEqual(before, self.files())
            self.assertIsNone(self.service.find_by_bld(other))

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
