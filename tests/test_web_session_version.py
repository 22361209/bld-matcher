from __future__ import annotations

import sqlite3
import unittest
from contextlib import closing
from unittest.mock import patch

from tests.web_app_test_base import WebAppTestBase


class SessionVersionMigrationTests(unittest.TestCase):
    def test_existing_accounts_are_preserved_and_repeated_migration_keeps_revocations(self):
        from app.migrations import MIGRATIONS, run_migrations

        with closing(sqlite3.connect(":memory:")) as db:
            db.row_factory = sqlite3.Row
            db.execute("CREATE TABLE users(id INTEGER PRIMARY KEY, username TEXT, password_hash TEXT, active INTEGER)")
            db.execute("INSERT INTO users VALUES (1, 'sample', 'original', 1), (2, 'inactive', 'retained', 0)")
            db.execute("CREATE TABLE schema_migrations(id TEXT PRIMARY KEY)")
            db.executemany("INSERT INTO schema_migrations(id) VALUES (?)",
                           [(key,) for key, _ in MIGRATIONS if key != "057_user_session_version"])
            db.commit()
            run_migrations(db)
            self.assertEqual(
                [tuple(row) for row in db.execute("SELECT * FROM users ORDER BY id")],
                [(1, "sample", "original", 1, 0), (2, "inactive", "retained", 0, 0)],
            )
            db.execute("UPDATE users SET session_version = 2 WHERE id = 1")
            db.execute("DELETE FROM schema_migrations WHERE id = '057_user_session_version'")
            db.commit()
            run_migrations(db)
            self.assertEqual(db.execute("SELECT session_version FROM users WHERE id = 1").fetchone()[0], 2)


class WebSessionVersionTests(WebAppTestBase):
    def setUp(self):
        from app.modules.admin.factory import get_admin_service

        self.admin = get_admin_service()
        self.identity = {"username": self._testMethodName[:55], "active": "1", "role": "viewer"}
        self.user_id = self.admin.save_user({**self.identity, "password": "initial-fixture"}, actor="007")
        self.first = self.sign_in()
        self.other = self.sign_in()

    def sign_in(self, password="initial-fixture"):
        client = self.web.app.test_client()
        client.post("/login", data={"username": self.identity["username"], "password": password})
        self.assertEqual(client.get("/account/password").status_code, 200)
        return client

    def account_edit(self, **fields):
        user = self.admin.access_page(editing_user_id=self.user_id).editing_user
        self.admin.save_user(
            {**self.identity, "id": self.user_id, "revision": user["revision"], **fields}, actor="007"
        )

    def assert_signed_out(self, client):
        response = client.get("/account/password", headers={"Accept": "application/json"})
        self.assertEqual(response.status_code, 401)
        self.assertIn("重新登录", response.get_json()["error"])
        with client.session_transaction() as current:
            self.assertNotIn("user_id", current)

    def test_self_service_keeps_only_the_browser_that_changed_the_password(self):
        form = {"new_password": "new-fixture", "confirm_password": "new-fixture"}
        rejected = self.first.post("/account/password", data={**form, "old_password": "wrong"})
        self.assertEqual(rejected.status_code, 400)
        self.assertEqual(self.other.get("/account/password").status_code, 200)
        with self.other.session_transaction() as previous:
            # A pre-057 signed session has no version field.
            previous.pop("session_version")
        self.assertEqual(self.other.get("/account/password").status_code, 200)
        changed = self.first.post("/account/password", data={**form, "old_password": "initial-fixture"})
        self.assertEqual(changed.status_code, 302)
        self.assertEqual(self.first.get("/account/password").status_code, 200)
        with self.first.session_transaction() as current:
            self.assertEqual(current["session_version"], 1)
        self.assert_signed_out(self.other)
        self.sign_in("new-fixture")

    def test_admin_reset_revokes_both_sessions_even_for_the_same_password(self):
        self.account_edit(display_name="Updated")
        self.assertEqual(self.first.get("/account/password").status_code, 200)
        self.assertEqual(self.other.get("/account/password").status_code, 200)
        self.account_edit(password="initial-fixture")
        self.assert_signed_out(self.first)
        self.assert_signed_out(self.other)
        self.sign_in()

    def test_deactivation_is_permanent_for_old_sessions_even_after_reactivation(self):
        self.account_edit(active="0")
        response = self.first.get("/account/password", headers={"Accept": "application/json"})
        self.assertEqual(response.status_code, 403)
        self.account_edit(active="1")
        self.assert_signed_out(self.first)
        self.assert_signed_out(self.other)
        self.sign_in()

    def test_failed_audit_rolls_back_password_and_session_version(self):
        with patch("app.modules.admin.persistence.log_event", side_effect=RuntimeError("audit unavailable")):
            with self.assertRaises(RuntimeError):
                self.account_edit(password="not-committed")
        self.assertEqual(self.admin.user(self.user_id)["session_version"], 0)
        self.assertEqual(self.first.get("/account/password").status_code, 200)
        self.assertEqual(self.other.get("/account/password").status_code, 200)
        self.sign_in()

    def test_password_change_checks_the_current_session_version_inside_the_write_transaction(self):
        self.account_edit(password="initial-fixture")
        with self.assertRaisesRegex(ValueError, "重新登录"):
            self.admin.change_password(
                self.user_id, old_password="initial-fixture", new_password="new-fixture",
                actor=self.identity["username"], session_version=0,
            )
        self.assertEqual(self.admin.user(self.user_id)["session_version"], 1)
