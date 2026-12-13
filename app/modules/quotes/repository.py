from __future__ import annotations

import json
import sqlite3
import uuid
from collections.abc import Callable, Sequence
from itertools import batched
from pathlib import Path
from types import TracebackType

from app.database import connect
from app.platform.audit_store import log_event
from app.platform.clock import now_text
from app.platform.runtime_factory import get_runtime_settings

from .domain import (
    CustomerQuoteHistoryRow,
    CustomerQuoteStats,
    QuoteDraft,
    QuoteDrawingLink,
    QuoteFilters,
    QuoteRecord,
    QuoteStats,
    quote_price_text,
)


QUOTE_COLUMN_EXPRESSIONS = {
    "quote_no": "COALESCE(quote_no, '')",
    "quote_date": "COALESCE(quote_date, '')",
    "customer_name": "COALESCE(customer_name, '')",
    "bld_no": "COALESCE(NULLIF(bld_no, ''), product_model, '')",
    "customer_product_code": "COALESCE(customer_product_code, '')",
    "tax_price": "QUOTE_PRICE_TEXT(tax_price)",
    "net_price": "QUOTE_PRICE_TEXT(net_price)",
    "currency": "COALESCE(currency, '')",
    "quoted_by": "COALESCE(quoted_by, '')",
    "source_type": "COALESCE(source_type, '')",
    "remark": "COALESCE(remark, '')",
}
EMPTY_FILTER_VALUE = "__blank__"

# Two bind parameters per customer on databases with unlinked historical quotes.
CUSTOMER_SUMMARY_BATCH_SIZE = 400
_SUMMARY_FIELDS = """
    COUNT(DISTINCT CASE WHEN COALESCE(quote_no, '') <> '' THEN quote_no ELSE 'legacy-' || id END) AS quote_count,
    COUNT(DISTINCT COALESCE(NULLIF(bld_no, ''), product_model)) AS product_count,
    COALESCE(MAX(quote_date), '') AS latest_quote_date
"""


def _customer_stats(row: sqlite3.Row) -> CustomerQuoteStats:
    return {
        "quote_count": int(row["quote_count"] or 0),
        "product_count": int(row["product_count"] or 0),
        "latest_quote_date": str(row["latest_quote_date"] or ""),
    }


def _record(row: sqlite3.Row | None) -> QuoteRecord | None:
    if row is None:
        return None
    return QuoteRecord(
        id=int(row["id"]),
        customer_id=int(row["customer_id"]) if "customer_id" in row.keys() and row["customer_id"] is not None else None,
        customer_name=str(row["customer_name"]),
        bld_no=str(row["bld_no"] or row["product_model"]),
        customer_product_code=str(row["customer_product_code"] or ""),
        product_model=str(row["product_model"]),
        tax_price=float(row["tax_price"]) if row["tax_price"] is not None else None,
        net_price=float(row["net_price"]) if row["net_price"] is not None else None,
        currency=str(row["currency"]),
        moq=int(row["moq"]) if row["moq"] is not None else None,
        quote_date=str(row["quote_date"]),
        quoted_by=str(row["quoted_by"] or ""),
        source_type=str(row["source_type"]),
        source_text=str(row["source_text"] or ""),
        attachment_path=str(row["attachment_path"] or ""),
        remark=str(row["remark"] or ""),
        quote_no=str(row["quote_no"] or "") if "quote_no" in row.keys() else "",
        version=int(row["version"]),
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
    )


