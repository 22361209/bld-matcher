from __future__ import annotations

import re
import sqlite3
import tempfile
import unittest
from pathlib import Path

from app.database import connect
from app.migrations import (
    MIGRATIONS,
    _add_customer_identity_and_material_drawing_permissions,
    _add_editable_roles_and_user_permission_overrides,
    _add_product_view_permissions,
    _add_user_default_page,
    _add_user_mobile_default_page,
    _grant_view_product_prices_to_existing_roles,
    _revoke_view_product_prices_permission,
    _split_granular_permissions,
    run_migrations,
)
from app.modules.admin.persistence import ensure_default_admin, get_user
from app.modules.admin.repository import SQLiteAdminUnitOfWork
from app.modules.admin.service import AdminService
from app.platform.permissions import (
    ADMIN_ROLE_KEY,
    ALL_PERMISSION_KEYS,
    ASSIGNABLE_PERMISSION_KEYS,
    LEGACY_ROLE_PERMISSIONS,
    effective_permissions,
    permission_groups,
)


USER_TEMPLATE_FILES = (
    "users.html",
    "_users_account_permissions.html",
    "_users_account_list.html",
    "_users_role_permissions.html",
    "_users_role_list.html",
)
USER_STYLESHEET_FILES = (
    "users.css",
    "users_permissions.css",
    "users_lists.css",
    "users_responsive.css",
)


def _users_template_source(root: Path) -> str:
    return "\n".join((root / "templates" / name).read_text() for name in USER_TEMPLATE_FILES)


def _users_stylesheet_source(root: Path) -> str:
    return "\n".join((root / "static" / "pages" / name).read_text() for name in USER_STYLESHEET_FILES)


class _UpdateReader:
    source_name = "test"

    def read(self) -> list[dict[str, object]]:
        return []


class AdminPermissionTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.database_path = Path(self.temporary.name) / "data" / "permissions.sqlite3"
        with connect(self.database_path) as connection:
            ensure_default_admin(connection, username="root-admin", password="root-password")
            self.admin_id = int(
                connection.execute("SELECT id FROM users WHERE username = 'root-admin'").fetchone()[0]
            )
        self.service = AdminService(
            lambda: SQLiteAdminUnitOfWork(self.database_path),
            _UpdateReader(),
            lambda _stored, _password: False,
        )

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def _save_user(
        self,
        username: str,
        role: str,
        *,
        overrides: dict[str, str] | None = None,
    ) -> int:
        return self.service.save_user(
            {
                "username": username,
                "display_name": username,
                "password": "user-password",
                "role": role,
                "active": "1",
                "permission_overrides": overrides or {},
            },
            actor="root-admin",
            actor_user_id=self.admin_id,
        )

    def _edit_user(
        self,
        user_id: int,
        username: str,
        role: str,
        *,
        active: str = "1",
        overrides: dict[str, str] | None = None,
        actor_user_id: int | None = None,
    ) -> int:
        return self.service.save_user(
            {
                "id": user_id,
                "revision": self._user_revision(user_id),
                "username": username,
                "display_name": username,
                "password": "",
                "role": role,
                "active": active,
                "permission_overrides": overrides,
            },
            actor="root-admin",
            actor_user_id=self.admin_id if actor_user_id is None else actor_user_id,
        )

    def _user_revision(self, user_id: int) -> str:
        user = self.service.access_page(editing_user_id=user_id).editing_user
        assert user is not None
        return str(user["revision"])

    def _role_revision(self, role_key: str) -> str:
        role = self.service.access_page(editing_role_key=role_key).editing_role
        assert role is not None
        return str(role["revision"])

    def _delete_role(self, role_key: str) -> None:
        self.service.delete_role(role_key, actor="root-admin", expected_revision=self._role_revision(role_key))

    def test_migration_preserves_legacy_roles_and_permissions(self) -> None:
        for role_key in ("editor", "user", "viewer"):
            user_id = self._save_user(f"legacy-{role_key}", role_key)
            with connect(self.database_path) as connection:
                user = get_user(connection, user_id)
            assert user is not None
            self.assertEqual(set(user["permissions"]), LEGACY_ROLE_PERMISSIONS[role_key])
            self.assertEqual(user["permission_overrides"], {})

        with connect(self.database_path) as connection:
            admin = get_user(connection, self.admin_id)
            roles = {
                row["role_key"]: row
                for row in connection.execute("SELECT * FROM roles").fetchall()
            }
            migration = connection.execute(
                "SELECT 1 FROM schema_migrations WHERE id = ?",
                ("031_editable_roles_and_user_permission_overrides",),
            ).fetchone()
        assert admin is not None
        self.assertEqual(set(admin["permissions"]), ALL_PERMISSION_KEYS)
        self.assertEqual(roles[ADMIN_ROLE_KEY]["is_system"], 1)
        self.assertEqual(roles["editor"]["is_system"], 0)
        self.assertIsNotNone(migration)
        self.assertIn("046_cost_detail_permission", [identifier for identifier, _ in MIGRATIONS])

    def test_cost_details_migration_copies_existing_role_and_account_access_once(self) -> None:
        self.service.update_role_permissions(
            "editor", ["view_costs", "manage_costs"], actor="root-admin", expected_revision=self._role_revision("editor")
        )
        editor_id = self._save_user("cost-editor", "editor")
        denied_id = self._save_user("cost-denied", "editor", overrides={"view_costs": "deny"})
        allowed_id = self._save_user("cost-reader", "viewer", overrides={"view_costs": "allow"})
        viewer_id = self._save_user("catalog-viewer", "viewer")
        with connect(self.database_path) as connection:
            connection.execute("DELETE FROM schema_migrations WHERE id = '046_cost_detail_permission'")
            connection.commit()
            run_migrations(connection)
            for user_id, expected in (
                (editor_id, {"view_costs", "view_cost_list_full", "view_cost_details", "manage_costs"}),
                (denied_id, set()),
                (allowed_id, {"view_costs", "view_cost_list_full", "view_cost_details"}),
                (viewer_id, set()),
            ):
                with self.subTest(user_id=user_id):
                    user = get_user(connection, user_id)
                    assert user is not None
                    self.assertEqual({key for key in user["permissions"] if "cost" in key}, expected)
                    overrides = user["permission_overrides"]
                    self.assertEqual(overrides.get("view_costs"), overrides.get("view_cost_list_full"))
                    self.assertEqual(overrides.get("view_costs"), overrides.get("view_cost_details"))
            connection.execute("DELETE FROM role_permissions WHERE role_key = 'editor' AND permission = 'view_cost_list_full'")
            connection.commit()
            run_migrations(connection)
            editor = get_user(connection, editor_id)
            assert editor is not None
            self.assertEqual(editor["permissions"], ["view_costs"])

    def test_migration_seeds_unknown_historical_roles_idempotently(self) -> None:
        historical_path = Path(self.temporary.name) / "historical.sqlite3"
        connection = sqlite3.connect(historical_path)
        connection.row_factory = sqlite3.Row
        connection.executescript(
            """
            CREATE TABLE users (
              id INTEGER PRIMARY KEY,
              username TEXT NOT NULL,
              role TEXT NOT NULL,
              active INTEGER NOT NULL
            );
            INSERT INTO users VALUES (1, 'legacy', 'warehouse', 1);
            """
        )
        _add_editable_roles_and_user_permission_overrides(connection)
        _add_editable_roles_and_user_permission_overrides(connection)
        role = connection.execute(
            "SELECT name, is_system FROM roles WHERE role_key = 'warehouse'"
        ).fetchone()
        counts = connection.execute(
            "SELECT COUNT(*) FROM roles WHERE role_key = 'warehouse'"
        ).fetchone()[0]
        connection.close()
        self.assertEqual(role["name"], "warehouse")
        self.assertEqual(role["is_system"], 0)
        self.assertEqual(counts, 1)

    def test_migration_allows_partial_historical_database_without_users(self) -> None:
        historical_path = Path(self.temporary.name) / "partial.sqlite3"
        connection = sqlite3.connect(historical_path)
        connection.row_factory = sqlite3.Row

        _add_editable_roles_and_user_permission_overrides(connection)
        _add_editable_roles_and_user_permission_overrides(connection)

        admin = connection.execute(
            "SELECT is_system FROM roles WHERE role_key = ?",
            (ADMIN_ROLE_KEY,),
        ).fetchone()
        connection.close()
        self.assertIsNotNone(admin)
        self.assertEqual(admin["is_system"], 1)

    def test_migration_032_grants_view_product_prices_to_existing_roles(self) -> None:
        historical_path = Path(self.temporary.name) / "historical-032.sqlite3"
        connection = sqlite3.connect(historical_path)
        connection.row_factory = sqlite3.Row
        _add_editable_roles_and_user_permission_overrides(connection)
        connection.execute("DELETE FROM role_permissions WHERE permission = 'view_product_prices'")
        connection.execute(
            """
            INSERT INTO roles (role_key, name, description, is_system, created_at, updated_at)
            VALUES ('custom-role', '自建角色', '', 0, '2026-01-01', '2026-01-01')
            """
        )

        _grant_view_product_prices_to_existing_roles(connection)
        _grant_view_product_prices_to_existing_roles(connection)

        granted = {
            row["role_key"]
            for row in connection.execute(
                "SELECT role_key FROM role_permissions WHERE permission = 'view_product_prices'"
            ).fetchall()
        }
        counts = connection.execute(
            "SELECT COUNT(*) FROM role_permissions WHERE role_key = 'custom-role'"
        ).fetchone()[0]
        connection.close()
        self.assertEqual(granted, {"editor", "user", "viewer", "custom-role"})
        self.assertEqual(counts, 1)

    def test_migration_033_revokes_view_product_prices_everywhere(self) -> None:
        historical_path = Path(self.temporary.name) / "historical-033.sqlite3"
        connection = sqlite3.connect(historical_path)
        connection.row_factory = sqlite3.Row
        _add_editable_roles_and_user_permission_overrides(connection)
        _grant_view_product_prices_to_existing_roles(connection)
        connection.execute(
            """
            INSERT INTO user_permission_overrides (user_id, permission, effect, updated_at)
            VALUES (1, 'view_product_prices', 'allow', '2026-01-01')
            """
        )

        _revoke_view_product_prices_permission(connection)
        _revoke_view_product_prices_permission(connection)

        remaining = connection.execute(
            "SELECT COUNT(*) FROM role_permissions WHERE permission = 'view_product_prices'"
        ).fetchone()[0]
        remaining_overrides = connection.execute(
            "SELECT COUNT(*) FROM user_permission_overrides WHERE permission = 'view_product_prices'"
        ).fetchone()[0]
        connection.close()
        self.assertEqual(remaining, 0)
        self.assertEqual(remaining_overrides, 0)

    def test_migration_034_maps_and_retires_old_permissions(self) -> None:
        historical_path = Path(self.temporary.name) / "historical-034.sqlite3"
        connection = sqlite3.connect(historical_path)
        connection.row_factory = sqlite3.Row
        _add_editable_roles_and_user_permission_overrides(connection)
        timestamp = "2026-01-01"
        old_role_permissions = (
            "manage_customers",
            "manage_customer_prices",
            "view_customer_prices",
            "generate_purchase_contract",
            "manage_materials",
            "recognize_shipments",
        )
        connection.executemany(
            "INSERT OR IGNORE INTO role_permissions (role_key, permission, created_at) VALUES ('editor', ?, ?)",
            ((permission, timestamp) for permission in old_role_permissions),
        )
        connection.executemany(
            "INSERT OR IGNORE INTO user_permission_overrides (user_id, permission, effect, updated_at) VALUES (1, ?, 'deny', ?)",
            (("manage_customers", timestamp), ("manage_customer_prices", timestamp)),
        )

        _split_granular_permissions(connection)
        _split_granular_permissions(connection)

        editor_permissions = {
            row["permission"]
            for row in connection.execute(
                "SELECT permission FROM role_permissions WHERE role_key = 'editor'"
            ).fetchall()
        }
        overrides = {
            row["permission"]: row["effect"]
            for row in connection.execute("SELECT * FROM user_permission_overrides").fetchall()
        }
        retired = (
            "manage_customers",
            "manage_customer_prices",
            "generate_purchase_contract",
            "manage_materials",
            "recognize_shipments",
            "generate_shipping_notice",
        )
        connection.close()

        expected_new = {
            "view_customers",
            "add_customers",
            "edit_customers",
            "delete_customers",
            "add_customer_prices",
            "edit_customer_prices",
            "delete_customer_prices",
            "view_price_history",
            "view_contracts",
            "generate_contract",
            "manage_material_items",
            "manage_tube_items",
        }
        self.assertTrue(expected_new.issubset(editor_permissions))
        self.assertFalse(set(retired) & editor_permissions)
        self.assertFalse(set(retired) & set(overrides))
        for key in ("view_customers", "add_customers", "edit_customers", "delete_customers"):
            self.assertEqual(overrides.get(key), "deny")
        for key in ("add_customer_prices", "edit_customer_prices", "delete_customer_prices"):
            self.assertEqual(overrides.get(key), "deny")

    def test_migration_037_preserves_material_drawing_access_without_granting_identity_changes(self) -> None:
        historical_path = Path(self.temporary.name) / "historical-037.sqlite3"
        connection = sqlite3.connect(historical_path)
        connection.row_factory = sqlite3.Row
        _add_editable_roles_and_user_permission_overrides(connection)
        connection.execute("DELETE FROM role_permissions WHERE permission = 'view_material_drawings'")
        connection.execute(
            """
            INSERT INTO roles (role_key, name, description, is_system, created_at, updated_at)
            VALUES ('custom-role', '自建角色', '', 0, '2026-01-01', '2026-01-01')
            """
        )

        _add_customer_identity_and_material_drawing_permissions(connection)
        _add_customer_identity_and_material_drawing_permissions(connection)

        material_drawing_roles = {
            row["role_key"]
            for row in connection.execute(
                "SELECT role_key FROM role_permissions WHERE permission = 'view_material_drawings'"
            ).fetchall()
        }
        identity_change_roles = {
            row["role_key"]
            for row in connection.execute(
                """
                SELECT role_key FROM role_permissions
                WHERE permission = 'change_customer_identity' AND role_key != ?
                """,
                (ADMIN_ROLE_KEY,),
            ).fetchall()
        }
        custom_role_grants = connection.execute(
            "SELECT COUNT(*) FROM role_permissions WHERE role_key = 'custom-role'"
        ).fetchone()[0]
        connection.close()

        self.assertEqual(material_drawing_roles, {"editor", "user", "viewer", "custom-role"})
        self.assertEqual(identity_change_roles, set())
        self.assertEqual(custom_role_grants, 1)
        self.assertIn("change_customer_identity", ASSIGNABLE_PERMISSION_KEYS)
        self.assertIn("view_material_drawings", ASSIGNABLE_PERMISSION_KEYS)

    def test_migration_039_preserves_existing_product_reads_without_granting_future_roles(self) -> None:
        historical_path = Path(self.temporary.name) / "historical-039.sqlite3"
        connection = sqlite3.connect(historical_path)
        connection.row_factory = sqlite3.Row
        _add_editable_roles_and_user_permission_overrides(connection)
        connection.execute("DELETE FROM role_permissions WHERE permission IN ('view_products', 'view_product_drawings')")
        connection.execute(
            """
            INSERT INTO roles (role_key, name, description, is_system, created_at, updated_at)
            VALUES ('existing-role', '既有角色', '', 0, '2026-01-01', '2026-01-01')
            """
        )

        _add_product_view_permissions(connection)
        _add_product_view_permissions(connection)
        connection.execute(
            """
            INSERT INTO roles (role_key, name, description, is_system, created_at, updated_at)
            VALUES ('future-role', '后建角色', '', 0, '2026-01-01', '2026-01-01')
            """
        )
        existing_permissions = {
            row["permission"]
            for row in connection.execute(
                "SELECT permission FROM role_permissions WHERE role_key = 'existing-role'"
            ).fetchall()
        }
        future_permissions = {
            row["permission"]
            for row in connection.execute(
                "SELECT permission FROM role_permissions WHERE role_key = 'future-role'"
            ).fetchall()
        }
        connection.close()

        self.assertEqual(existing_permissions, {"view_products", "view_product_drawings"})
        self.assertEqual(future_permissions, set())

    def test_migration_040_adds_user_default_page_idempotently(self) -> None:
        historical_path = Path(self.temporary.name) / "historical-040.sqlite3"
        connection = sqlite3.connect(historical_path)
        connection.row_factory = sqlite3.Row
        connection.executescript(
            """
            CREATE TABLE users (
              id INTEGER PRIMARY KEY,
              username TEXT NOT NULL
            );
            INSERT INTO users (id, username) VALUES (1, 'legacy');
            """
        )

        _add_user_default_page(connection)
        _add_user_default_page(connection)
        columns = {row["name"] for row in connection.execute("PRAGMA table_info(users)").fetchall()}
        default_page = connection.execute("SELECT default_page FROM users WHERE id = 1").fetchone()[0]
        connection.close()

        self.assertIn("default_page", columns)
        self.assertEqual(default_page, "")

    def test_migration_041_adds_mobile_default_page_idempotently(self) -> None:
        historical_path = Path(self.temporary.name) / "historical-041.sqlite3"
        connection = sqlite3.connect(historical_path)
        connection.row_factory = sqlite3.Row
        connection.executescript(
            """
            CREATE TABLE users (
              id INTEGER PRIMARY KEY,
              username TEXT NOT NULL,
              default_page TEXT NOT NULL DEFAULT ''
            );
            INSERT INTO users (id, username, default_page) VALUES (1, 'legacy', 'products');
            """
        )

        _add_user_mobile_default_page(connection)
        _add_user_mobile_default_page(connection)
        columns = {row["name"] for row in connection.execute("PRAGMA table_info(users)").fetchall()}
        pages = connection.execute(
            "SELECT default_page, default_mobile_page FROM users WHERE id = 1"
        ).fetchone()
        connection.close()

        self.assertIn("default_mobile_page", columns)
        self.assertEqual(pages["default_page"], "products")
        self.assertEqual(pages["default_mobile_page"], "")

    def test_role_changes_and_user_overrides_recalculate_immediately(self) -> None:
        role_key = self.service.save_role(
            {"name": "询价专员", "description": "处理询价"},
            ["generate_match", "manage_aliases"],
            actor="root-admin",
        )
        user_id = self._save_user(
            "quote-specialist",
            role_key,
            overrides={"manage_aliases": "deny", "view_customer_prices": "allow"},
        )
        with connect(self.database_path) as connection:
            user = get_user(connection, user_id)
        assert user is not None
        self.assertEqual(
            set(user["permissions"]),
            {"generate_match", "view_customer_prices"},
        )

        self.service.save_role(
            {"role_key": role_key, "name": "询价专员", "description": "询价与合同", "revision": self._role_revision(role_key)},
            ["manage_aliases", "generate_contract"],
            actor="root-admin",
        )
        with connect(self.database_path) as connection:
            user = get_user(connection, user_id)
        assert user is not None
        self.assertEqual(
            set(user["permissions"]),
            {"generate_contract", "view_customer_prices"},
        )
        with self.assertRaisesRegex(ValueError, "仍有账号"):
            self._delete_role(role_key)

        self._edit_user(
            user_id,
            "quote-specialist",
            "viewer",
            overrides={"manage_aliases": "deny", "view_customer_prices": "allow"},
        )
        with connect(self.database_path) as connection:
            user = get_user(connection, user_id)
        assert user is not None
        self.assertEqual(
            set(user["permissions"]),
            {"view_customer_prices", "view_material_drawings", "view_products", "view_product_drawings"},
        )
        self.assertEqual(
            user["permission_overrides"],
            {"manage_aliases": "deny", "view_customer_prices": "allow"},
        )
        self._delete_role(role_key)
        with connect(self.database_path) as connection:
            self.assertIsNone(
                connection.execute("SELECT 1 FROM roles WHERE role_key = ?", (role_key,)).fetchone()
            )

    def test_temporary_admin_preserves_personal_grants_and_denials(self) -> None:
        overrides = {"view_product_drawings": "deny", "view_logs": "allow"}
        user_id = self._save_user("temporary-admin", "viewer", overrides=overrides)
        self._edit_user(user_id, "temporary-admin", ADMIN_ROLE_KEY)
        self._edit_user(user_id, "temporary-admin", ADMIN_ROLE_KEY)
        admin = self.service.user(user_id)
        assert admin is not None
        self.assertEqual(set(admin["permissions"]), ALL_PERMISSION_KEYS)
        self.assertEqual(admin["permission_overrides"], overrides)
        with self.assertRaisesRegex(ValueError, "管理员固定"):
            self.service.update_user_overrides(
                user_id, {}, actor="root-admin", expected_revision=self._user_revision(user_id)
            )
        self._edit_user(user_id, "temporary-admin", "viewer")
        restored = self.service.user(user_id)
        assert restored is not None
        self.assertEqual(restored["permission_overrides"], overrides)
        self.assertIn("view_logs", restored["permissions"])
        self.assertNotIn("view_product_drawings", restored["permissions"])

    def test_fixed_admin_and_last_admin_guards_cannot_be_bypassed(self) -> None:
        with self.assertRaisesRegex(ValueError, "不能停用当前"):
            self._edit_user(
                self.admin_id,
                "root-admin",
                ADMIN_ROLE_KEY,
                active="0",
            )
        with self.assertRaisesRegex(ValueError, "不能移除当前"):
            self._edit_user(self.admin_id, "root-admin", "viewer")
        with self.assertRaisesRegex(ValueError, "至少需要保留"):
            self._edit_user(
                self.admin_id,
                "root-admin",
                "viewer",
                actor_user_id=-1,
            )
        with self.assertRaisesRegex(ValueError, "系统固定"):
            self.service.save_role(
                {"role_key": ADMIN_ROLE_KEY, "name": "新管理员", "description": "",
                 "revision": self._role_revision(ADMIN_ROLE_KEY)},
                [],
                actor="root-admin",
            )
        with self.assertRaisesRegex(ValueError, "系统固定"):
            self._delete_role(ADMIN_ROLE_KEY)
        with self.assertRaisesRegex(ValueError, "只能由管理员"):
            self.service.save_role(
                {"name": "越权角色", "description": ""},
                ["manage_users"],
                actor="root-admin",
            )

        with connect(self.database_path) as connection:
            connection.execute(
                """
                INSERT INTO user_permission_overrides (user_id, permission, effect, updated_at)
                VALUES (?, 'edit_products', 'deny', '2026-07-30')
                """,
                (self.admin_id,),
            )
            connection.commit()
            admin = get_user(connection, self.admin_id)
        assert admin is not None
        self.assertEqual(set(admin["permissions"]), ALL_PERMISSION_KEYS)

    def test_role_and_account_permission_changes_are_audited_without_passwords(self) -> None:
        role_key = self.service.save_role(
            {"name": "审计角色", "description": "测试日志"},
            ["view_logs"],
            actor="root-admin",
        )
        self._save_user(
            "audit-user",
            role_key,
            overrides={"generate_match": "allow"},
        )
        with connect(self.database_path) as connection:
            logs = connection.execute(
                "SELECT action, actor, detail FROM audit_logs WHERE actor = 'root-admin' ORDER BY id"
            ).fetchall()
        actions = {row["action"] for row in logs}
        details = "\n".join(str(row["detail"]) for row in logs)
        self.assertIn("新增角色", actions)
        self.assertIn("新增账号", actions)
        self.assertIn("generate_match=allow", details)
        self.assertNotIn("user-password", details)

    def test_cost_069_migrates_role_and_both_personal_effects(self):
        from app.migrations import MIGRATIONS

        levels = ["view_costs", "view_cost_list_full", "view_cost_details"]
        role = self.service.save_role({"name": "旧成本编辑"}, levels + ["manage_costs"], actor="root-admin")
        reader = self.service.save_role({"name": "旧成本查看"}, levels, actor="root-admin")
        old = self._save_user("cost-old", role)
        denied = self._save_user("cost-denied", role, overrides={"manage_costs": "deny"})
        extra = self._save_user("cost-extra", reader, overrides={"manage_costs": "allow"})
        rights = {"manage_cost_parts", "manage_cost_suppliers", "manage_tube_costs"}
        with connect(self.database_path) as connection:
            migrate = dict(MIGRATIONS)["069_split_cost_permissions"]
            migrate(connection)
            migrate(connection)
            for user_id in [old, extra]:
                self.assertTrue(rights.issubset(get_user(connection, user_id)["permissions"]))
            self.assertFalse(rights.intersection(get_user(connection, denied)["permissions"]))

    def test_append_requires_lookup_and_match_without_granting_them(self):
        keys = {"manage_aliases", "generate_match", "view_products"}
        for prerequisite in ("view_products", "generate_match"):
            self.assertNotIn("manage_aliases", effective_permissions("custom", keys - {prerequisite}))
            self.assertNotIn("manage_aliases", effective_permissions("custom", keys, {prerequisite: "deny"}))
        self.assertEqual(effective_permissions("custom", keys), keys)

    def test_effective_permission_precedence_truth_table(self) -> None:
        role_permissions = {"generate_match", "manage_aliases", "view_products"}
        self.assertEqual(
            effective_permissions("custom", role_permissions),
            frozenset(role_permissions),
        )
        self.assertEqual(
            effective_permissions(
                "custom",
                role_permissions,
                {"generate_match": "deny", "view_logs": "allow"},
            ),
            frozenset({"view_products", "view_logs"}),
        )

    def test_new_account_never_defaults_to_admin_without_non_system_roles(self) -> None:
        for role_key in ("editor", "user", "viewer"):
            self._delete_role(role_key)

        page = self.service.access_page()

        self.assertFalse(page.can_create_user)
        self.assertEqual(page.default_role_key, "")
        self.assertEqual([role["role_key"] for role in page.roles], [ADMIN_ROLE_KEY])

        template = _users_template_source(Path(__file__).resolve().parents[1])
        self.assertIn("{% if not is_editing_user and not can_create_user %}", template)
        self.assertIn('<option value="" selected disabled>请选择可用角色</option>', template)

    def test_access_page_follows_page_javascript_and_submit_wait_protocols(self) -> None:
        root = Path(__file__).resolve().parents[1]
        script = (root / "static" / "pages" / "users.js").read_text()
        template = _users_template_source(root)

        self.assertIn('body[data-page="admin.users"]', script)
        self.assertEqual(template.count("data-submit-wait data-submit-wait-text="), 4)
        self.assertEqual(template.count("data-submit-wait-message"), 4)

    def test_account_permission_matrix_has_stable_headers_groups_and_accessible_controls(self) -> None:
        root = Path(__file__).resolve().parents[1]
        template = _users_template_source(root)
        account_table = re.search(
            r'<table\b[^>]*aria-labelledby="account-permissions-title"[^>]*>(.*?)</table>',
            template,
            re.DOTALL,
        )

        self.assertIsNotNone(account_table)
        assert account_table is not None
        header = re.search(r"<thead\b[^>]*>(.*?)</thead>", account_table.group(1), re.DOTALL)
        self.assertIsNotNone(header)
        assert header is not None
        headings = (
            "功能权限",
            "角色基线",
            "跟随角色",
            "额外授权",
            "明确禁止",
            "最终结果",
        )
        self.assertEqual(header.group(1).count('scope="col"'), len(headings))
        positions = [header.group(1).index(heading) for heading in headings]
        self.assertEqual(positions, sorted(positions))

        self.assertEqual(len(permission_groups()), 7)
        self.assertIn("{% set group_index = loop.index %}", account_table.group(1))
        self.assertIn('id="account-permission-group-{{ group_index }}"', template)
        self.assertIn('href="#account-permission-group-{{ loop.index }}"', template)
        group_loop = account_table.group(1).index(
            "{% for group_name, definitions in permission_groups %}"
        )
        group_body = account_table.group(1).index("<tbody", group_loop)
        permission_loop = account_table.group(1).index(
            "{% for permission in definitions %}", group_body
        )
        permission_loop_end = account_table.group(1).index("{% endfor %}", permission_loop)
        group_body_end = account_table.group(1).index("</tbody>", permission_loop_end)
        group_loop_end = account_table.group(1).index("{% endfor %}", group_body_end)
        self.assertLess(group_loop, group_body)
        self.assertLess(group_body, permission_loop)
        self.assertLess(permission_loop_end, group_body_end)
        self.assertLess(group_body_end, group_loop_end)
        for choice in ("跟随角色", "额外授权", "明确禁止"):
            self.assertIn(
                f'aria-label="{{{{ permission.label }}}}－{choice}"',
                account_table.group(1),
            )

    def test_role_permission_matrix_has_stable_groups_and_accessible_controls(self) -> None:
        root = Path(__file__).resolve().parents[1]
        template = _users_template_source(root)
        role_table = re.search(
            r'<table\b[^>]*aria-labelledby="role-permissions-title"[^>]*>(.*?)</table>',
            template,
            re.DOTALL,
        )

        self.assertIsNotNone(role_table)
        assert role_table is not None
        self.assertIn("功能权限", role_table.group(1))
        self.assertIn("授予角色", role_table.group(1))
        self.assertIn("{% set group_index = loop.index %}", role_table.group(1))
        self.assertIn('id="role-permission-group-{{ group_index }}"', template)
        self.assertIn('href="#role-permission-group-{{ loop.index }}"', template)
        group_loop = role_table.group(1).index(
            "{% for group_name, definitions in permission_groups %}"
        )
        group_body = role_table.group(1).index("<tbody", group_loop)
        permission_loop = role_table.group(1).index(
            "{% for permission in definitions %}", group_body
        )
        permission_loop_end = role_table.group(1).index("{% endfor %}", permission_loop)
        group_body_end = role_table.group(1).index("</tbody>", permission_loop_end)
        group_loop_end = role_table.group(1).index("{% endfor %}", group_body_end)
        self.assertLess(group_loop, group_body)
        self.assertLess(group_body, permission_loop)
        self.assertLess(permission_loop_end, group_body_end)
        self.assertLess(group_body_end, group_loop_end)
        self.assertIn(
            'aria-label="授予角色：{{ permission.label }}"',
            role_table.group(1),
        )

    def test_permission_matrix_preserves_page_assets_and_form_submission_contract(self) -> None:
        root = Path(__file__).resolve().parents[1]
        template = _users_template_source(root)
        script = (root / "static" / "pages" / "users.js").read_text()
        stylesheet = _users_stylesheet_source(root)

        self.assertIn("filename='pages/users.css'", template)
        for stylesheet_name in USER_STYLESHEET_FILES[1:]:
            self.assertIn(f"filename='pages/{stylesheet_name}'", template)
        self.assertIn("filename='pages/users.js'", template)
        self.assertIn('<script type="module"', template)
        self.assertEqual(
            template.count(
                '<input type="hidden" name="permission_selection_present" value="1">'
            ),
            2,
        )
        for value in ("inherit", "allow", "deny"):
            self.assertIn(
                f'name="permission_{{{{ permission.key }}}}" value="{value}"',
                template,
            )
        self.assertIn('name="permissions" value="{{ permission.key }}"', template)
        self.assertIn("[data-permission-row]", script)
        self.assertIn('input[type="radio"][value="inherit"]', script)
        mobile_styles = stylesheet.split("@media (max-width: 760px) {", 1)[1]
        self.assertRegex(
            mobile_styles,
            r"\.permission-category-nav\s*\{[^}]*position:\s*static;",
        )
        self.assertRegex(
            mobile_styles,
            r"\.access-permission-grid\s+\.permission-matrix\s+"
            r"\.permission-name-cell\s*\{[^}]*position:\s*static;",
        )
        self.assertRegex(
            stylesheet,
            r"\.permission-matrix\s+\.permission-choice-cell\s*\{[^}]*padding:\s*0;",
        )
        self.assertRegex(
            stylesheet,
            r"\.permission-choice-cell label\s*\{[^}]*width:\s*100%;"
            r"[^}]*min-width:\s*0;",
        )
        self.assertRegex(
            stylesheet,
            r"\.role-permission-choice-cell label\s*\{[^}]*min-width:\s*0;"
            r"[^}]*flex:\s*0 0 auto;",
        )
