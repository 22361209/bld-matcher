"""One-time transfer of the previous catalog price access to explicit grants."""
from __future__ import annotations

import sqlite3
from collections import defaultdict
from datetime import datetime

_QUOTE_ACTIONS = {"add_customer_prices", "edit_customer_prices", "delete_customer_prices"}


def _previous_access(permissions: set[str]) -> set[str]:
    if not permissions.intersection(_QUOTE_ACTIONS):
        return set()
    grants = {"view_catalog_prices"}
    if "edit_products" in permissions:
        grants.add("edit_catalog_prices")
    return grants


def migrate_catalog_price_permissions(conn: sqlite3.Connection) -> None:
    # Older standalone module databases have no editable role model.
    if not {"role_key", "permission", "created_at"}.issubset(
        row[1] for row in conn.execute("PRAGMA table_info(role_permissions)")
    ):
        return
    timestamp = datetime.now().isoformat(timespec="seconds")
    roles: dict[str, set[str]] = defaultdict(set)
    for role, permission in conn.execute("SELECT role_key, permission FROM role_permissions"):
        roles[role].add(permission)
    conn.executemany(
        "INSERT OR IGNORE INTO role_permissions (role_key, permission, created_at) VALUES (?, ?, ?)",
        ((role, key, timestamp) for role, permissions in roles.items() for key in _previous_access(permissions)),
    )
    # A user may retain access through a second quotation permission even when
    # one of the role's quotation permissions is denied. Compare combined grants.
    if not {"id", "role"}.issubset(row[1] for row in conn.execute("PRAGMA table_info(users)")):
        return
    overrides: dict[int, dict[str, str]] = defaultdict(dict)
    for user_id, permission, effect in conn.execute("SELECT user_id, permission, effect FROM user_permission_overrides"):
        overrides[user_id][permission] = effect
    for user_id, role in conn.execute("SELECT id, role FROM users WHERE role <> 'admin'"):
        if user_id not in overrides:
            continue
        baseline = _previous_access(roles[role])
        effective = roles[role].copy()
        for permission, effect in overrides[user_id].items():
            if effect == "allow":
                effective.add(permission)
            elif effect == "deny":
                effective.discard(permission)
        desired = _previous_access(effective)
        conn.executemany(
            "INSERT OR IGNORE INTO user_permission_overrides (user_id, permission, effect, updated_at) VALUES (?, ?, ?, ?)",
            ((user_id, key, "allow" if key in desired else "deny", timestamp) for key in baseline ^ desired),
        )
