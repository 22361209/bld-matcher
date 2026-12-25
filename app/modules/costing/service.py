from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from .stamping_identity import stamping_price_issue
from .component_prices import retain_projections
from .component_usage import record_component_uses
from .formatters import editor_manufacturing
from .historical_categories import suggested_line_category
from .domain import (
    COST_KIND_LABELS, DEFAULT_MATERIAL_ATTRIBUTE, CostingConflict, CostingNotFound, CostingValidationError,
    calculate_cost, displayed_cost, text,
)
from .grid import COLUMN_FILTER_FIELDS, column_filter_options, matches_columns, normalize_column_filters
from .line_categories import CategoryCatalog
from .estimate_inputs import restored_inputs
from .ports import CostingRepository, CostingUnitOfWorkFactory
from .price_sources import PriceSources, validate_sources
from .price_trial import DEFAULT_FORMULA, FORMULAS, PAGE_SIZE, compare_prices
from .repository import SQLiteCostingUnitOfWork
from .weight_cost import copy_weight


def _timestamp() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def evaluate(repo, data, *, before=None, preview=False):
    """Every editor operation validates prices, category use and dependencies in one view."""
    if {"migration", "migration_review", "intake"} & data.keys():
        raise CostingValidationError("请刷新后按成本明细保存。")
    if "credit_required" in data and data["credit_required"] is not True:
        raise CostingValidationError("不能清除实际抵减要求。")
    if "approved_cost" in data:
        raise CostingValidationError("成本只按明细计算，请移除整单核定字段。", "approved_cost")
    if {"copy_credit", "pair", "peer_code", "peer_version", "create_pair"} & data.keys() or (
            "scrap_credit_override" not in data and {"scrap_credit", "theoretical_scrap"} & data.keys()):
        raise CostingValidationError("成本单格式已更新，手动抵减请填写实际抵减额。")
    prior = {r["id"]: r for r in before["items"]} if before else {}
    inputs = {**(before or {}), **data, "source_info": (before or {}).get("source_info", {})}
    raw = inputs.get("items", [])
    if before and isinstance(data.get("items"), list):
        raw = inputs["items"] = restored_inputs(raw, before)
    if isinstance(data.get("items"), list):
        # Editor requests carry a price selection, never an authoritative exact ratio.
        raw = inputs["items"] = [
            {k: v for k, v in row.items() if k != "unit_price_fraction"}
            if isinstance(row, Mapping) and "unit_price_fraction" in row else row for row in raw
        ]

    def resolve(record):
        if before:
            record["id"] = before["id"]
        seen = set()
        for row in record["items"]:
            key = row["id"]
            if key and (key not in prior or key in seen):
                raise CostingConflict("明细编号重复或已变化，请重新打开成本单。")
            if key:
                seen.add(key)
            row["source_info"] = prior[key].get("source_info", {}) if key else {}
            row.setdefault("material_attribute", DEFAULT_MATERIAL_ATTRIBUTE)
        validate_sources(repo, record, before, raw_items=raw, preview=preview)
        retain_projections(record)

    record = calculate_cost(inputs, previous=before, catalog=repo.category_catalog(),
                            preview=preview,
                            resolve_sources=resolve)
    record_component_uses(record, raw)
    return record


def _inherit_identity(record, before):
    """Carry only the permanent identity into a freshly calculated revision."""
    record.update(id=before["id"], version=before["version"] + 1, created_at=before["created_at"],
                  created_by=before["created_by"], source=before["source"])


def _assign_identity(record, actor, *, before=None, source="manual"):
    now = _timestamp()
    if before is None:
        record.update(id=uuid4().hex, version=1, created_at=now, created_by=actor, source=source)
    else:
        _inherit_identity(record, before)
    record.update(updated_at=now, updated_by=actor)
    for row in record["items"]:
        if not row["id"]:
            row["id"] = uuid4().hex


