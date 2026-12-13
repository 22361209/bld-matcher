from __future__ import annotations

from collections.abc import Mapping, Sequence
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from .domain import (
    COST_KIND_LABELS, DEFAULT_MATERIAL_ATTRIBUTE, CostingConflict, CostingNotFound, CostingValidationError,
    calculate_cost, displayed_cost, reference_snapshot, text,
)
from .grid import COLUMN_FILTER_FIELDS, column_filter_options, matches_columns, normalize_column_filters
from .historical_categories import convert_to_bushing
from .import_references import reference_digest
from .line_categories import CategoryCatalog, apply_categories
from .line_code_maintenance import plan_line_codes
from .pair_codes import mirror_code
from .pairing import establish_pair, mirror_item_name, update_peer_rows
from .ports import CostingRepository, CostingUnitOfWorkFactory
from .quote_scenarios import Scope, scope_quote
from .repository import SQLiteCostingUnitOfWork


def _timestamp() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def _calculate_edit(before: dict, data: Mapping[str, object], catalog: CategoryCatalog, *, preview: bool) -> dict:
    merged = {**before, **data, "source_info": before["source_info"]}
    record = calculate_cost(merged, previous=before)
    raw_items = data.get("items")
    if isinstance(raw_items, list):
        apply_categories(record["items"], raw_items, before, catalog=catalog, kind=record["kind"], preview=preview)
    else:
        raw_items = None
    convert_to_bushing(before, record, catalog, raw_items=raw_items)
    return record


