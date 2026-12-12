from __future__ import annotations

import sqlite3
from collections.abc import Collection
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path

from app.matcher import compact_text
from app.modules.products.repository import SQLiteProductRepository
from app.modules.quotes.repository import SQLiteQuoteRepository

from ._schema import DATASETS, DATE_DATASETS, DELETION_PERMISSIONS


DateRange = tuple[str, str]
Selection = dict[str, set[str]]


def product_key(value: object) -> str:
    return compact_text(value).upper()


def check_product_identities(connection: sqlite3.Connection, payload: dict, date_changes: dict | None) -> None:
    if "products" not in payload:
        return
    # A different spelling may also own files or customer references. Never choose a winner.
    names: dict[str, str] = {}
    for (code,) in connection.execute("SELECT bld_no FROM products"):
        previous = names.setdefault(product_key(code), code)
        if previous != code:
            raise ValueError(f"本机产品编号 {previous} 与 {code} 重复，请先核对产品目录。")
    incoming = [str(row["bld_no"]) for row in payload["products"]
                if date_changes or row.get("active") not in (0, False, "0")]
    if date_changes:
        incoming.extend(row["identity"] for row in date_changes["deletions"] if row["dataset"] == "products")
    for code in incoming:
        previous = names.setdefault(product_key(code), code)
        if previous != code:
            raise ValueError(f"产品编号 {previous} 与 {code} 仅大小写或空格不同，请核对后统一编号再同步。")


def local_deletions(connection: sqlite3.Connection, payload: dict) -> dict[str, dict[str, str]]:
    """Find local deletion markers that require explicit restoration in a date package."""
    result: dict[str, dict[str, str]] = {}
    for dataset in DELETION_PERMISSIONS.keys() & payload.keys():
        identity = DATASETS[dataset][1]
        normalize = product_key if dataset == "products" else str
        incoming = {normalize(row[identity]): str(row[identity]) for row in payload[dataset]}
        deleted: dict[str, str] = {}
        for key, timestamp in connection.execute(
            "SELECT identity, changed_at FROM business_date_changes WHERE dataset=? AND deleted=1", (dataset,)
        ):
            code = incoming.get(normalize(key))
            if code is not None:
                deleted[code] = max(timestamp, deleted.get(code, ""))
        result[dataset] = deleted
    return result


def date_bounds(date_range: DateRange) -> tuple[str, str]:
    start, end = date_range
    try:
        first, last = date.fromisoformat(start), date.fromisoformat(end)
        if start != first.isoformat() or end != last.isoformat() or first > last:
            raise ValueError
        return start, (last + timedelta(days=1)).isoformat()
    except (OverflowError, ValueError) as exc:
        raise ValueError("请选择有效的起止日期，起始日期不能晚于结束日期。") from exc


def scoped_rows(
    connection: sqlite3.Connection, dataset: str, record_columns: list[str], bounds: tuple[str, str],
) -> list[dict[str, object]]:
    table, identity, _ = DATASETS[dataset]
    fields = ", ".join(f"source.{column}" for column in record_columns)
    stored = "MAX(COALESCE(source.created_at, ''), COALESCE(source.updated_at, ''))"
    changed = f"COALESCE(change.changed_at, strftime('%Y-%m-%d %H:%M:%f', {stored}))"
    added = "COALESCE(change.added_at, source.created_at, '')"
    return [dict(row) for row in connection.execute(f"""
        SELECT {fields}, {changed} AS change_at,
            CASE WHEN {added} >= ? AND {added} < ? THEN 'added' ELSE 'modified' END AS change_kind
        FROM {table} AS source
        LEFT JOIN business_date_changes AS change ON change.dataset=? AND change.identity=source.{identity}
        WHERE {changed} >= ? AND {changed} < ? AND source.{identity} <> ''
        ORDER BY source.{identity}
    """, (*bounds, dataset, *bounds))]


def exported_deletions(
    connection: sqlite3.Connection, selected: tuple[str, ...], bounds: tuple[str, str],
) -> list[dict[str, str]]:
    return [dict(row) for dataset in selected if dataset in DELETION_PERMISSIONS for row in connection.execute("""
        SELECT dataset, identity, changed_at AS deleted_at FROM business_date_changes
        WHERE dataset=? AND deleted=1 AND changed_at >= ? AND changed_at < ? ORDER BY identity
    """, (dataset, *bounds))]


