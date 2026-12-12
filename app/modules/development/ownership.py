"""Local account bindings are deliberately excluded from portable project rows."""
from __future__ import annotations

import sqlite3


def install_local_owners(db: sqlite3.Connection) -> None:
    db.execute("""CREATE TABLE IF NOT EXISTS development_branch_owners (
        branch_id TEXT PRIMARY KEY NOT NULL REFERENCES development_branches(id) ON DELETE CASCADE,
        user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE
    )""")
    db.execute("CREATE INDEX IF NOT EXISTS development_owner_user ON development_branch_owners(user_id)")
    db.execute("""INSERT OR IGNORE INTO development_branch_owners (branch_id, user_id)
        SELECT b.id, u.id FROM development_branches b JOIN users u ON u.username=b.owner_username
        WHERE b.owner_username<>'' AND u.created_at<b.created_at AND u.updated_at<b.created_at""")
    db.execute("""CREATE TRIGGER IF NOT EXISTS development_owner_rename
        AFTER UPDATE OF username ON users WHEN OLD.username <> NEW.username
        BEGIN
          UPDATE development_projects SET version=version+1, updated_at=NEW.updated_at
          WHERE id IN (SELECT b.project_id FROM development_branches b
                       JOIN development_branch_owners o ON o.branch_id=b.id WHERE o.user_id=NEW.id);
          UPDATE development_branches SET owner_username=NEW.username, updated_at=NEW.updated_at,
              confirmed_by=CASE WHEN confirmed_by=OLD.username THEN NEW.username ELSE confirmed_by END
          WHERE id IN (SELECT branch_id FROM development_branch_owners WHERE user_id=NEW.id);
        END""")


def has_accounts(db: sqlite3.Connection) -> bool:
    # The standalone development schema can also be used without an account directory.
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='users'").fetchone() is not None
