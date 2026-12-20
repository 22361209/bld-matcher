from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path

from .category_repository import CategoryRepository
from .domain import CostingConflict
from .transfer_codec import check_revision_size
from .line_categories import CategoryCatalog
from .schema import COSTING_TABLES, install_current_schema


SCHEMA_VERSION = 8
TRIAL_ARCHIVE_NOTICE = "成本试用库格式不受支持。请保留原目录和备份，在新目录初始化后导入已核对的资料。"
OLD_LEDGER_NOTICE = "旧成本账本不能直接使用，请先核对备份并在空账本接入首批资料。"
LIST_ORDER = {"updated": "updated_at DESC, code ASC", "code": "code ASC", "code_desc": "code DESC"}
SUMMARY_COLUMNS = ("id", "code", "kind", "name", "brand", "models", "status")
# Check the retired field even for price-only reads. displayed_cost strips its null placeholder.
SUMMARY_FIELDS = ("calculated_cost", "approved_cost", "scrap_credit", "scrap_credit_fraction", "net_cost", "net_cost_fraction", "suggested_tax_price_override",
                  "scrap_mode", "scrap_complete", "scrap_credit_override", "theoretical_scrap")


def _trial_tables(connection: sqlite3.Connection) -> dict[str, str]:
    tables = {name: ddl for name, ddl in connection.execute("SELECT name, sql FROM sqlite_master WHERE type='table'")
              if not name.startswith("sqlite_")}
    if tables.keys() - {"costing_schema", *COSTING_TABLES}:
        raise ValueError("成本试用数据库必须独立，不能使用其他业务数据库。")
    if tables and "costing_schema" not in tables:
        raise ValueError(TRIAL_ARCHIVE_NOTICE)
    if "costing_schema" in tables:
        versions = connection.execute("SELECT version FROM costing_schema").fetchall()
        columns = {row[1]: row for row in connection.execute("PRAGMA table_info(costing_records)")}
        marker = columns.get("ledger_format")
        if (versions != [(SCHEMA_VERSION,)] or not set(COSTING_TABLES).issubset(tables)
                or not marker or not marker[3] or marker[4] != str(SCHEMA_VERSION)):
            raise ValueError(TRIAL_ARCHIVE_NOTICE)
    return tables


def require_trial_schema(path: Path) -> None:
    """The serving process may verify, but must never initialize or migrate, a trial ledger."""
    from .detail_migration import needs_detail_migration

    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as connection:
            if not _trial_tables(connection):
                raise ValueError(TRIAL_ARCHIVE_NOTICE)
            if needs_detail_migration(connection):
                raise ValueError("试用库仍有整单核定成本。请先备份，再运行 init 按保存的成本明细升级。")
    except sqlite3.Error as exc:
        raise ValueError("无法核对成本试用数据库，请检查文件和访问权限。") from exc


def initialize_costing_database(path: Path, *, existing: bool = False) -> None:
    """Explicitly initialize an isolated trial store; never migrate an unrelated database."""
    path = Path(path).resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    database = sqlite3.connect(path.as_uri() + "?mode=rw", uri=True) if existing else sqlite3.connect(path)
    with closing(database) as connection, connection:
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("BEGIN IMMEDIATE")
        if _trial_tables(connection):
            from .detail_migration import migrate_detail_costs

            migrate_detail_costs(connection)
            return
        if existing:
            raise ValueError(TRIAL_ARCHIVE_NOTICE)
        connection.execute(f"CREATE TABLE costing_schema (version INTEGER PRIMARY KEY CHECK(version = {SCHEMA_VERSION}))")
        install_current_schema(connection)
        connection.execute("INSERT INTO costing_schema(version) VALUES (?)", (SCHEMA_VERSION,))


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def _current(payload):
    record = json.loads(payload)
    if "migration" in record or "migration_review" in record:
        raise CostingConflict(OLD_LEDGER_NOTICE)
    return record


def _check_time(previous: str, updated: str) -> None:
    # Imported timestamps can use a different offset. Compare instants, not ISO text.
    if datetime.fromisoformat(updated) < datetime.fromisoformat(previous):
        raise CostingConflict("本机时间早于成本单上一版的修改时间，请校准两端时钟后再保存或更新。")


def _filters(q: str, kind: str, status: str) -> tuple[str, list[str]]:
    clauses: list[str] = []
    parameters: list[str] = []
    if q:
        # INSTR treats '%' and '_' as literal search text instead of SQL wildcards.
        clauses.append("(instr(upper(code), ?) OR instr(upper(name), ?) OR instr(upper(brand), ?) OR instr(upper(models), ?))")
        parameters.extend([q.upper()] * 4)
    if kind:
        clauses.append("kind = ?")
        parameters.append(kind)
    if status:
        clauses.append("status = ?")
        parameters.append(status)
    return (" WHERE " + " AND ".join(clauses) if clauses else ""), parameters


