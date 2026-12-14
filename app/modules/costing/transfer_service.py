"""Validated, non-overwriting transfer between authenticated cost workspaces."""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime
from graphlib import CycleError, TopologicalSorter
import hashlib
import hmac
from itertools import chain
import json
from pathlib import Path
import re

from .component_usage import component_origin, record_component_uses
from .cost_basis import component_group, manufacturing_cost
from .stamping_identity import stamping_price_issue
from .price_sources import dependencies
from .domain import (
    CostingConflict, CostingValidationError, calculate_cost,
    reference_snapshot, text,
)
from .transfer_repository import LEDGER_VERSION, CostingTransferRepository


MAX_TRANSFER_MIB = 128
MAX_TRANSFER_BYTES = MAX_TRANSFER_MIB * 1024 * 1024
MAX_RECORDS = 5000
MAX_REVISIONS = 100000
SNAPSHOT_FIELDS = {"format_version", "records", "revisions", "references", "digest"}
REVISION_FIELDS = {"id", "record_id", "version", "action", "actor", "created_at", "before", "after"}


def _encoded(value: object) -> bytes:
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False, separators=(",", ":")).encode("utf-8")
    except (TypeError, ValueError, UnicodeError, RecursionError) as exc:
        raise CostingValidationError("成本迁移包必须是有效的 JSON 资料。") from exc


def snapshot_digest(content: dict) -> str:
    """Content checksum, excluding the checksum itself and independent of row order."""
    digest = hashlib.sha256()
    digest.update(b'{"format_version":' + _encoded(content["format_version"]) + b',"records":[')
    # Same sorted JSON bytes as the original v1 format, keeping only one
    # record or revision's encoded bytes at a time even for a full workspace.
    for key in ("records", "revisions"):
        if key == "revisions":
            digest.update(b'],"references":' + _encoded(content["references"]) + b',"revisions":[')
        for index, row in enumerate(sorted(content[key], key=lambda row: row["id"])):
            if index:
                digest.update(b",")
            digest.update(_encoded(row))
    digest.update(b"]}")
    return digest.hexdigest()


def _bounded_content(snapshot: dict, limit_mib: int, detach: bool) -> dict:
    metadata = _encoded({**snapshot, "records": [], "revisions": []})
    size = len(metadata)
    limit = min(MAX_TRANSFER_BYTES, limit_mib * 1024 * 1024)
    if size > limit:
        raise CostingValidationError(f"成本迁移包不能超过 {limit_mib} MiB。")
    result = json.loads(metadata) if detach else snapshot
    for key, max_count in (("records", MAX_RECORDS), ("revisions", MAX_REVISIONS)):
        rows = snapshot[key]
        if not isinstance(rows, list) or len(rows) > max_count:
            raise CostingValidationError("成本迁移包的型号或修订数量无效。")
        size += max(0, len(rows) - 1)  # JSON array separators.
        for row in rows:
            encoded = _encoded(row)
            size += len(encoded)
            if size > limit:
                raise CostingValidationError(f"成本迁移包不能超过 {limit_mib} MiB。")
            if detach:
                result[key].append(json.loads(encoded))
    return result


def _positive_integer(value: object, label: str) -> int:
    if type(value) is not int or not 0 < value < 2 ** 63:
        raise CostingValidationError(f"{label}必须是有效正整数。")
    return value


