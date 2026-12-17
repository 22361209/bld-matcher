"""Versioned edits and staged raw-material repricing for the local tube catalogue."""
from __future__ import annotations

from collections.abc import Mapping

from app.platform.audit_store import log_event
from app.platform.record_revision import EditConflict, record_revision, revision_time

from .costing import PURCHASED, SUBCONTRACTED, apply_unit_cost, cost_rows, price_input
from .domain import normalize_spec_search


def _sources(connection, query: str) -> list[dict]:
    roots = cost_rows(connection, source_only=True)
    aliases: dict[str, list[str]] = {}
    for alias, source in connection.execute(
        "SELECT code, borrowed_from FROM tube_items WHERE active=1 AND borrowed_from != '' ORDER BY code"
    ):
        aliases.setdefault(source, []).append(alias)
    needle = query.strip().casefold()
    spec = normalize_spec_search(query).casefold()
    result = []
    for row in roots:
        row["aliases"] = aliases.get(row["code"], [])
        if (not needle or needle in row["code"].casefold() or needle in row["name"].casefold()
                or spec in normalize_spec_search(row["spec"]).casefold()
                or any(needle in code.casefold() for code in row["aliases"])):
            result.append(row)
    return result


def _editable(connection, item_id: int) -> dict:
    rows = cost_rows(connection, source_only=True, item_id=item_id)
    if not rows:
        raise EditConflict("管件不存在、已停用或已改为借用编号，请重新选择来源管件。")
    row = rows[0]
    row["revision"] = record_revision(row)
    return row


def _pricing(row: dict, form: Mapping) -> dict:
    result = {**row, "material_attribute": form.get("material_attribute"),
              "purchase_price": None, "raw_price": None, "processing_fee": None}
    if result["material_attribute"] == PURCHASED:
        result["purchase_price"] = price_input(form.get("purchase_price"), "外购成品单价")
    elif result["material_attribute"] == SUBCONTRACTED:
        result["raw_price"] = price_input(form.get("raw_price"), "管材单价")
        result["processing_fee"] = price_input(form.get("processing_fee"), "委外加工费")
    else:
        raise ValueError("请选择外购成品或自购毛坯管委外加工。")
    apply_unit_cost(result)
    if not result["unit_price"]:
        raise ValueError(f"请核对 {row['code']} 的单根耗料重量和单价，单件成本暂时无法计算。")
    return result


def _persist(connection, row: dict, actor: str, action: str) -> None:
    if not actor.strip():
        raise ValueError("请登录后再维护管件成本。")
    connection.execute("""
        INSERT INTO tube_item_costs
            (tube_id, material_attribute, purchase_price, raw_price, processing_fee, version, updated_at, updated_by)
        VALUES (:id, :material_attribute, :purchase_price, :raw_price, :processing_fee, 1, :updated_at, :updated_by)
        ON CONFLICT(tube_id) DO UPDATE SET
            material_attribute=excluded.material_attribute, purchase_price=excluded.purchase_price,
            raw_price=excluded.raw_price, processing_fee=excluded.processing_fee,
            version=tube_item_costs.version+1, updated_at=excluded.updated_at, updated_by=excluded.updated_by
    """, {**row, "updated_at": revision_time(), "updated_by": actor})
    # General audit readers need a trace of each change, not the confidential amount.
    log_event(connection, action, "tube_item_cost", row["code"],
              f"{row['material_attribute']}，版本 {row['version'] + 1}", actor=actor)


def _batch(connection, query: str, price: str) -> dict:
    price = price_input(price, "管材新单价")
    affected = [row for row in _sources(connection, query)
                if row["material_attribute"] == SUBCONTRACTED and row["raw_price"] != price]
    token = record_revision({"query": query, "raw_price": price, "rows": affected})
    rows = []
    for row in affected:
        revised = _pricing(row, {**row, "raw_price": price})
        rows.append({**revised, "old_raw_price": row["raw_price"], "old_unit_price": row["unit_price"]})
    return {"rows": rows, "digest": token, "raw_price": price}


class TubeCostService:
    def __init__(self, unit_of_work_factory):
        self._work = unit_of_work_factory

    def list(self, query: str) -> list[dict]:
        with self._work() as work:
            work.connection.execute("BEGIN")
            return _sources(work.connection, query)

    def get(self, item_id: int) -> dict:
        with self._work() as work:
            return _editable(work.connection, item_id)

    def save(self, item_id: int, form: Mapping, *, actor: str, transaction=None) -> dict:
        if transaction is not None:
            return self._save(transaction, item_id, form, actor)
        with self._work() as work:
            work.connection.execute("BEGIN IMMEDIATE")
            saved = self._save(work.connection, item_id, form, actor)
            work.commit()
            return saved

    @staticmethod
    def _save(connection, item_id, form, actor):
        row = _editable(connection, item_id)
        if form.get("revision") != row["revision"]:
            raise EditConflict("管件资料或成本已变化，请重新打开核对。")
        revised = _pricing(row, form)
        _persist(connection, revised, actor, "修改管件成本")
        saved = _editable(connection, item_id)
        return saved

    def preview(self, query: str, price: str) -> dict:
        with self._work() as work:
            work.connection.execute("BEGIN")
            return _batch(work.connection, query, price)

    def apply(self, query: str, price: str, digest: str, *, actor: str, transaction=None) -> int:
        if transaction is not None:
            return self._apply(transaction, query, price, digest, actor)
        with self._work() as work:
            work.connection.execute("BEGIN IMMEDIATE")
            count = self._apply(work.connection, query, price, digest, actor)
            work.commit()
            return count

    @staticmethod
    def _apply(connection, query, price, digest, actor):
        plan = _batch(connection, query, price)
        if not plan["rows"] or digest != plan["digest"]:
            raise EditConflict("管件、单价或调价范围已变化，请重新预览。")
        for row in plan["rows"]:
            _persist(connection, row, actor, "批量调整管材单价")
        return len(plan["rows"])