class SQLiteCostingRepository:
    def __init__(self, connection: sqlite3.Connection) -> None:
        self.connection = connection

    def category_catalog(self) -> CategoryCatalog:
        return CategoryRepository(self.connection).catalog()

    def get(self, record_id: str) -> dict | None:
        row = self.connection.execute("SELECT payload_json FROM costing_records WHERE id=?", (record_id,)).fetchone()
        return _current(row[0]) if row else None

    def find_code(self, code: str) -> dict | None:
        row = self.connection.execute("SELECT payload_json FROM costing_records WHERE code=?", (code,)).fetchone()
        return _current(row[0]) if row else None

    def check_new_code(self, code: str, record_id: str) -> None:
        # Match the transfer/sync uniqueness rule on interactive creation or rename.
        # SQLite NOCASE alone treats some Unicode case equivalents as distinct.
        key = code.casefold()
        rows = self.connection.execute("SELECT code FROM costing_records WHERE id != ?", (record_id,))
        if any(row[0].casefold() == key for row in rows):
            raise CostingConflict(f"型号 {code} 已有成本单，不能重复新建或覆盖。")

    def count(self, *, q: str, kind: str, status: str) -> int:
        clause, parameters = _filters(q, kind, status)
        return self.connection.execute("SELECT COUNT(*) FROM costing_records" + clause, parameters).fetchone()[0]

    def list(self, *, q: str, kind: str, status: str, sort: str, limit: int, offset: int) -> list[dict]:
        clause, parameters = _filters(q, kind, status)
        order = LIST_ORDER[sort]
        rows = self.connection.execute(
            "SELECT payload_json FROM costing_records" + clause + f" ORDER BY {order} LIMIT ? OFFSET ?",
            [*parameters, limit, offset],
        ).fetchall()
        return [_current(row[0]) for row in rows]

    def summaries(self, *, q: str, kind: str, status: str, sort: str) -> list[dict]:
        """Read list values only; large detail and import snapshots stay out of filter scans."""
        clause, parameters = _filters(q, kind, status)
        expressions = [*SUMMARY_COLUMNS, *(f"json_extract(payload_json, '$.{field}')" for field in SUMMARY_FIELDS)]
        expressions.append("json_type(payload_json, '$.migration') IS NOT NULL "
                           "OR json_type(payload_json, '$.migration_review') IS NOT NULL")
        # Prior revisions stored a null net for partially calculated sheets.
        # Project just the exact amounts needed for those records, never source snapshots.
        expressions.append("""CASE WHEN json_extract(payload_json, '$.net_cost') IS NULL THEN
            (SELECT json_group_array(json_object(
                'line_total', json_extract(value, '$.line_total'),
                'line_total_fraction', json_extract(value, '$.line_total_fraction')))
             FROM json_each(payload_json, '$.items')) END""")
        rows = self.connection.execute(
            "SELECT " + ", ".join(expressions) + " FROM costing_records" + clause + " ORDER BY " + LIST_ORDER[sort],
            parameters,
        )
        fields = (*SUMMARY_COLUMNS, *SUMMARY_FIELDS)
        result = []
        for row in rows:
            if row[-2]:
                raise CostingConflict(OLD_LEDGER_NOTICE)
            summary: dict = dict(zip(fields, row[:-2], strict=True))
            if row[-1] is not None:
                summary["_amounts"] = json.loads(row[-1])
            result.append(summary)
        return result

    def price_trial_rows(self, *, record_id: str, limit: int, offset: int) -> list[dict]:
        """One bounded read of saved bases; never load full record payloads or source prices."""
        fields = ("net_cost", "net_cost_fraction", "scrap_credit", "scrap_credit_fraction", "approved_cost")
        money = ", ".join(f"json_extract(payload_json, '$.{field}')" for field in fields)
        where, params = (" WHERE id = ?", [record_id]) if record_id else ("", [])
        rows = self.connection.execute(
            f"""SELECT code, {money},
                CASE WHEN json_extract(payload_json, '$.net_cost') IS NULL THEN
                    (SELECT json_group_array(json_object(
                        'line_total', json_extract(value, '$.line_total'),
                        'line_total_fraction', json_extract(value, '$.line_total_fraction')))
                     FROM json_each(payload_json, '$.items'))
                END,
                json_type(payload_json, '$.migration') IS NOT NULL
                    OR json_type(payload_json, '$.migration_review') IS NOT NULL
                FROM costing_records{where} ORDER BY code ASC, id ASC LIMIT ? OFFSET ?""",
            [*params, limit, offset],
        )
        result = []
        for row in rows:
            if row[-1] or row[-3] is not None:
                raise CostingConflict(OLD_LEDGER_NOTICE)
            basis: dict = dict(zip(("code", *fields), row[:-2], strict=True))
            if row[-2] is not None:
                basis["_amounts"] = json.loads(row[-2])
            result.append(basis)
        return result

    def price_trial_default(self, user_id: int) -> str | None:
        row = self.connection.execute(
            "SELECT formula FROM cost_price_trial_preferences WHERE user_id=?", (user_id,),
        ).fetchone()
        return row[0] if row else None

    def set_price_trial_default(self, user_id: int, formula: str) -> None:
        self.connection.execute(
            """INSERT INTO cost_price_trial_preferences (user_id, formula) VALUES (?, ?)
               ON CONFLICT(user_id) DO UPDATE SET formula=excluded.formula""",
            (user_id, formula),
        )

    def get_many(self, record_ids: list[str]) -> list[dict]:
        if not record_ids:
            return []
        placeholders = ",".join("?" for _ in record_ids)
        rows = self.connection.execute(
            "SELECT id, payload_json FROM costing_records WHERE id IN (" + placeholders + ")", record_ids,
        ).fetchall()
        records = {row[0]: _current(row[1]) for row in rows}
        return [records[record_id] for record_id in record_ids]

    def insert(self, record: dict) -> None:
        try:
            self.connection.execute(
                """INSERT INTO costing_records
                (id,code,kind,name,brand,models,status,version,created_at,updated_at,payload_json)
                VALUES (:id,:code,:kind,:name,:brand,:models,:status,:version,:created_at,:updated_at,:payload_json)""",
                {**record, "payload_json": _json(record)},
            )
        except sqlite3.IntegrityError as exc:
            raise CostingConflict(f"型号 {record['code']} 已有成本单，不能重复新建。") from exc

    def update(self, record: dict, *, expected_version: int) -> bool:
        prior = self.connection.execute("SELECT updated_at FROM costing_records WHERE id=? AND version=?",
                                        (record["id"], expected_version)).fetchone()
        if not prior:
            return False
        _check_time(prior[0], record["updated_at"])
        try:
            cursor = self.connection.execute(
                """UPDATE costing_records SET code=:code, kind=:kind, name=:name, brand=:brand,
                models=:models, status=:status, version=:version, updated_at=:updated_at, payload_json=:payload_json
                WHERE id=:id AND version=:expected_version""",
                {**record, "payload_json": _json(record), "expected_version": expected_version},
            )
            return cursor.rowcount == 1
        except sqlite3.IntegrityError as exc:
            raise CostingConflict(f"型号 {record['code']} 已有成本单，不能覆盖。") from exc

    def add_revision(self, before: dict | None, after: dict, *, actor: str, action: str) -> None:
        _check_time(before["updated_at"] if before else after["created_at"], after["updated_at"])
        payload = _json(after)
        check_revision_size(after, payload, actor, action)
        self.connection.execute(
            """INSERT INTO costing_revisions
            (record_id,version,action,actor,created_at,before_json,after_json) VALUES (?,?,?,?,?,?,?)""",
            (after["id"], after["version"], action, actor, after["updated_at"],
             _json(before) if before is not None else None, payload),
        )

    def revisions(self, record_id: str) -> list[dict]:
        rows = self.connection.execute(
            """SELECT id,version,action,actor,created_at,before_json,after_json
            FROM costing_revisions WHERE record_id=? ORDER BY version DESC""", (record_id,),
        ).fetchall()
        return [
            {"id": row[0], "version": row[1], "action": row[2], "actor": row[3], "created_at": row[4],
             "before": json.loads(row[5]) if row[5] else None, "after": json.loads(row[6])}
            for row in rows
        ]

    def references(self) -> dict:
        row = self.connection.execute(
            "SELECT payload_json FROM costing_reference_data WHERE name='workbook'",
        ).fetchone()
        return json.loads(row[0]) if row else {}

    def save_references(self, references: dict) -> None:
        self.connection.execute(
            """INSERT INTO costing_reference_data(name,payload_json) VALUES ('workbook',?)
            ON CONFLICT(name) DO UPDATE SET payload_json=excluded.payload_json""", (_json(references),),
        )