def _identity(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{32}", value):
        raise CostingValidationError("成本单或明细的永久编号无效。")
    return value


def _timestamp(value: object) -> datetime:
    if not isinstance(value, str) or len(value) > 64:
        raise CostingValidationError("成本修订时间无效。")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise CostingValidationError("成本修订时间无效。") from exc
    if parsed.tzinfo is None:
        raise CostingValidationError("成本修订时间缺少时区。")
    return parsed


def check_category_groups(*snapshots: dict, local_groups: dict[str, str] | None = None) -> None:
    """A category can be renamed or retired, but its pricing group is permanent."""
    groups = dict(local_groups or {})
    for snapshot in snapshots:
        # Every before image equals the preceding after image in a validated history.
        history = (revision["after"] for revision in snapshot["revisions"])
        for record in chain(snapshot["records"], history):
            for item in record["items"]:
                if "category_id" not in item:
                    continue
                key, group = item["category_id"], item.get("category_group")
                if groups.setdefault(key, group) != group:
                    raise CostingValidationError(f"型号 {record['code']} 的自定义类别「{item['category']}」"
                                                 "与同一编号的报价归属不一致，请核对后再导入。")


def check_component_graph(records):
    """A set of independent updates can form a new cycle only after merging."""
    graph = {r["id"]: dependencies(r) for r in records}
    if any(child not in graph for children in graph.values() for child in children):
        raise CostingValidationError("成本单缺少引用的子单，不能导入。")
    try:
        TopologicalSorter(graph).prepare()
    except CycleError as exc:
        raise CostingValidationError("成本单存在循环引用，不能导入。") from exc


def component_lines(record):
    """Parked bindings also need the original child to be present when restored."""
    for line in record["items"]:
        source = line.get("cost_source")
        if source and source["kind"] == "component":
            yield line, source


def _check_component_history(revisions: list[dict]) -> None:
    # A rename or type change can leave an older, valid price in another sheet.
    # Verify the recorded identity against history without repricing that snapshot.
    identities = set()
    baseline = {}
    for revision in revisions:
        child = revision["after"]
        if component_group(child):
            origin = component_origin(child["kind"], child["id"])
            identities.add((child["id"], child["code"], origin))
        if child["source"] == "normalized" and child["version"] == 1:
            baseline[child["id"]] = child
    check_component_graph(baseline.values())
    prices = {}
    for revision in revisions:
        parent = revision["after"]
        initial = parent["source"] == "normalized" and parent["version"] == 1
        for line, source in component_lines(parent):
            key = source["id"]
            if (key, source["code"], source["origin"]) not in identities:
                raise CostingValidationError(f"型号 {parent['code']} 引用的子单编号、型号或类型与修订历史不符。")
            if initial:
                child = baseline.get(key)
                if (not child or not component_group(child) or child["code"] != source["code"]
                        or component_origin(child["kind"], key) != source["origin"] or line["mode"] != "unit"):
                    raise CostingValidationError(f"型号 {parent['code']} 的首次整理记录须按件引用同批子单。")
                if key not in prices:
                    prices[key] = manufacturing_cost(child)
                if prices[key] is None or line["unit_price"] != prices[key]:
                    raise CostingValidationError(f"型号 {parent['code']} 引用单价与子单 {child['code']} 的首版制造成本不一致。")


def _validate_record(record: object) -> dict:
    if not isinstance(record, dict):
        raise CostingValidationError("迁移成本单格式无效。")
    required = {"id", "version", "created_at", "updated_at", "created_by", "updated_by", "source", "status",
                "code", "kind", "name", "brand", "models", "remark", "items", "source_info", "issues",
                "approved_cost", "scrap_credit", "theoretical_scrap", "known_subtotal", "calculated_cost", "effective_cost", "net_cost"}
    if not required.issubset(record):
        raise CostingValidationError("成本记录字段不完整。")
    _identity(record.get("id"))
    _positive_integer(record.get("version"), "成本版本")
    if _timestamp(record.get("updated_at")) < _timestamp(record.get("created_at")):
        raise CostingValidationError("成本修改时间早于创建时间。")
    for field in ("created_by", "updated_by"):
        if not text(record.get(field), field):
            raise CostingValidationError("成本记录缺少原操作人。")
    if (not isinstance(record["source"], str) or record["source"] not in {"manual", "normalized", "api", "copy"}
            or not isinstance(record["status"], str) or record["status"] not in {"ready", "draft"}):
        raise CostingValidationError("成本记录的来源或状态无效。")
    if not isinstance(record["issues"], list) or any(not isinstance(issue, str) for issue in record["issues"]):
        raise CostingValidationError("成本核对提示格式无效。")
    # Canonical v8 rows and derived amounts must reproduce exactly. Never execute
    # a historical formula or resolve a saved price against the receiver's live catalog.
    if record["source_info"] != {}:
        raise CostingValidationError("成本单含非规范来源资料。")
    calculated = calculate_cost(record)
    seen = set()
    for row in calculated["items"]:
        key = _identity(row["id"])
        if key in seen:
            raise CostingValidationError("同一成本单的明细编号重复。")
        seen.add(key)
        if issue := stamping_price_issue(row):
            raise CostingValidationError(issue)
        if set(row["source_info"]) - {"component_use"}:
            raise CostingValidationError("明细含非规范来源资料。")
    record_component_uses(calculated, [{} for _ in calculated["items"]])
    metadata = ("id", "version", "created_at", "updated_at", "created_by", "updated_by", "source")
    canonical = {**calculated, **{k: record[k] for k in metadata}}
    if _encoded(record) != _encoded(canonical):
        raise CostingValidationError("成本快照与规范明细、来源或复算金额不一致。")
    return record


def _validated_snapshot(snapshot: object, *, allow_empty: bool = False, detach: bool = True) -> dict:
    if not isinstance(snapshot, dict) or set(snapshot) != SNAPSHOT_FIELDS:
        raise CostingValidationError("成本迁移包字段不完整或含有未知字段。")
    version = snapshot["format_version"]
    if type(version) is not int or version != LEDGER_VERSION:
        raise CostingValidationError("成本包版本无效，仅支持新版规范成本包，请先整理旧资料。")
    # The standalone transfer owns a detached input; business sync already owns
    # the parsed archive tree. Neither path mutates the supplied snapshot.
    content = _bounded_content(snapshot, MAX_TRANSFER_MIB, detach)
    records, revisions = content["records"], content["revisions"]
    minimum = 0 if allow_empty else 1
    if not isinstance(records, list) or not minimum <= len(records) <= MAX_RECORDS:
        raise CostingValidationError("成本迁移包需要包含 1 至 5000 个型号。")
    if not isinstance(revisions, list) or not minimum <= len(revisions) <= MAX_REVISIONS:
        raise CostingValidationError("成本迁移包的修订数量无效。")
    if content["references"] is not None:
        refs = reference_snapshot(content["references"])
        if set(refs) - {"cartons", "rates"}:
            raise CostingValidationError("新成本参考资料仅接收纸箱和费率。")
        for key in ("cartons", "rates"):
            if key in content["references"]:
                options = content["references"][key]
                if not isinstance(options, list) or any(not isinstance(option, dict) for option in options):
                    raise CostingValidationError("成本参考候选资料必须是对象数组。")
    record_map = {}
    codes = set()
    item_owners = {}
    for row in records:
        record = _validate_record(row)
        if record["id"] in record_map or record["code"].casefold() in codes:
            raise CostingValidationError("成本迁移包存在重复型号或编号。")
        record_map[record["id"]] = record
        codes.add(record["code"].casefold())
    histories = defaultdict(list)
    revision_ids = set()
    for revision in revisions:
        if not isinstance(revision, dict) or set(revision) != REVISION_FIELDS:
            raise CostingValidationError("成本修订字段无效。")
        revision_id = _positive_integer(revision["id"], "修订编号")
        record_id = _identity(revision["record_id"])
        if revision_id in revision_ids or record_id not in record_map:
            raise CostingValidationError("成本修订存在重复编号或无对应成本单。")
        revision_ids.add(revision_id)
        _positive_integer(revision["version"], "修订版本")
        after = _validate_record(revision["after"])
        for item in after["items"]:
            if item_owners.setdefault(item["id"], record_id) != record_id:
                raise CostingValidationError("不同成本单共用了同一明细编号。")
        if (after["id"] != record_id or after["version"] != revision["version"]
                or after["updated_at"] != revision["created_at"] or after["updated_by"] != revision["actor"]):
            raise CostingValidationError("成本修订与其记录快照不一致。")
        histories[record_id].append(revision)
    check_component_graph(records)
    for record_id, record in record_map.items():
        history = sorted(histories[record_id], key=lambda row: row["version"])
        if len(history) != record["version"]:
            raise CostingValidationError("成本修订历史不完整。")
        previous = None
        origin = history[0]["after"]
        for version, revision in enumerate(history, 1):
            if revision["version"] != version or _encoded(revision["before"]) != _encoded(previous):
                raise CostingValidationError("成本修订顺序或前后快照不一致。")
            after = revision["after"]
            if any(after[key] != origin[key] for key in ("created_at", "created_by", "source")):
                raise CostingValidationError("成本修订改变了原始创建信息。")
            if previous is not None and _timestamp(after["updated_at"]) < _timestamp(previous["updated_at"]):
                raise CostingValidationError("成本修订时间顺序不一致。")
            initial_action = "import" if origin["source"] == "normalized" else "create"
            if revision["action"] != (initial_action if version == 1 else "update"):
                raise CostingValidationError("成本修订操作无效。")
            previous = revision["after"]
        if _encoded(previous) != _encoded(record):
            raise CostingValidationError("成本单与最后一版修订不一致。")
    _check_component_history(revisions)
    check_category_groups(content)
    digest = content["digest"]
    if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest) or not hmac.compare_digest(digest, snapshot_digest(content)):
        raise CostingValidationError("成本迁移包校验失败，资料可能已被修改。")
    return {**content, "records": sorted(records, key=lambda row: row["id"]),
            "revisions": sorted(revisions, key=lambda row: row["id"])}


