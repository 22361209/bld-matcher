from __future__ import annotations

import hashlib
import io
import json
import os
import sqlite3
import stat
import tempfile
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from app.database import connect
from app.migrations import MIGRATIONS
from tools import backup_local_runtime as backup
from tools import rehearse_local_restore as restore


class LocalRestoreRehearsalTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.project = self.root / "project"
        self.backups = self.root / "backups"
        self.work = self.root / "scratch"
        self.work.mkdir()
        for folder in backup.RUNTIME_DIRS:
            (self.project / folder).mkdir(parents=True)
        (self.project / "uploads/empty").mkdir()
        (self.project / "outputs/test.txt").write_bytes(b"offline-file")
        (self.project / ".env").write_text("SECRET_KEY=private-fixture\n")
        with connect(self.project / backup.DATABASE_PATHS[0]) as db:
            db.execute("""
                INSERT INTO users(username, password_hash, role, created_at, updated_at)
                VALUES ('test', 'fixture', 'admin', '2025-01-01', '2025-01-01')
            """)
            db.execute("DELETE FROM schema_migrations WHERE id='056_catalog_price_permissions'")
        trial = self.project / backup.DATABASE_PATHS[1]
        trial.parent.mkdir()
        with closing(sqlite3.connect(trial)) as db:
            db.execute("CREATE TABLE costing_records(code TEXT PRIMARY KEY)")
            db.commit()
        with patch.object(backup, "ensure_service_stopped"), patch.dict(os.environ):
            for key in ("BLD_DATA_DIR", "BLD_UPLOAD_DIR", "BLD_OUTPUT_DIR"):
                os.environ.pop(key, None)
            self.source = backup.create_backup(self.project, self.backups)
        self.manifest = self.source / "manifest.json"
        self.original = self.manifest.read_bytes()
        self.enterContext(patch.object(tempfile, "gettempdir", return_value=str(self.work)))
        self.enterContext(patch.object(backup, "DEFAULT_BACKUP_ROOT", self.backups))

    def _replace_fixture(self, key, data):
        (self.source / key).write_bytes(data)
        manifest = json.loads(self.manifest.read_bytes())
        entry = next(item for item in manifest["files"] if item["path"] == key)
        entry.update(sha256=hashlib.sha256(data).hexdigest(), size=len(data))
        self.manifest.write_text(json.dumps(manifest))

    def _expect_failure(self, path=None):
        with self.assertRaises(restore.RestoreError):
            with restore.restored_copy(path):
                self.fail("An invalid backup must not be exposed to the caller")
        self.assertEqual(list(self.work.iterdir()), [])

    def test_real_backup_layout_rehearses_migrations_in_private_copy_only(self):
        before = backup._inventory(self.project)
        # A copied .env can contain arbitrary overrides. It is opaque backup data.
        self._replace_fixture(".env", b"SECRET_KEY=private-fixture\nBLD_DATA_DIR=/does-not-exist\n\xff")
        source_before = backup._inventory(self.source)
        with patch.dict(os.environ, {"BLD_DATA_DIR": "/ignored", "API_TOKEN": "not-for-the-child"}):
            with restore.restored_copy() as copy:
                self.assertNotEqual(copy.root, self.source)
                self.assertEqual(copy.database, copy.root / "data/products.sqlite3")
                self.assertEqual(stat.S_IMODE(copy.root.stat().st_mode), 0o700)
                self.assertEqual(stat.S_IMODE((copy.root / ".env").stat().st_mode), 0o600)
                self.assertEqual((copy.root / ".env").read_bytes(), (self.source / ".env").read_bytes())
                self.assertTrue((copy.root / "uploads/empty").is_dir())
                self.assertEqual((copy.root / "outputs/test.txt").read_bytes(), b"offline-file")
                self.assertFalse(copy.database.samefile(self.source / backup.DATABASE_PATHS[0]))
                self.assertEqual(copy.summary["files"], 4)
                self.assertEqual(copy.summary["databases"], 2)
                self.assertTrue(copy.summary["integrity"])
                self.assertTrue(copy.summary["ready"])
                self.assertTrue(copy.summary["business_probe"])
                self.assertEqual(copy.summary["migration"], MIGRATIONS[-1][0])
                self.assertEqual(copy.summary["file_audit"]["failures"], [])
                environment = copy.environment()
                self.assertNotIn("API_TOKEN", environment)
                self.assertNotEqual(environment["SECRET_KEY"], "private-fixture")
                self.assertEqual(environment["BLD_DATA_DIR"], str(copy.root / "data"))
        self.assertFalse(copy.root.parent.exists())
        self.assertEqual(source_before, backup._inventory(self.source))
        self.assertEqual(before, backup._inventory(self.project))

    def test_consumer_error_also_cleans_the_private_tree(self):
        with self.assertRaisesRegex(ValueError, "consumer"):
            with restore.restored_copy(self.source) as copy:
                raise ValueError("consumer")
        self.assertFalse(copy.root.parent.exists())

    def test_incomplete_latest_is_not_silently_replaced_by_earlier_success(self):
        latest = self.backups / "docker-desktop-29991231T235959+0800-ffffffff"
        latest.mkdir()
        (latest / "INCOMPLETE.json").write_text("{}")
        self._expect_failure()

    def test_strict_manifest_rejects_unsafe_paths_aliases_and_database_sidecars(self):
        for unsafe in ("../outside", "/tmp/outside", "data/../outside", "uploads/./x", "data//part",
                       "data\\part", "outputs/TEST.txt", ".env", "data/products.sqlite3-wal",
                       "data/costing-trial/costing.sqlite3-shm", "data/part\x00extra", "not-runtime/test"):
            with self.subTest(unsafe=unsafe):
                manifest = json.loads(self.original)
                manifest["files"].append(dict(manifest["files"][0], path=unsafe, method="file-copy"))
                self.manifest.write_text(json.dumps(manifest))
                self._expect_failure()
        self.assertFalse((self.source.parent / "outside").exists())

    def test_duplicate_keys_incomplete_status_and_wrong_capture_method_fail_closed(self):
        self.manifest.write_bytes(self.original.replace(b'"status":', b'"status":"complete","status":'))
        self._expect_failure()
        for field, value in (("status", "incomplete"), ("sqlite_integrity_check", "failed")):
            self.manifest.write_text(json.dumps(dict(json.loads(self.original), **{field: value})))
            self._expect_failure()
        manifest = json.loads(self.original)
        next(entry for entry in manifest["files"] if entry["path"] == backup.DATABASE_PATHS[0])["method"] = "file-copy"
        self.manifest.write_text(json.dumps(manifest))
        self._expect_failure()

    def test_detects_missing_extra_and_modified_files_before_migration(self):
        path = self.source / "outputs/test.txt"
        with patch.object(restore, "_rehearse") as rehearsal:
            extra = self.source / "uploads/unlisted.txt"
            extra.write_text("unlisted")
            self._expect_failure()
            extra.unlink()
            path.write_bytes(b"altered-file")
            self._expect_failure()
            path.unlink()
            self._expect_failure()
        rehearsal.assert_not_called()

    def test_symlinks_special_files_and_hardlinks_are_not_followed(self):
        outside = self.project / "outputs/test.txt"
        path = self.source / "outputs/test.txt"
        path.unlink()
        path.symlink_to(outside)
        self._expect_failure()
        path.unlink()
        os.link(outside, path)
        self._expect_failure()
        path.unlink()
        os.mkfifo(path)
        self._expect_failure()
        path.unlink()
        path.parent.rmdir()
        path.parent.symlink_to(outside.parent, target_is_directory=True)
        self._expect_failure()
        alias = self.backups / "alias"
        alias.symlink_to(self.source, target_is_directory=True)
        self._expect_failure(alias)
        self.assertEqual(outside.read_bytes(), b"offline-file")

    def test_invalid_databases_rejected_even_if_manifest_digest_matches(self):
        for key in reversed(backup.DATABASE_PATHS):
            original = (self.source / key).read_bytes()
            self._replace_fixture(key, b"not a database" * 90)
            self._expect_failure()
            self._replace_fixture(key, original)

    def test_database_identity_is_checked_before_migrations_even_with_valid_digest(self):
        fixture = self.root / "blank.sqlite3"
        with closing(sqlite3.connect(fixture)) as db:
            db.execute("VACUUM")
        for key in backup.DATABASE_PATHS:
            original = (self.source / key).read_bytes()
            self._replace_fixture(key, fixture.read_bytes())
            with self.assertRaisesRegex(restore.RestoreError, "snapshot-schema"):
                with restore.restored_copy():
                    self.fail("A valid empty SQLite file must not pass as a business database")
            self._replace_fixture(key, original)

    def test_rehearsal_reports_dangling_bom_links_in_legacy_backup(self):
        fixture = self.root / "broken.sqlite3"
        key = backup.DATABASE_PATHS[0]
        fixture.write_bytes((self.source / key).read_bytes())
        with closing(sqlite3.connect(fixture)) as db:
            db.execute("PRAGMA foreign_keys=OFF")
            db.execute("INSERT INTO bom_parts(code,name,kind,updated_at) VALUES ('W','W','assembly','2026-12-13')")
            db.execute("INSERT INTO bom_links VALUES ('bad','W','P',1,1,NULL,'2026-12-13')")
            db.commit()
        self._replace_fixture(key, fixture.read_bytes())
        with redirect_stderr(io.StringIO()) as stderr:
            self.assertEqual(restore.main([]), 1)
        self.assertEqual(json.loads(stderr.getvalue()), {
            "status": "failed", "error_code": "snapshot-references", "foreign_key_violations": 1,
        })
        self.assertEqual(list(self.work.iterdir()), [])

    def test_health_probe_does_not_bootstrap_an_admin_to_make_a_broken_copy_pass(self):
        fixture = self.root / "no-admin.sqlite3"
        with connect(fixture):
            pass
        self._replace_fixture(backup.DATABASE_PATHS[0], fixture.read_bytes())
        with self.assertRaisesRegex(restore.RestoreError, "migration-or-readiness-failed"):
            with restore.restored_copy():
                self.fail("A copy without an active administrator must fail readiness")
        self.assertEqual(list(self.work.iterdir()), [])

    def test_integrity_check_will_not_open_a_database_in_the_backup_tree(self):
        with patch.object(restore.sqlite3, "connect") as opened, self.assertRaises(restore.RestoreError):
            restore._integrity(self.source, self.source / backup.DATABASE_PATHS[0])
        opened.assert_not_called()

    def test_no_temporary_output_allowed_inside_backup_or_project(self):
        for unsafe in (self.source / "data", backup.PROJECT_DIR):
            with patch.object(tempfile, "gettempdir", return_value=str(unsafe)):
                self._expect_failure()
        self._expect_failure(backup.PROJECT_DIR)

    def test_cli_reports_only_counts_and_fails_on_defects_not_manual_review(self):
        def inspect(copy, files):
            copy.summary["file_audit"] = {
                "counts": {"products": 1}, "review": [{"id": "sensitive-file"}],
                "failures": [{"id": "sensitive-id"}] if failing else [],
            }

        for failing in (True, False):
            stdout = io.StringIO()
            with patch.object(restore, "_rehearse", side_effect=inspect), redirect_stdout(stdout):
                self.assertEqual(restore.main([]), int(failing))
            self.assertNotIn("sensitive", stdout.getvalue())
            self.assertTrue(json.loads(stdout.getvalue())["cleaned_up"])
        (self.source / ".env").write_text("private-fixture-altered")
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            self.assertEqual(restore.main([]), 1)
        self.assertNotIn("private-fixture", stderr.getvalue())
        self.assertNotIn(str(self.source), stderr.getvalue())