class SQLiteCostingUnitOfWork:
    def __init__(self, path: Path, *, write: bool = False, transaction: object | None = None) -> None:
        self.transaction = transaction
        self.path = Path(path)
        self.write = write
        self.connection: sqlite3.Connection | None = None

    def __enter__(self):
        if self.transaction is not None:
            if not isinstance(self.transaction, sqlite3.Connection) or not self.transaction.in_transaction:
                raise RuntimeError("Expected active costing transaction")
            self.connection = self.transaction
            self.repository = SQLiteCostingRepository(self.connection)
            return self
        # mode=rw prevents service reads or startup from silently creating a database.
        self.connection = sqlite3.connect(self.path.resolve().as_uri() + "?mode=rw", uri=True, timeout=10)
        self.connection.execute("PRAGMA foreign_keys=ON")
        self.connection.execute("BEGIN IMMEDIATE" if self.write else "BEGIN")
        self.repository = SQLiteCostingRepository(self.connection)
        return self

    def commit(self) -> None:
        assert self.connection is not None
        if self.transaction is None:
            self.connection.commit()

    def __exit__(self, exc_type, exc, traceback) -> None:
        assert self.connection is not None
        if self.transaction is not None:
            return
        try:
            self.connection.rollback()
        finally:
            self.connection.close()