class CostingTransferService:
    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)

    def export_snapshot(self) -> dict:
        with CostingTransferRepository(self.db_path) as repository:
            content = repository.read_content()
        return _validated_snapshot({**content, "digest": snapshot_digest(content)}, detach=False)

    @staticmethod
    def _status(snapshot: dict, repository: CostingTransferRepository) -> dict:
        target = repository.read_content()
        check_category_groups(target, snapshot, local_groups=repository.category_groups())
        already = snapshot["digest"] == snapshot_digest(target)
        empty = not target["records"] and not target["revisions"] and target["references"] is None
        if not empty and not already:
            raise CostingConflict("正式成本资料已存在且与迁移包不完全一致，不能覆盖或部分合并。")
        return {"digest": snapshot["digest"], "records": len(snapshot["records"]),
                "revisions": len(snapshot["revisions"]), "items": sum(len(row["items"]) for row in snapshot["records"]),
                "totals": [dict(code=row["code"], net_cost=row["net_cost"], manufacturing_cost=manufacturing_cost(row),
                                minimum_tax_price=row["minimum_tax_price"])
                           for row in sorted(snapshot["records"], key=lambda r: r["code"])],
                "already_imported": already, "can_apply": True}

    def preview(self, snapshot: object) -> dict:
        prepared = _validated_snapshot(snapshot)
        with CostingTransferRepository(self.db_path) as repository:
            return self._status(prepared, repository)

    def apply(self, snapshot: object, *, actor: str, expected_digest: str) -> dict:
        actor = text(actor, "actor")
        if not actor:
            raise CostingValidationError("迁入成本资料必须记录当前操作人。")
        prepared = _validated_snapshot(snapshot)
        if (not isinstance(expected_digest, str) or not re.fullmatch(r"[0-9a-f]{64}", expected_digest)
                or not hmac.compare_digest(prepared["digest"], expected_digest)):
            raise CostingConflict("成本迁移包已变更，请重新预览核对。")
        with CostingTransferRepository(self.db_path, write=True) as repository:
            result = self._status(prepared, repository)
            if result["already_imported"]:
                return result
            repository.restore(prepared)
            repository.audit(actor=actor, digest=prepared["digest"], records=result["records"], revisions=result["revisions"])
            repository.commit()
            return result
