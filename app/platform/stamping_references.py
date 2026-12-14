"""Shared read-only source identities for BOM writes and material synchronization."""
from __future__ import annotations

import sqlite3


def current_stamping_source_ids(connection: sqlite3.Connection) -> set[str]:
    """Include parked weights, but never expose prices, models or historical revisions."""
    if not connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='costing_records'").fetchone():
        return set()
    return {row[0] for row in connection.execute("""
        SELECT DISTINCT json_extract(source.value, '$.source_id')
        FROM costing_records AS record, json_each(record.payload_json, '$.items') AS item,
             json_each(json_extract(item.value, '$.weight_source', '$.grade_source', '$.estimate_weight')) AS source
        WHERE json_extract(source.value, '$.kind') = 'stamping'
          AND json_type(source.value, '$.source_id') = 'text'
    """)}