class CostingService:
    def __init__(self, db_path: Path, *, unit_of_work_factory: CostingUnitOfWorkFactory | None = None) -> None:
        self.db_path = Path(db_path)
        self._uow = unit_of_work_factory or (lambda write: SQLiteCostingUnitOfWork(self.db_path, write=write))

    def lookup_prices(self, query) -> list[dict]:
        with self._uow(False) as uow:
            return PriceSources(uow.repository).search(query)

    def add_stamping_rates(self, candidates):
        with self._uow(False) as uow:
            PriceSources(uow.repository).add_stamping_rates(candidates)

    def category_catalog(self) -> CategoryCatalog:
        with self._uow(False) as uow:
            return uow.repository.category_catalog()

    def preview(self, data: Mapping[str, object], *, previous: dict | None = None) -> dict:
        with self._uow(False) as work:
            if previous:
                stored = work.repository.get(previous["id"])
                if not stored or stored["version"] != previous["version"]:
                    raise CostingConflict()
                previous = stored
            record = evaluate(work.repository, data, before=previous, preview=True)
        record.pop("id", None)
        editor_manufacturing(record)
        return record

    def copy_draft(self, record_id: str, catalog: CategoryCatalog) -> tuple[dict, str]:
        original = self.get(record_id)
        # Copy editable inputs, then validate them as a new sheet. The original's
        # saved totals cannot certify today's references or a new component use.
        draft = {key: original.get(key) for key in (
            "code", "kind", "name", "brand", "models", "remark", "scrap_unit_price",
            "scrap_credit_override", "suggested_tax_price_override",
        )}
        if original.get("credit_required"):
            draft["credit_required"] = True
        draft["items"] = []
        for index, item in enumerate(original["items"], 1):
            if issue := stamping_price_issue(item):
                raise CostingConflict(f"原单第 {index} 行{issue}请保存原单后再复制。")
            row = dict(copy_weight(item))
            row["category"] = suggested_line_category(item, catalog=catalog, kind=original["kind"])
            for key in ("id", "source_info", "category_id", "category_group", "line_total_fraction"):
                row.pop(key, None)
            source_kind = (row.get("cost_source") or {}).get("kind")
            if source_kind == "part":
                row["part_price_mode"] = "manual"
            elif source_kind in {"component", "tube"}:
                # The original binding can be verified even when no price was available.
                row["copy_price_from"] = {"id": original["id"], "version": original["version"], "item_id": item["id"]}
                if row.get("unit_price") is not None:
                    row.update(part_price_mode="selected", picked_price_fraction=row.get("unit_price_fraction"))
            draft["items"].append(row)
        try:
            record = self.preview(draft)
        except (CostingConflict, CostingValidationError) as exc:
            # Keep the draft editable so an invalid reference can be reselected.
            record = {**draft, "status": "draft", "issues": [exc.message], "net_cost": None,
                      "manufacturing_cost": None, "minimum_tax_price": None,
                      "suggested_tax_price": draft["suggested_tax_price_override"]}
            for row in record["items"]:
                row.update(line_total=None, issues=[])
        else:
            for row, checked in zip(draft["items"], record["items"], strict=True):
                row.update(line_total=checked["line_total"], issues=checked["issues"])
                if "line_total_fraction" in checked:
                    row["line_total_fraction"] = checked["line_total_fraction"]
            record["items"] = draft["items"]
            record.pop("source_info", None)
        record["code"] = ""
        return record, original["code"]

    @staticmethod
    def _summaries(repo: CostingRepository, q: str, kind: str, status: str, sort: str) -> list[dict]:
        # Filter by the current price projection before paging, including older saved drafts.
        rows = (displayed_cost(row) for row in repo.summaries(q=q, kind=kind, status="", sort=sort))
        return [row for row in rows if not status or row["status"] == status]

    def list(self, q: str = "", kind: str = "", status: str = "", page: int = 1,
             page_size: int = 50, sort: str = "code", column_filters: Mapping[str, object] | None = None,
             *, summary_only: bool = False,
             facet_fields: Sequence[str] | None = None) -> dict:
        q = self._list_query(q, kind, status)
        selected = normalize_column_filters(column_filters)
        if sort not in {"updated", "code", "code_desc"}:
            raise CostingValidationError("排序条件无效。", "sort")
        try:
            page, page_size = max(1, int(page)), max(1, min(200, int(page_size)))
        except (ValueError, TypeError) as exc:
            raise CostingValidationError("分页参数无效。", "page") from exc
        with self._uow(False) as uow:
            matching = None
            summaries = []
            if status or selected or summary_only or facet_fields is not None:
                summaries = self._summaries(uow.repository, q, kind, status, sort)
                matching = [row for row in summaries if matches_columns(row, selected)] if selected else summaries
            total = len(matching) if matching is not None else uow.repository.count(q=q, kind=kind, status=status)
            pages = max(1, (total + page_size - 1) // page_size)
            page = min(page, pages)
            offset = (page - 1) * page_size
            if matching is None:
                records = uow.repository.list(q=q, kind=kind, status=status, sort=sort, limit=page_size, offset=offset)
            else:
                records = matching[offset:offset + page_size]
                if not summary_only:
                    records = uow.repository.get_many([row["id"] for row in records])
        if not summary_only:
            records = [displayed_cost(record) for record in records]
        result = {"records": records, "total": total, "page": page, "page_size": page_size, "pages": pages}
        if facet_fields is not None:
            result["column_filter_options"] = column_filter_options(summaries, selected, facet_fields)
        return result

    @staticmethod
    def _list_query(q: str, kind: str, status: str) -> str:
        if kind not in {"", *COST_KIND_LABELS} or status not in {"", "ready", "draft"}:
            raise CostingValidationError("筛选条件无效。")
        return text(q, "q")

    def filter_options(self, q: str = "", kind: str = "", status: str = "",
                       column_filters: Mapping[str, object] | None = None,
                       *, fields: Sequence[str] = COLUMN_FILTER_FIELDS) -> dict[str, list[dict[str, object]]]:
        q = self._list_query(q, kind, status)
        selected = normalize_column_filters(column_filters)
        with self._uow(False) as uow:
            records = self._summaries(uow.repository, q, kind, status, "code")
        return column_filter_options(records, selected, fields)

    def get(self, record_id: str) -> dict:
        with self._uow(False) as uow:
            record = uow.repository.get(record_id)
            if record is None:
                raise CostingNotFound()
            return displayed_cost(record)

    def sale_price_trial(self, user_id: int, *, record_id: str = "", page: str = "1") -> dict:
        record_id = text(record_id, "record_id")
        try:
            requested = int(page)
        except (TypeError, ValueError) as exc:
            raise CostingValidationError("试算分页参数无效。", "page") from exc
        with self._uow(False) as uow:
            repo = uow.repository
            default = repo.price_trial_default(user_id) or DEFAULT_FORMULA
            if record_id:
                sources = repo.price_trial_rows(record_id=record_id, limit=1, offset=0)
                if not sources:
                    raise CostingNotFound()
                total = pages = selected = 1
            else:
                total = repo.count(q="", kind="", status="")
                pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
                selected = min(max(1, requested), pages)
                sources = repo.price_trial_rows(record_id="", limit=PAGE_SIZE, offset=(selected - 1) * PAGE_SIZE)
        return {"default_formula": default, "rows": [compare_prices(row) for row in sources],
                "page": selected, "pages": pages, "total": total}

    def set_sale_price_trial_default(self, user_id: int, value: object) -> str:
        if not isinstance(value, str) or value not in FORMULAS:
            raise CostingValidationError("请选择有效的售价试算公式。", "formula")
        with self._uow(True) as uow:
            uow.repository.set_price_trial_default(user_id, value)
            uow.commit()
        return value

    def find_exact_model(self, code: str) -> dict | None:
        """Read a model's identity for the plan selector without recalculating the sheet."""
        normalized = text(code, "q").upper()
        if not normalized:
            return None
        with self._uow(False) as uow:
            row = uow.repository.find_code(normalized)
        return {key: row[key] for key in ("id", "code", "kind")} if row is not None else None

    @staticmethod
    def _actor(actor: str) -> str:
        actor = text(actor, "actor")
        if not actor:
            raise CostingValidationError("写入成本必须记录操作人。", "actor")
        return actor

    def create(self, data: Mapping[str, object], *, actor: str, source: str = "manual") -> dict:
        actor = self._actor(actor)
        if not isinstance(data, Mapping) or source not in {"manual", "api", "copy"}:
            raise CostingValidationError("成本单或来源无效，请使用规范明细。")
        with self._uow(True) as uow:
            record = evaluate(uow.repository, data)
            _assign_identity(record, actor, source=source)
            uow.repository.check_new_code(record["code"], record["id"])
            uow.repository.insert(record)
            uow.repository.add_revision(None, record, actor=actor, action="create")
            uow.commit()
        return displayed_cost(record)

    @staticmethod
    def _save_edit(repo: CostingRepository, before: dict, record: dict, actor: str) -> None:
        if before["code"] != record["code"]:
            repo.check_new_code(record["code"], record["id"])
        if not repo.update(record, expected_version=before["version"]):
            raise CostingConflict()
        repo.add_revision(before, record, actor=actor, action="update")

    def update(self, record_id: str, data: Mapping[str, object], *, expected_version: int, actor: str) -> dict:
        actor = self._actor(actor)
        if isinstance(expected_version, bool) or not isinstance(expected_version, int) or expected_version < 1:
            raise CostingValidationError("请提供当前成本单版本。", "version")
        if not isinstance(data, Mapping):
            raise CostingValidationError("成本单格式无效。")
        with self._uow(True) as uow:
            repo = uow.repository
            before = repo.get(record_id)
            if before is None:
                raise CostingNotFound()
            if before["version"] != expected_version:
                raise CostingConflict("成本单已被其他操作修改。请保留当前输入，重新打开最新成本单后核对。")
            record = evaluate(repo, data, before=before)
            _assign_identity(record, actor, before=before)
            self._save_edit(repo, before, record, actor)
            uow.commit()
        return displayed_cost(record)

    def revisions(self, record_id: str) -> list[dict]:
        with self._uow(False) as uow:
            if uow.repository.get(record_id) is None:
                raise CostingNotFound()
            return uow.repository.revisions(record_id)

    def references(self) -> dict:
        with self._uow(False) as uow:
            return uow.repository.references()
