"""Append one deterministic revision to each v8 sheet still carrying a manual total."""
from __future__ import annotations

import sqlite3

from .ledger_history import detail_snapshot
from .repository import SQLiteCostingRepository
from .transfer_repository import read_content
from .transfer_service import _validate_record, _validated_snapshot, snapshot_digest
from .values import CostingValidationError


def needs_detail_migration(connection: sqlite3.Connection) -> bool:
    return connection.execute(
        "SELECT 1 FROM costing_records WHERE json_extract(payload_json, '$.approved_cost') IS NOT NULL LIMIT 1"
    ).fetchone() is not None


def migrate_detail_costs(connection: sqlite3.Connection) -> None:
    """Run only inside the main migration or explicit trial initialization transaction."""
    if not connection.in_transaction:
        raise RuntimeError("成本明细升级必须在迁移事务内执行。")
    if not needs_detail_migration(connection):
        return
    repo = SQLiteCostingRepository(connection)
    # read_content checks the index and the recorded before images. It yields
    # records in ID order and spills large snapshots to disk before any writes.
    for before in read_content(connection)["records"]:
        if before.get("approved_cost") is None:
            continue
        _validate_record(before, historical=True)
        after = detail_snapshot(before)
        # Keep the source timestamp. Different migration times on two devices
        # must never fork a previously identical history during business sync.
        after.update(version=before["version"] + 1, updated_by="迁移 066")
        if not repo.update(after, expected_version=before["version"]):
            raise CostingValidationError("成本单在明细升级期间发生变化。")
        repo.add_revision(before, after, actor=after["updated_by"], action="update")
    # Verify each new predecessor, the entire revision chain and component
    # evidence with the same rules as transfer and sync before committing.
    content = read_content(connection)
    _validated_snapshot({**content, "digest": snapshot_digest(content)}, detach=False)