def _filter_clauses(filters: QuoteFilters) -> tuple[list[str], list[object]]:
    clauses: list[str] = []
    params: list[object] = []
    if filters.customer_name:
        clauses.append("UPPER(customer_name) LIKE ?")
        params.append(f"%{filters.customer_name.upper()}%")
    if filters.bld_no:
        clauses.append("UPPER(COALESCE(NULLIF(bld_no, ''), product_model)) LIKE ?")
        params.append(f"%{filters.bld_no.upper()}%")
    if filters.date_from:
        clauses.append("quote_date >= ?")
        params.append(filters.date_from)
    if filters.date_to:
        clauses.append("quote_date <= ?")
        params.append(filters.date_to)
    if filters.currency:
        clauses.append("currency = ?")
        params.append(filters.currency)
    if filters.quoted_by:
        clauses.append("UPPER(quoted_by) LIKE ?")
        params.append(f"%{filters.quoted_by.upper()}%")
    if filters.quote_no:
        clauses.append("quote_no = ?")
        params.append(filters.quote_no)
    for field, values in filters.column_filters.items():
        expression = QUOTE_COLUMN_EXPRESSIONS.get(field)
        if not expression:
            continue
        normal_values = [value for value in values if value != EMPTY_FILTER_VALUE]
        predicates: list[str] = []
        if normal_values:
            predicates.append(f"{expression} IN ({', '.join('?' for _ in normal_values)})")
            params.extend(normal_values)
        if EMPTY_FILTER_VALUE in values:
            predicates.append(f"{expression} = ''")
        if predicates:
            clauses.append("(" + " OR ".join(predicates) + ")")
    return clauses, params