def validate_date_metadata(
    value: object, selected: tuple[str, ...], payload: dict[str, list[dict[str, object]]],
) -> None:
    if not isinstance(value, dict) or set(value) != {"start", "end", "deletions"}:
        raise ValueError("日期业务包缺少日期范围或删除清单。")
    start, end, deletions = value["start"], value["end"], value["deletions"]
    if not isinstance(start, str) or not isinstance(end, str) or not isinstance(deletions, list):
        raise ValueError("日期业务包的日期范围或删除清单无效。")
    lower, upper = date_bounds((start, end))
    identities = {}
    for key in selected:
        rows = payload[key]
        identities[key] = {str(row[DATASETS[key][1]]) for row in rows}
        for row in rows:
            if row.get("change_kind") not in ("added", "modified") or not _in_range(row.get("change_at"), lower, upper):
                raise ValueError("日期业务包条目的变更日期或类型无效。")
    seen = set()
    for row in deletions:
        if not isinstance(row, dict) or set(row) != {"dataset", "identity", "deleted_at"}:
            raise ValueError("日期业务包包含无效删除条目。")
        dataset, identity = row["dataset"], row["identity"]
        if (not isinstance(dataset, str) or dataset not in DELETION_PERMISSIONS or dataset not in identities
                or not isinstance(identity, str) or not identity.strip() or identity in identities[dataset]
                or (dataset, identity) in seen or not _in_range(row["deleted_at"], lower, upper)):
            raise ValueError("日期业务包包含无效或重复删除条目。")
        seen.add((dataset, identity))


def _in_range(value: object, lower: str, upper: str) -> bool:
    if not isinstance(value, str) or not lower <= value < upper:
        return False
    try:
        parsed = datetime.fromisoformat(value)
        return parsed.tzinfo is None and parsed.isoformat(sep=" ", timespec="seconds") == value[:19]
    except ValueError:
        return False


@dataclass(frozen=True)
class DateScope:
    products: set[str]
    links: dict[str, dict[str, list[tuple]]]


def date_scope(connection: sqlite3.Connection, payload: dict, changes: dict | None) -> DateScope | None:
    if changes is None:
        return None
    # Bind the actual rows each repository would remove/deactivate, including
    # changes that keep the same link count but point to a different drawing.
    links: dict[str, dict[str, list[tuple]]] = {"products": {}, "quotes": {}}
    for deletion in changes["deletions"]:
        links[deletion["dataset"]][deletion["identity"]] = []
    if links["products"]:
        for row in connection.execute("SELECT * FROM aliases WHERE active=1 ORDER BY id"):
            if row["bld_no"] in links["products"]:
                links["products"][row["bld_no"]].append(tuple(row))
    if links["quotes"]:
        for row in connection.execute("""SELECT q.sync_id, d.* FROM quote_record_drawings d
                                         JOIN quote_records q ON q.id=d.quote_record_id ORDER BY d.id"""):
            if row["sync_id"] in links["quotes"]:
                links["quotes"][row["sync_id"]].append(tuple(row))
    products = set(links["products"]) | {r["bld_no"] for r in payload.get("products", [])}
    return DateScope(products, links)


def preview_deletions(
    connection: sqlite3.Connection, rows: list[dict[str, str]], permitted: Collection[str], scope: DateScope,
) -> list[dict[str, object]]:
    results = []
    for row in rows:
        dataset, identity = row["dataset"], row["identity"]
        table, column, label = DATASETS[dataset]
        local = connection.execute(f"SELECT updated_at FROM {table} WHERE {column}=?", (identity,)).fetchone()
        reason = ""
        if local is None:
            reason = "本机已无此条目"
        elif dataset not in permitted:
            reason = "当前账号无删除权限"
        results.append({**row, "label": label, "selectable": not reason, "reason": reason,
                        "impact_count": len(scope.links[dataset][identity]),
                        "local_updated_at": local["updated_at"] if local else ""})
    return results


def apply_deletions(
    connection: sqlite3.Connection, database_path: Path, rows: list[dict[str, str]],
    selected: Selection, permitted: Collection[str], actor: str,
) -> dict[str, int]:
    requested = {(key, identity) for key, identities in selected.items() for identity in identities}
    if not requested:
        return {}
    candidates = {(row["dataset"], row["identity"]): row for row in rows}
    if not requested <= candidates.keys() or any(key not in permitted for key, _ in requested):
        raise ValueError("删除选择无效或当前账号无删除权限。")
    products = SQLiteProductRepository(connection, database_path)
    quotes = SQLiteQuoteRepository(connection)
    counts: dict[str, int] = {}
    for dataset, identity in sorted(requested):
        table, column, _ = DATASETS[dataset]
        row = connection.execute(f"SELECT id FROM {table} WHERE {column}=?", (identity,)).fetchone()
        if row is None:
            continue
        if dataset == "products":
            products.delete(row["id"], actor=actor, archive_drawing=False)
        elif (record := quotes.delete(row["id"])) is not None:
            quotes.audit("业务同步删除报价记录", record, actor=actor)
        counts[dataset] = counts.get(dataset, 0) + 1
    return counts


def validate_date_export(selected: tuple[str, ...]) -> None:
    if not selected or not set(selected).issubset(DATE_DATASETS):
        raise ValueError("按日期导出支持客户、产品目录、报价记录和管件资料。")
