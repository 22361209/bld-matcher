"""Plan whole-batch quote numbers from the same snapshot used for import checks."""
from __future__ import annotations

import hashlib
import re
import sqlite3
from collections import defaultdict
from datetime import date

_NUMBER = re.compile(r"Q([0-9]{6})([0-9]{3,13})")
Rows = list[dict[str, object]]


def _digest(identity: str) -> str:
    return hashlib.sha256(identity.encode("utf-8")).hexdigest()


def quote_batch_peers(connection: sqlite3.Connection, rows: Rows) -> dict[str, list[str]]:
    """A date package may contain entirely different lines of a previously imported batch."""
    numbers = {row["quote_no"] for row in rows if row["quote_no"]}
    if not numbers:
        return {}
    included = {row["sync_id"] for row in rows}
    peers: dict[str, list[str]] = defaultdict(list)
    for identity, number in connection.execute("SELECT sync_id, quote_no FROM quote_records WHERE quote_no <> ''"):
        if number in numbers and identity and identity not in included:
            peers[number].append(_digest(identity))
    return dict(peers)


def validate_quote_batch_peers(peers: object, rows: Rows, deletions: list[dict[str, str]]) -> None:
    if not isinstance(peers, dict):
        raise ValueError("日期业务包的报价批次信息无效。")
    if not peers:
        return
    numbers = {str(row.get("quote_no") or "") for row in rows}
    seen = {_digest(str(row["sync_id"])) for row in rows}
    # A deleted line is not an omitted member of any current batch.
    seen.update(_digest(row["identity"]) for row in deletions if row["dataset"] == "quotes")
    for number, digests in peers.items():
        if not number or number not in numbers:
            continue
        if not isinstance(digests, list) or not digests:
            raise ValueError("日期业务包的报价批次信息无效。")
        for digest in digests:
            if not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest) or digest in seen:
                raise ValueError("日期业务包的报价批次标识无效或重复。")
            seen.add(digest)


def _high_water(numbers: set[str]) -> dict[str, int]:
    highest: dict[str, int] = {}
    for number in numbers:
        if match := _NUMBER.fullmatch(number):
            day, seq = match.groups()
            highest[day] = max(highest.get(day, 0), int(seq))
    return highest


def reserve_imported_numbers(connection: sqlite3.Connection, numbers: set[str]) -> None:
    # A later deletion must not roll the sequence back. Only reserve numbers actually written.
    connection.executemany(
        """INSERT INTO quote_no_counters (day, last_seq) VALUES (?, ?)
           ON CONFLICT(day) DO UPDATE SET last_seq = MAX(last_seq, excluded.last_seq)""",
        _high_water(numbers).items(),
    )


def _number_day(number: str, rows: Rows) -> str:
    if match := _NUMBER.fullmatch(number):
        return match[1]
    # Legacy non-standard numbers have no day prefix. Never read the wall clock between preview and apply.
    for field in ("quote_date", "created_at"):
        for row in rows:
            try:
                return date.fromisoformat(str(row.get(field) or "")[:10]).strftime("%y%m%d")
            except ValueError:
                continue
    raise ValueError(f"报价单 {number} 无有效日期，无法分配新单号。")


def _allocate(highest: dict[str, int], original: str, batch: Rows) -> str:
    day = _number_day(original, batch)
    highest[day] = highest.get(day, 0) + 1
    target = f"Q{day}{highest[day]:03d}"
    if not _NUMBER.fullmatch(target):
        raise ValueError(f"报价单 {original} 当日流水号已用完。")
    return target


def plan_quote_numbers(
    connection: sqlite3.Connection, rows: Rows, peers: dict[str, list[str]], *, legacy_v1: bool,
) -> list[dict[str, object]]:
    """Normalize the package's private rows before field comparison, without writing to the database."""
    groups: dict[str, Rows] = defaultdict(list)
    unnumbered: Rows = []
    for row in rows:
        if legacy_v1 and "quote_no" not in row:
            unnumbered.append(row)
            continue
        number = row.get("quote_no", "")
        if not isinstance(number, str) or number != number.strip():
            raise ValueError("业务包包含无效报价单号。")
        if number:
            groups[number].append(row)
    if not groups and not unnumbered:
        return []
    existing = dict(connection.execute("SELECT sync_id, quote_no FROM quote_records"))
    local = {key: number for key, number in existing.items() if number}
    local_peers = {_digest(key): number for key, number in local.items() if key} if peers else {}
    occupied = set(local.values())
    occupied.update(row[0] for row in connection.execute(
        "SELECT DISTINCT source_quote_no FROM contract_documents WHERE source_quote_no <> ''"
    ))
    # Reserve even the incoming numbers that appear later in the package.
    highest = _high_water(occupied | set(groups))
    for day, seq in connection.execute("SELECT day, last_seq FROM quote_no_counters"):
        highest[day] = max(highest.get(day, 0), seq)
    changes: list[dict[str, object]] = []
    assigned: set[str] = set()
    for original, batch in sorted(groups.items()):
        known = {local[key] for row in batch if (key := str(row["sync_id"])) in local}
        known.update(local_peers[key] for key in peers.get(original, []) if key in local_peers)
        if len(known) > 1 or known.intersection(assigned):
            raise ValueError(f"报价单 {original} 与本机报价批次对应不唯一，请先核对明细。")
        if known:
            target = next(iter(known))
        elif original in occupied:
            target = _allocate(highest, original, batch)
        else:
            target = original
        assigned.add(target)
        if target != original:
            changes.append({"original": original, "target": target, "count": len(batch), "reused": bool(known)})
            for row in batch:
                row["quote_no"] = target
    # Before migration 026, v1 had no batch relationship. As in that migration,
    # assign one number per previously unseen line and keep any existing number.
    for row in unnumbered:
        identity = str(row["sync_id"])
        if identity in existing:
            row["quote_no"] = existing[identity]
            continue
        target = _allocate(highest, "", [row])
        row["quote_no"] = target
        changes.append({"original": "", "target": target, "count": 1, "reused": False})
    return changes
