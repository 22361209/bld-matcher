from __future__ import annotations

import sqlite3
import unittest
from contextlib import closing
from unittest.mock import patch

from tests.web_app_test_base import WebAppTestBase


class OwnerBindingMigrationTests(unittest.TestCase):
    def test_upgrade_only_binds_stable_older_accounts_and_preserves_business_rows(self):
        from app.database import SCHEMA
        from app.migrations import MIGRATIONS, run_migrations

        with closing(sqlite3.connect(":memory:")) as db:
            db.row_factory = sqlite3.Row
            db.executescript(SCHEMA)
            with patch("app.migrations.MIGRATIONS", tuple(m for m in MIGRATIONS if m[0] < "058")):
                run_migrations(db)
            db.execute("""INSERT INTO development_projects(id,core_number,title,created_by,created_at,updated_at)
                          VALUES ('p','8461','历史项目','owner','2026-01-01','2026-01-01')""")
            for name, created in (("owner", "2025-11-01"), ("reused", "2026-05-01")):
                db.execute("INSERT INTO users(username, password_hash, created_at, updated_at) VALUES (?, 'x', ?, ?)",
                           (name, created, created))
                db.execute("""INSERT INTO development_branches(id,project_id,code,owner_username,created_by,created_at,updated_at)
                              VALUES (?, 'p', ?, ?, 'owner', '2026-01-01','2026-01-01')""", (name, name, name))
            db.commit()
            original = list(db.execute("SELECT * FROM development_branches"))
            run_migrations(db)
            run_migrations(db)
            self.assertEqual(original, list(db.execute("SELECT * FROM development_branches")))
            self.assertEqual([row[0] for row in db.execute("SELECT branch_id FROM development_branch_owners")], ["owner"])
            self.assertEqual(list(db.execute("PRAGMA foreign_key_check(development_branch_owners)")), [])


class OwnerAccountBindingTests(WebAppTestBase):
    def setUp(self):
        from app.modules.admin.factory import get_admin_service

        self.login()
        self.admin = get_admin_service()

    def create_owner(self, username):
        self.account = {"username": username, "active": "1", "password": "temporary-pw", "role": "viewer",
                        "permission_overrides": {"view_development": "allow", "edit_development": "allow"}}
        self.owner = self.admin.save_user(self.account, actor="007")

    def rename(self, username):
        revision = self.admin.access_page(editing_user_id=self.owner).editing_user["revision"]
        self.admin.save_user({**self.account, "id": self.owner, "username": username, "password": "",
                              "revision": revision}, actor="007")

    def test_customer_selection_rechecks_the_account_not_just_the_login(self):
        from app.modules.customers.factory import get_customer_service

        self.create_owner("sales01")
        service = get_customer_service()
        customer = service.create("旧表单测试", actor="007")
        url = f"/customers/{customer.id}"
        self.assertIn(f'value="{self.owner}:sales01"', self.client.get(url).text)
        self.rename("sales02")
        self.admin.save_user(self.account, actor="007")

        def assign(selection):
            return self.client.post(url + "/owner", data={"version": customer.edit_version, "owner_username": selection},
                                    headers={"Accept": "application/json"})

        self.assertEqual(assign(f"{self.owner}:sales01").status_code, 409)
        self.assertEqual(assign("sales01").status_code, 409)
        self.assertEqual(service.get(customer.id).owner_username, "")
        self.assertEqual(assign(f"{self.owner}:sales02").status_code, 200)
        self.assertEqual(service.get(customer.id).owner_username, "sales02")

    def test_unverified_name_is_not_implicitly_assigned_on_creation_or_edit(self):
        from app.modules.development.factory import get_development_service

        service = get_development_service()
        project = service.create_project({"core_number": "8462", "title": "旧名", "owner_username": "olddev"},
                                         actor="007")["project"]
        pid = project["id"]
        url = f"/development/{pid}"
        form = self.client.get(url).text.split(f'action="{url}/branches/add"')[1].split("</form>")[0]
        self.assertIn('name="owner_username" type="text" value=""', form)
        data = service.add_branch(pid, {"code": "K8462LA", "owner_username": "olddev"},
                                  expected_version=project["version"], actor="007")
        bid = data["branches"][0]["id"]
        self.create_owner("olddev")
        self.assertIn(f'name="confirm_owner_id" value="{self.owner}"', self.client.get(url).text)
        form = {"owner_username": "olddev", "code": "K8462LA", "side": "left", "drawing_required": "1",
                "drawing_status": "not_started", "expected_version": data["project"]["version"]}
        edit = f"{url}/branches/{bid}/update"
        self.assertEqual(self.client.post(edit, data=form).status_code, 302)
        detail = service.detail(pid)
        self.assertTrue(detail["branches"][0]["owner_unverified"])
        form.update(expected_version=detail["project"]["version"], confirm_owner_id=str(self.owner))
        self.rename("newdev")
        new_id = self.admin.save_user(self.account, actor="007")
        self.assertEqual(self.client.post(edit, data=form).status_code, 409)
        form["confirm_owner_id"] = str(new_id)
        self.assertEqual(self.client.post(edit, data=form).status_code, 302)
        self.assertFalse(service.detail(pid)["branches"][0]["owner_unverified"])

    def test_development_owner_survives_rename_reuse_and_another_rename_after_confirmation(self):
        from app.modules.development.factory import get_development_service

        self.create_owner("dev01")
        service = get_development_service()
        project = service.create_project({"core_number": "8461", "title": "账号归属"}, actor="007")["project"]
        pid = project["id"]
        data = service.add_branch(pid, {"code": "K8461LA", "owner_username": "dev01", "production_ready": 1,
                                      "drawing_required": 0, "drawing_reason": "免图"},
                                  expected_version=project["version"], actor="007")
        branch = data["branches"][0]["id"]
        original = service.add_component(pid, branch, {"name": "球销", "task": {
            "drawing_required": 0, "drawing_reason": "免图", "owner_username": "007",
            "status": "completed", "actual_date": "2026-10-01",
        }}, expected_version=data["project"]["version"], actor="007")
        self.rename("dev02")
        self.admin.save_user(self.account, actor="007")
        version = service.detail(pid)["project"]["version"]
        self.assertGreater(version, original["project"]["version"])

        def confirm(username):
            client = self.web.app.test_client()
            client.post("/login", data={"username": username, "password": self.account["password"]})
            return client.post(f"/development/{pid}/branches/{branch}/confirm", data={"expected_version": version})

        self.assertEqual(confirm("dev01").status_code, 400)
        self.assertEqual(confirm("dev02").status_code, 302)
        self.rename("dev03")
        current, = service.detail(pid)["branches"]
        self.assertEqual((current["owner_username"], current["confirmed_by"], current["status"]),
                         ("dev03", "dev03", "completed"))