class SQLiteQuoteRepository:
    def __init__(self, connection: sqlite3.Connection) -> None:
        self.connection = connection
        connection.create_function("QUOTE_PRICE_TEXT", 1, quote_price_text, deterministic=True)

    def import_targets(self, customer: str, codes: set[str]) -> tuple[list, dict[str, list]]:
        if not self.connection.in_transaction:
            self.connection.execute("BEGIN")
        client = self.connection.execute(
            "SELECT id, sync_id FROM customers WHERE name=? COLLATE NOCASE AND status='active'", (customer,),
        ).fetchone()
        products = {}
        for batch in batched(codes, 400):
            params = ",".join("?" for _ in batch)
            for row in self.connection.execute(
                f"SELECT id, bld_no, active, updated_at FROM products WHERE bld_no COLLATE NOCASE IN ({params})", batch,
            ):
                code = str(row["bld_no"]).upper()
                # Do not choose arbitrarily between historical case duplicates.
                identity = list(row)
                if products.setdefault(code, identity) != identity:
                    products[code] = []
        return list(client or ()), products

    def begin_import(self, key: str) -> tuple[str, int, int] | None:
        self.connection.execute("BEGIN IMMEDIATE")
        row = self.connection.execute(
            """SELECT response_body FROM api_idempotency_keys WHERE principal_id='web:quote-import'
               AND method='POST' AND endpoint='quote_web.quote_import_apply'
               AND idempotency_key=? AND state='completed'""", (key,),
        ).fetchone()
        if row is None:
            return None
        number, imported, skipped = json.loads(row[0])
        return number, imported, skipped

    def finish_import(self, key: str, quote_no: str, imported: int, skipped: int) -> None:
        # The retention floor outlives the one-hour preview even across timestamp rounding.
        hours = max(2, get_runtime_settings().idempotency_retention_hours)
        now = now_text()
        self.connection.execute(
            """INSERT INTO api_idempotency_keys
               (principal_id, method, endpoint, idempotency_key, request_hash, state, response_status,
                response_body, created_at, updated_at, expires_at)
               VALUES ('web:quote-import','POST','quote_web.quote_import_apply',?,?,'completed',302,
                       ?,?,?,datetime(?,?))""",
            (key, key, json.dumps([quote_no, imported, skipped]), now, now, now, f"+{hours} hours"),
        )

    def add(self, draft: QuoteDraft) -> QuoteRecord:
        values = draft.storage_values()
        cursor = self.connection.execute(
            """
            INSERT INTO quote_records
              (sync_id, customer_id, customer_name, bld_no, customer_product_code, product_model, tax_price, net_price,
               currency, moq, quote_date, quoted_by, source_type, source_text, attachment_path, remark,
               quote_no, version, created_at, updated_at)
            VALUES
              (:sync_id, :customer_id, :customer_name, :bld_no, :customer_product_code, :product_model, :tax_price, :net_price,
               :currency, :moq, :quote_date, :quoted_by, :source_type, :source_text, :attachment_path, :remark,
               :quote_no, 1, :created_at, :updated_at)
            """,
            {**values, "sync_id": uuid.uuid4().hex},
        )
        if cursor.lastrowid is None:
            raise RuntimeError("Created quote did not return an ID.")
        record = self.get(int(cursor.lastrowid))
        if record is None:
            raise RuntimeError("Created quote could not be reloaded.")
        return record

    def get(self, quote_id: int) -> QuoteRecord | None:
        return _record(self.connection.execute("SELECT * FROM quote_records WHERE id = ?", (quote_id,)).fetchone())

    def lock_for_edit(self, quote_id: int) -> QuoteRecord | None:
        # A customer can be renamed while a quote is being reassigned to it.
        if not self.connection.in_transaction:
            self.connection.execute("BEGIN IMMEDIATE")
        return self.get(quote_id)

    def list(self, filters: QuoteFilters, *, limit: int, offset: int) -> list[QuoteRecord]:
        sql = "SELECT * FROM quote_records"
        clauses, params = _filter_clauses(filters)
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY quote_date DESC, quote_no DESC, id ASC LIMIT ? OFFSET ?"
        params.extend([max(1, min(500, limit)), max(0, offset)])
        records = [_record(row) for row in self.connection.execute(sql, params).fetchall()]
        return [record for record in records if record is not None]

    def count(self, filters: QuoteFilters) -> int:
        sql = "SELECT COUNT(*) FROM quote_records"
        clauses, params = _filter_clauses(filters)
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        return int(self.connection.execute(sql, params).fetchone()[0] or 0)

    def filter_options(self, filters: QuoteFilters) -> dict[str, list[dict[str, object]]]:
        options: dict[str, list[dict[str, object]]] = {}
        for field, expression in QUOTE_COLUMN_EXPRESSIONS.items():
            remaining = {key: value for key, value in filters.column_filters.items() if key != field}
            scoped = QuoteFilters(
                customer_name=filters.customer_name,
                bld_no=filters.bld_no,
                date_from=filters.date_from,
                date_to=filters.date_to,
                currency=filters.currency,
                quoted_by=filters.quoted_by,
                quote_no=filters.quote_no,
                column_filters=remaining,
            )
            clauses, params = _filter_clauses(scoped)
            sql = f"SELECT {expression} AS value, COUNT(*) AS count FROM quote_records"
            if clauses:
                sql += " WHERE " + " AND ".join(clauses)
            sql += f" GROUP BY {expression} ORDER BY count DESC, value COLLATE NOCASE"
            rows = self.connection.execute(sql, params).fetchall()
            options[field] = [
                {
                    "value": str(row["value"]) if row["value"] else EMPTY_FILTER_VALUE,
                    "label": str(row["value"]) if row["value"] else "（空）",
                    "count": int(row["count"]),
                }
                for row in rows
            ]
        return options

    def latest(self, *, customer_name: str, bld_no: str) -> QuoteRecord | None:
        return _record(
            self.connection.execute(
                """
                SELECT * FROM quote_records
                WHERE customer_name = ? COLLATE NOCASE AND COALESCE(NULLIF(bld_no, ''), product_model) = ? COLLATE NOCASE
                ORDER BY quote_date DESC, id DESC
                LIMIT 1
                """,
                (customer_name, bld_no),
            ).fetchone()
        )

    def update(self, quote_id: int, draft: QuoteDraft, *, expected_version: int) -> QuoteRecord | None:
        values = draft.storage_values()
        values.update({"id": quote_id, "expected_version": expected_version})
        cursor = self.connection.execute(
            """
            UPDATE quote_records
            SET customer_id=:customer_id, customer_name=:customer_name, bld_no=:bld_no,
                customer_product_code=:customer_product_code,
                product_model=:product_model, tax_price=:tax_price, net_price=:net_price,
                currency=:currency, moq=:moq, quote_date=:quote_date, quoted_by=:quoted_by,
                source_type=:source_type, source_text=:source_text, attachment_path=:attachment_path,
                remark=:remark, version=version + 1, updated_at=:updated_at
            WHERE id=:id AND version=:expected_version
            """,
            values,
        )
        return self.get(quote_id) if cursor.rowcount == 1 else None

    def delete(self, quote_id: int) -> QuoteRecord | None:
        record = self.get(quote_id)
        if record is None:
            return None
        self.connection.execute("DELETE FROM quote_record_revisions WHERE quote_id = ?", (quote_id,))
        self.connection.execute("DELETE FROM quote_record_drawings WHERE quote_record_id = ?", (quote_id,))
        self.connection.execute("DELETE FROM quote_records WHERE id = ?", (quote_id,))
        return record

    def has_incompatible_drawing(self, quote_id: int, customer_id: int | None) -> bool:
        return self.connection.execute(
            """
            SELECT 1 FROM quote_record_drawings AS link
            LEFT JOIN customer_drawing_files AS f ON f.id = link.drawing_file_id
            LEFT JOIN customer_drawing_groups AS g ON g.id = f.group_id
            WHERE link.quote_record_id = ? AND (g.customer_id IS NULL OR g.customer_id IS NOT ?)
            LIMIT 1
            """,
            (quote_id, customer_id),
        ).fetchone() is not None

    def link_drawing(self, quote_record_id: int, drawing_file_id: int, *, actor: str) -> bool:
        self.connection.execute(
            """
            INSERT OR IGNORE INTO quote_record_drawings (quote_record_id, drawing_file_id, created_by, created_at)
            SELECT q.id, f.id, ?, ?
            FROM quote_records AS q
            CROSS JOIN customer_drawing_files AS f
            WHERE q.id = ? AND f.id = ?
            """,
            (actor, now_text(), quote_record_id, drawing_file_id),
        )
        row = self.connection.execute(
            """
            SELECT 1
            FROM quote_record_drawings AS link
            JOIN quote_records AS q ON q.id = link.quote_record_id
            JOIN customer_drawing_files AS f ON f.id = link.drawing_file_id
            WHERE link.quote_record_id = ? AND link.drawing_file_id = ?
            """,
            (quote_record_id, drawing_file_id),
        ).fetchone()
        return row is not None

    def unlink_drawing(self, quote_record_id: int, link_id: int) -> bool:
        cursor = self.connection.execute(
            "DELETE FROM quote_record_drawings WHERE id = ? AND quote_record_id = ?",
            (link_id, quote_record_id),
        )
        return cursor.rowcount == 1

    def drawing_links(self, quote_record_ids: Sequence[int]) -> dict[int, list[QuoteDrawingLink]]:
        normalized_ids = tuple(dict.fromkeys(int(quote_id) for quote_id in quote_record_ids))
        if not normalized_ids:
            return {}
        placeholders = ",".join("?" for _ in normalized_ids)
        rows = self.connection.execute(
            f"""
            SELECT id, quote_record_id, drawing_file_id, created_by, created_at
            FROM quote_record_drawings
            WHERE quote_record_id IN ({placeholders})
            ORDER BY id ASC
            """,
            normalized_ids,
        ).fetchall()
        links: dict[int, list[QuoteDrawingLink]] = {quote_id: [] for quote_id in normalized_ids}
        for row in rows:
            links[int(row["quote_record_id"])].append(
                QuoteDrawingLink(
                    id=int(row["id"]),
                    quote_record_id=int(row["quote_record_id"]),
                    drawing_file_id=int(row["drawing_file_id"]),
                    created_by=str(row["created_by"] or ""),
                    created_at=str(row["created_at"]),
                )
            )
        return links

    def add_revision(self, before: QuoteRecord, after: QuoteRecord, *, actor: str) -> None:
        self.connection.execute(
            """
            INSERT INTO quote_record_revisions (quote_id, changed_by, before_json, after_json, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                before.id,
                actor,
                json.dumps(before.payload(), ensure_ascii=False, sort_keys=True),
                json.dumps(after.payload(), ensure_ascii=False, sort_keys=True),
                now_text(),
            ),
        )

    def stats(self) -> QuoteStats:
        row = self.connection.execute(
            """
            SELECT
              COUNT(*) AS total,
              COUNT(DISTINCT customer_name) AS customers,
              COUNT(DISTINCT COALESCE(NULLIF(bld_no, ''), product_model)) AS models
            FROM quote_records
            """
        ).fetchone()
        return QuoteStats(
            total=int(row["total"] or 0),
            customers=int(row["customers"] or 0),
            models=int(row["models"] or 0),
        )

    def next_quote_no(self, day: str) -> str:
        # Sync brings in quote rows, not another installation's counter. Reserve
        # the next sequence in a single write so concurrent writers cannot race.
        # GLOB uses the quote_no prefix index. Compare suffixes numerically past 999.
        self.connection.execute(
            """
            INSERT INTO quote_no_counters (day, last_seq)
            VALUES (?, (
                SELECT COALESCE(MAX(CAST(substr(quote_no, 8) AS INTEGER)), 0) + 1
                FROM quote_records
                WHERE quote_no GLOB ? AND length(quote_no) <= 20
                  AND substr(quote_no, 8) NOT GLOB '*[^0-9]*'
            ))
            ON CONFLICT(day) DO UPDATE SET last_seq = MAX(last_seq + 1, excluded.last_seq)
            """,
            (day, f"Q{day}[0-9][0-9][0-9]*"),
        )
        row = self.connection.execute(
            "SELECT last_seq FROM quote_no_counters WHERE day = ?",
            (day,),
        ).fetchone()
        return f"Q{day}{int(row['last_seq']):03d}"

    def list_by_quote_no(self, quote_no: str) -> list[QuoteRecord]:
        rows = self.connection.execute(
            "SELECT * FROM quote_records WHERE quote_no = ? ORDER BY id ASC",
            (quote_no,),
        ).fetchall()
        return [record for record in (_record(row) for row in rows) if record is not None]

    def detail_snapshot(self, quote_no: str) -> tuple[list[QuoteRecord], dict[int, list[QuoteDrawingLink]]]:
        # Both reads must see the same customer assignment. The read-only unit of work closes the snapshot.
        if not self.connection.in_transaction:
            self.connection.execute("BEGIN")
        records = self.list_by_quote_no(quote_no)
        return records, self.drawing_links([record.id for record in records])

    def customer_summary(self, customer_id: int, customer_name: str) -> CustomerQuoteStats:
        row = self.connection.execute(
            f"""
            SELECT {_SUMMARY_FIELDS}
            FROM quote_records
            WHERE customer_id = ? OR (customer_id IS NULL AND customer_name = ? COLLATE NOCASE)
            """,
            (customer_id, customer_name),
        ).fetchone()
        return _customer_stats(row)

    def customer_summaries(self, customers: Sequence[tuple[int, str]]) -> dict[int, CustomerQuoteStats]:
        names = {int(customer_id): str(name) for customer_id, name in customers}
        if not names:
            return {}
        if len(names) == 1:
            customer_id, name = next(iter(names.items()))
            return {customer_id: self.customer_summary(customer_id, name)}
        result: dict[int, CustomerQuoteStats] = {
            cid: {"quote_count": 0, "product_count": 0, "latest_quote_date": ""} for cid in names
        }
        has_legacy = self.connection.execute(
            "SELECT 1 FROM quote_records WHERE customer_id IS NULL LIMIT 1"
        ).fetchone() is not None
        for ids in batched(names, CUSTOMER_SUMMARY_BATCH_SIZE):
            if has_legacy:
                # Join only unlinked rows by name. Deduplicate quote and product keys
                # after merging both sources, as one quote can contain rows of both kinds.
                placeholders = ",".join("(?, ?)" for _ in ids)
                rows = self.connection.execute(
                    f"""
                    WITH selected(cid, name) AS (VALUES {placeholders}),
                    matched AS (
                        SELECT customer_id, id, quote_no, bld_no, product_model, quote_date
                        FROM quote_records WHERE customer_id IN (SELECT cid FROM selected)
                        UNION ALL
                        SELECT s.cid, q.id, q.quote_no, q.bld_no, q.product_model, q.quote_date
                        FROM quote_records q JOIN selected s ON q.customer_name = s.name COLLATE NOCASE
                        WHERE q.customer_id IS NULL
                          -- Pre-filter other batches before scanning selected to resolve the ID.
                          AND q.customer_name COLLATE NOCASE IN (SELECT name FROM selected)
                    )
                    SELECT customer_id, {_SUMMARY_FIELDS} FROM matched GROUP BY customer_id
                    """,
                    [value for cid in ids for value in (cid, names[cid])],
                )
            else:
                placeholders = ",".join("?" for _ in ids)
                rows = self.connection.execute(
                    f"""
                    SELECT customer_id, {_SUMMARY_FIELDS}
                    FROM quote_records WHERE customer_id IN ({placeholders}) GROUP BY customer_id
                    """,
                    ids,
                )
            for row in rows:
                result[int(row["customer_id"])] = _customer_stats(row)
        return result

    def customer_history(self, customer_id: int, customer_name: str, *, limit: int) -> list[CustomerQuoteHistoryRow]:
        rows = self.connection.execute(
            """
            SELECT COALESCE(NULLIF(quote_no, ''), '历史报价-' || id) AS quote_no,
                   quote_date,
                   COUNT(*) AS line_count,
                   COUNT(DISTINCT COALESCE(NULLIF(bld_no, ''), product_model)) AS product_count,
                   GROUP_CONCAT(DISTINCT currency) AS currency,
                   GROUP_CONCAT(DISTINCT quoted_by) AS quoted_by
            FROM quote_records
            WHERE customer_id = ? OR (customer_id IS NULL AND customer_name = ? COLLATE NOCASE)
            GROUP BY COALESCE(NULLIF(quote_no, ''), '历史报价-' || id), quote_date
            ORDER BY quote_date DESC, quote_no DESC
            LIMIT ?
            """,
            (customer_id, customer_name, max(1, min(200, int(limit)))),
        ).fetchall()
        return [
            {
                "quote_no": str(row["quote_no"]),
                "quote_date": str(row["quote_date"]),
                "line_count": int(row["line_count"]),
                "product_count": int(row["product_count"]),
                "currency": str(row["currency"] or ""),
                "quoted_by": str(row["quoted_by"] or ""),
            }
            for row in rows
        ]

    def customer_product_options(self, customer_id: int, customer_name: str) -> list[dict[str, str]]:
        rows = self.connection.execute(
            """
            SELECT DISTINCT COALESCE(NULLIF(bld_no, ''), product_model) AS bld_no,
                   customer_product_code
            FROM quote_records
            WHERE (customer_id = ? OR (customer_id IS NULL AND customer_name = ? COLLATE NOCASE))
              AND COALESCE(NULLIF(bld_no, ''), product_model) <> ''
            ORDER BY bld_no COLLATE NOCASE, customer_product_code COLLATE NOCASE
            """,
            (customer_id, customer_name),
        ).fetchall()
        return [
            {
                "bld_no": str(row["bld_no"]),
                "customer_product_code": str(row["customer_product_code"] or ""),
            }
            for row in rows
        ]

    def rename_customer_references(self, customer_id: int, old_name: str, new_name: str) -> int:
        cursor = self.connection.execute(
            """
            UPDATE quote_records
            SET customer_id = ?, customer_name = ?, version = version + 1, updated_at = ?
            WHERE customer_id = ? OR (customer_id IS NULL AND customer_name = ? COLLATE NOCASE)
            """,
            (customer_id, new_name, now_text(), customer_id, old_name),
        )
        return int(cursor.rowcount)

    def audit(self, action: str, quote: QuoteRecord, *, actor: str) -> None:
        log_event(
            self.connection,
            action,
            "quote_record",
            str(quote.id),
            f"{quote.customer_name} {quote.bld_no}",
            actor=actor,
        )


ConnectionFactory = Callable[[Path], sqlite3.Connection]


class SQLiteQuoteUnitOfWork:
    def join(self, transaction: object) -> SQLiteQuoteRepository:
        # The caller owns the active transaction and its commit.
        if not isinstance(transaction, sqlite3.Connection) or not transaction.in_transaction:
            raise RuntimeError("Joining a quote write requires an active transaction.")
        return SQLiteQuoteRepository(transaction)

    def __init__(self, database_path: Path, *, connection_factory: ConnectionFactory = connect) -> None:
        self.database_path = database_path
        self.connection_factory = connection_factory
        self.connection: sqlite3.Connection | None = None
        self.repository: SQLiteQuoteRepository
        self._committed = False

    def __enter__(self) -> SQLiteQuoteUnitOfWork:
        self.connection = self.connection_factory(self.database_path)
        self.repository = SQLiteQuoteRepository(self.connection)
        self._committed = False
        return self

    def commit(self) -> None:
        if self.connection is None:
            raise RuntimeError("Quote unit of work is not active.")
        self.connection.commit()
        self._committed = True

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        if self.connection is None:
            return
        if exc_type is not None or not self._committed:
            self.connection.rollback()
        self.connection.close()
        self.connection = None