class CostingService:
    def __init__(self, db_path: Path, *, unit_of_work_factory: CostingUnitOfWorkFactory | None = None) -> None:
        self.db_path = Path(db_path)
        self._uow = unit_of_work_factory or (lambda write: SQLiteCostingUnitOfWork(self.db_path, write=write))

    def category_catalog(self) -> CategoryCatalog:
        with self._uow(False) as uow:
            return uow.repository.category_catalog()

    def calculate(self, data: Mapping[str, object], *, previous: dict | None = None) -> dict:
        if previous is None:
            return calculate_cost(data)
        return _calculate_edit(previous, data, self.category_catalog(), preview=True)

    def preview(self, data: Mapping[str, object], *, previous: dict | None = None) -> dict:
        record = self.calculate(data, previous=previous)
        raw_items = data.get("items")
        if previous is None and isinstance(raw_items, list):
            apply_categories(record["items"], raw_items, catalog=self.category_catalog(), kind=record["kind"], preview=True)
        return record

    def list(self, q: str = "", kind: str = "", status: str = "", page: int = 1,
             page_size: int = 50, sort: str = "code", column_filters: Mapping[str, object] | None = None,
             *, summary_only: bool = False, quote_scope: Scope | None = None,
             facet_fields: Sequence[str] | None = None) -> dict:
        q = self._list_query(q, kind, status)
        selected = normalize_column_filters(column_filters)
        full_records: list[dict] = []
        if sort not in {"updated", "code", "code_desc"}:
            raise CostingValidationError("排序条件无效。", "sort")
        try:
            page, page_size = max(1, int(page)), max(1, min(200, int(page_size)))
        except (ValueError, TypeError) as exc:
            raise CostingValidationError("分页参数无效。", "page") from exc
        with self._uow(False) as uow:
            catalog = uow.repository.category_catalog() if quote_scope and not summary_only else None
            matching = None
            summaries = []
            if selected or summary_only or facet_fields is not None:
                summaries = [displayed_cost(row) for row in uow.repository.summaries(q=q, kind=kind, status=status, sort=sort)]
                matching = [row for row in summaries if matches_columns(row, selected)] if selected else summaries
            total = len(matching) if matching is not None else uow.repository.count(q=q, kind=kind, status=status)
            pages = max(1, (total + page_size - 1) // page_size)
            page = min(page, pages)
            offset = (page - 1) * page_size
            if matching is None:
                records = uow.repository.list(q=q, kind=kind, status=status, sort=sort, limit=page_size, offset=offset)
            else:
                records = matching[offset:offset + page_size]
                if not summary_only or quote_scope is not None:
                    full_records = uow.repository.get_many([row["id"] for row in records])
                    if not summary_only:
                        records = full_records
        if not summary_only:
            records = [displayed_cost(record) for record in records]
        result = {"records": records, "total": total, "page": page, "page_size": page_size, "pages": pages}
        if facet_fields is not None:
            result["column_filter_options"] = column_filter_options(summaries, selected, facet_fields)
        if quote_scope is not None:
            group = (displayed_cost(sheet) for sheet in full_records) if summary_only else records
            result["quotes"] = {sheet["code"]: scope_quote(sheet, quote_scope, details=not summary_only, catalog=catalog)
                                for sheet in group}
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
            records = [displayed_cost(row) for row in uow.repository.summaries(q=q, kind=kind, status=status, sort="code")]
        return column_filter_options(records, selected, fields)

    def get(self, record_id: str) -> dict:
        with self._uow(False) as uow:
            record = uow.repository.get(record_id)
            if record is None:
                raise CostingNotFound()
            peer = self._peer(uow.repository, record)
            return self._display(record, peer)

    @staticmethod
    def _display(record: dict, peer: dict | None) -> dict:
        result = displayed_cost(record)
        if peer:
            result.update(peer_code=peer["code"], peer_version=peer["version"],
                          peer_has_manual_price=any(peer.get(key) not in (None, "") for key in
                                                    ("approved_cost", "suggested_tax_price_override")))
            if any(row.get("pair_kind") in {"shared", "handed"} and row.get("mode") == "weight" and row.get("weight") is None
                   for row in peer["items"]):
                result["peer_missing_weight"] = True
        return result

    @staticmethod
    def _peer(repo: CostingRepository, record: dict) -> dict | None:
        pair = record.get("pair")
        if not pair:
            return None
        peer = repo.get(pair["peer_id"])
        if peer is None or peer.get("pair") != {"id": pair["id"], "peer_id": record["id"]}:
            raise CostingConflict("左右成本单关系不完整，请核对两张成本单。")
        return peer

    @staticmethod
    def _actor(actor: str) -> str:
        actor = text(actor, "actor")
        if not actor:
            raise CostingValidationError("写入成本必须记录操作人。", "actor")
        return actor

    @staticmethod
    def _new_record(data: Mapping[str, object], actor: str, source: str, catalog: CategoryCatalog | None = None) -> dict:
        record = calculate_cost(data)
        if source == "manual":
            raw_items = data.get("items", [])
            assert isinstance(raw_items, list)  # Validated by calculate_cost.
            assert catalog is not None
            apply_categories(record["items"], raw_items, catalog=catalog, kind=record["kind"])
        now = _timestamp()
        record.update(id=uuid4().hex, version=1, created_at=now, updated_at=now,
                      created_by=actor, updated_by=actor, source=source)
        for item in record["items"]:
            item["id"] = uuid4().hex
            if source == "manual":
                item.setdefault("material_attribute", DEFAULT_MATERIAL_ATTRIBUTE)
        return record

    def create(self, data: Mapping[str, object], *, actor: str, source: str = "manual") -> dict:
        actor = self._actor(actor)
        if source not in {"manual", "excel", "api", "copy"}:
            raise CostingValidationError("成本来源无效。", "source")
        create_pair = data.get("create_pair", False)
        if not isinstance(create_pair, bool):
            raise CostingValidationError("同时新建左右件的选项无效。")
        peer = None
        with self._uow(True) as uow:
            catalog = uow.repository.category_catalog() if source == "manual" else None
            record = self._new_record(data, actor, source, catalog)
            if create_pair:
                peer = self._mirror_header(record, actor, record["updated_at"])
                raw_items = data.get("items", [])
                assert isinstance(raw_items, list)  # Validated by _new_record.
                rows = [{**raw, "id": item["id"]} for raw, item in zip(raw_items, record["items"], strict=True)]
                establish_pair(record, peer, rows, mirror=True)
                uow.repository.insert(peer)
                uow.repository.add_revision(None, peer, actor=actor, action="create")
            uow.repository.insert(record)
            uow.repository.add_revision(None, record, actor=actor, action="create")
            uow.commit()
        return self._display(record, peer)

    @staticmethod
    def _mirror_header(record: dict, actor: str, now: str) -> dict:
        code = mirror_code(record["code"])
        if not code:
            raise CostingValidationError("型号须含唯一可识别的 LA/LB/LC 或 RA/RB/RC 才能镜像。", "code")
        return {**deepcopy(record), "id": uuid4().hex, "code": code, "name": mirror_item_name(record["name"]),
                "version": 1, "source": "copy",
                "created_at": now, "updated_at": now, "created_by": actor, "updated_by": actor}

    def _mirror_in_uow(self, repo: CostingRepository, before: dict, rows: list[dict] | None, actor: str) -> dict:
        now = _timestamp()
        record = {**deepcopy(before), "version": before["version"] + 1, "updated_by": actor, "updated_at": now}
        peer = self._mirror_header(before, actor, now)
        establish_pair(record, peer, rows, mirror=True)
        repo.category_catalog().validate_peer(peer)
        repo.insert(peer)
        repo.add_revision(None, peer, actor=actor, action="create")
        self._save_edit(repo, before, record, actor)
        return self._display(record, peer)

    @staticmethod
    def _edited(before: dict, data: Mapping[str, object], actor: str, now: str, catalog: CategoryCatalog) -> dict:
        record = _calculate_edit(before, data, catalog, preview=False)
        prior_items = {item["id"]: item for item in before["items"]}
        used_ids: set[str] = set()
        for item in record["items"]:
            item_id = item["id"]
            prior = prior_items.get(item_id)
            if prior is not None and item_id not in used_ids:
                item["source_info"] = prior.get("source_info", {})
                # Older editors omit columns introduced since their page was loaded.
                for field in ("product_code", "material_attribute"):
                    if field not in item and field in prior:
                        item[field] = prior[field]
                used_ids.add(item_id)
            else:
                if before.get("pair") and item_id:
                    raise CostingValidationError("配对成本单含有不属于本单或重复的明细编号。")
                item["id"] = uuid4().hex
                item["source_info"] = {}
                item.setdefault("material_attribute", DEFAULT_MATERIAL_ATTRIBUTE)
        record.update(id=before["id"], version=before["version"] + 1, created_at=before["created_at"],
                      updated_at=now, created_by=before["created_by"], updated_by=actor, source=before["source"])
        return record

    @staticmethod
    def _save_edit(repo: CostingRepository, before: dict, record: dict, actor: str) -> None:
        if not repo.update(record, expected_version=before["version"]):
            raise CostingConflict()
        repo.add_revision(before, record, actor=actor, action="update")

    @staticmethod
    def _selected_parts(repo: CostingRepository, before: dict, record: dict, raw_items: list) -> set[str]:
        """Validate picker intent in the same transaction as the two cost sheets."""
        selected: set[str] = set()
        parts: dict[str, dict] = {}
        linked = {row["id"] for row in before["items"] if row.get("peer_item_id")}
        for raw, item in zip(raw_items, record["items"], strict=True):
            if "selected_part_code" not in raw:
                continue
            code = text(raw["selected_part_code"], "selected_part_code", 120)
            if (not code or not before.get("pair") or item["id"] not in linked or raw.get("pair_kind") == "local"
                    or item["mode"] != "unit" or item.get("product_code") != code or item["part_code"] not in ("", code)):
                raise CostingValidationError("选件与配对明细不符，请重新选择零件。", "selected_part_code")
            if code not in parts:
                parts[code] = repo.selected_part(code) or {}
            part = parts[code]
            # A unit price can be overridden or filled in manually for an unquoted part.
            if (part.get("code"), part.get("name"), part.get("supplier")) != (code, item["name"], item["supplier"]):
                raise CostingConflict(f"零件 {code} 资料已变化，请重新选择零件并核对两侧。")
            selected.add(item["id"])
        return selected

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
            peer = self._peer(repo, before)
            if peer and (type(data.get("peer_version")) is not int or data["peer_version"] != peer["version"]):
                raise CostingConflict("另一侧成本单已变化或缺少版本。请保留当前输入并重新打开核对。")
            now = _timestamp()
            catalog = repo.category_catalog()
            record = self._edited(before, data, actor, now, catalog)
            raw_items = data.get("items", before["items"])
            assert isinstance(raw_items, list)  # Validated by _edited.
            selected = self._selected_parts(repo, before, record, raw_items)
            if peer:
                if record["code"] != before["code"] or record["kind"] != before["kind"]:
                    raise CostingValidationError("已配对的型号与产品类型不能单侧修改。")
                record["pair"] = before["pair"]
                peer_after = update_peer_rows(before, record, peer, raw_items, selected)
                catalog.validate_peer(peer_after, peer)
                peer_after.update(version=peer["version"] + 1, updated_at=now, updated_by=actor)
                self._save_edit(repo, peer, peer_after, actor)
                peer = peer_after
            self._save_edit(repo, before, record, actor)
            uow.commit()
        return self._display(record, peer)

    def revisions(self, record_id: str) -> list[dict]:
        with self._uow(False) as uow:
            if uow.repository.get(record_id) is None:
                raise CostingNotFound()
            return uow.repository.revisions(record_id)

    def preview_line_codes(self) -> dict:
        with self._uow(False) as uow:
            result, _updates = plan_line_codes(uow.repository)
            return result

    def apply_line_codes(self, digest: str, *, actor: str) -> dict:
        actor = self._actor(actor)
        if not isinstance(digest, str) or len(digest) != 64:
            raise CostingValidationError("请先预览本次整理结果。")
        with self._uow(True) as uow:
            result, updates = plan_line_codes(uow.repository)
            if not updates:
                return result
            if result["digest"] != digest:
                raise CostingConflict("成本资料已变化，请核对最新预览后重新应用。")
            for before, after in updates:
                version = before["version"]
                after.update(version=version + 1, updated_at=_timestamp(), updated_by=actor)
                if not uow.repository.update(after, expected_version=version):
                    raise CostingConflict("成本资料已变化，请重新预览。")
                uow.repository.add_revision(before, after, actor=actor, action="update")
            uow.commit()
        return result

    def references(self) -> dict:
        with self._uow(False) as uow:
            return uow.repository.references()

    def import_records(self, records: list[dict], *, actor: str, references: dict | None = None,
                       expected_references: str | None = None) -> dict:
        actor = self._actor(actor)
        if not isinstance(records, list) or not records or len(records) > 5000:
            raise CostingValidationError("一次导入需要 1 至 5000 张成本单。")
        prepared = [self._new_record(data, actor, "excel") for data in records]
        codes = [record["code"] for record in prepared]
        if len(set(codes)) != len(codes):
            raise CostingConflict("导入数据中存在重复型号，请先核对。")
        normalized_references = reference_snapshot(references) if references is not None else None
        with self._uow(True) as uow:
            existing = uow.repository.references()
            if expected_references is not None and reference_digest(existing) != expected_references:
                raise CostingConflict("成本参考资料已变更，请重新预览本次导入。")
            if normalized_references:
                uow.repository.save_references(reference_snapshot({**existing, **normalized_references}))
            for record in prepared:
                if uow.repository.find_code(record["code"]) is not None:
                    raise CostingConflict(f"型号 {record['code']} 已有成本单，本次导入未写入任何数据。")
                uow.repository.insert(record)
                uow.repository.add_revision(None, record, actor=actor, action="import")
            uow.commit()
        return {"imported": len(prepared), "records": prepared}
