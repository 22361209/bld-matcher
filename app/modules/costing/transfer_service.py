"""Validated, non-overwriting transfer between authenticated cost workspaces."""
from __future__ import annotations

from datetime import datetime
from graphlib import CycleError, TopologicalSorter
import hashlib
import hmac
from itertools import chain
import json
from pathlib import Path
import re

from .component_usage import component_origin
from .ledger_history import detail_snapshot, replay_snapshot
from .intake import adopt, check_revision, fingerprint, original_input, verify_batch
from .pricing_completeness import pricing_blocked
from .cost_basis import component_group, manufacturing_cost
from .component_prices import check_component_prices
from .stamping_identity import stamping_price_issue
from .price_sources import dependencies
from .domain import (
    CostingConflict, CostingValidationError,
    displayed_cost, reference_snapshot, text,
)
from .transfer_codec import RebuiltLedger, encoded as _encoded, transfer_chunks
from .transfer_rows import DiskRows, RowBuffer, by_id, histories
from .transfer_repository import LEDGER_VERSION, CostingTransferRepository


SNAPSHOT_FIELDS = {"format_version", "records", "revisions", "references", "digest"}
REVISION_FIELDS = {"id", "record_id", "version", "action", "actor", "created_at", "before", "after"}
RevisionSources = dict[int, set[tuple[str, int | None]]]


def snapshot_digest(content: dict) -> str:
    """Content checksum, excluding the checksum itself and independent of row order."""
    digest = hashlib.sha256()
    digest.update(b'{"format_version":' + _encoded(content["format_version"]) + b',"records":[')
    # Same sorted JSON bytes as the original v1 format, keeping only one
    # record or revision's encoded bytes at a time even for a full workspace.
    for key in ("records", "revisions"):
        if key == "revisions":
            digest.update(b'],"references":' + _encoded(content["references"]) + b',"revisions":[')
        for index, row in enumerate(by_id(content[key])):
            if index:
                digest.update(b",")
            digest.update(_encoded(row))
    digest.update(b"]}")
    return digest.hexdigest()


def _content(snapshot: dict, detach: bool) -> dict:
    result = json.loads(_encoded({**snapshot, "records": [], "revisions": []})) if detach else snapshot
    for key in ("records", "revisions"):
        rows = snapshot[key]
        if not isinstance(rows, (list, DiskRows)):
            raise CostingValidationError("成本迁移包的型号或修订格式无效。")
        if detach:
            result[key] = rows if isinstance(rows, DiskRows) else [json.loads(_encoded(row)) for row in rows]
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
    _check_graph(graph)


def _check_graph(graph):
    if any(child not in graph for children in graph.values() for child in children):
        raise CostingValidationError("成本单缺少引用的子单，不能导入。")
    try:
        TopologicalSorter(graph).prepare()
    except CycleError as exc:
        raise CostingValidationError("成本单存在循环引用，不能导入。") from exc


def _validate_record(record: object, *, historical: bool = False) -> dict:
    if not isinstance(record, dict):
        raise CostingValidationError("迁移成本单格式无效。")
    required = {"id", "version", "created_at", "updated_at", "created_by", "updated_by", "source", "status",
                "code", "kind", "name", "brand", "models", "remark", "items", "source_info", "issues",
                "scrap_credit", "theoretical_scrap", "known_subtotal", "calculated_cost", "effective_cost", "net_cost"}
    if not required.issubset(record):
        raise CostingValidationError("成本记录字段不完整。")
    _identity(record.get("id"))
    _positive_integer(record.get("version"), "成本版本")
    if _timestamp(record.get("updated_at")) < _timestamp(record.get("created_at")):
        raise CostingValidationError("成本修改时间早于创建时间。")
    for field in ("created_by", "updated_by"):
        if not text(record.get(field), field):
            raise CostingValidationError("成本记录缺少原操作人。")
    if (not isinstance(record["source"], str) or record["source"] not in {"manual", "normalized", "api", "copy", "migrated"}
            or not isinstance(record["status"], str) or record["status"] not in {"ready", "draft"}):
        raise CostingValidationError("成本记录的来源或状态无效。")
    if not isinstance(record["issues"], list) or any(not isinstance(issue, str) for issue in record["issues"]):
        raise CostingValidationError("成本核对提示格式无效。")
    if not historical and record.get("approved_cost") is not None:
        raise CostingValidationError("现行成本单只能按明细计价，请在来源端升级后重新导出。")
    # Reproduce each version from saved snapshots, never today's catalog.
    if not isinstance(record["source_info"], dict) or set(record["source_info"]) - {"projections"}:
        raise CostingValidationError("成本单含非规范来源资料。")
    calculated = replay_snapshot(record)
    seen = set()
    for row in calculated["items"]:
        key = _identity(row["id"])
        if key in seen:
            raise CostingValidationError("同一成本单的明细编号重复。")
        seen.add(key)
        if issue := stamping_price_issue(row):
            raise CostingValidationError(issue)
        if "component_price" in row["source_info"] and (
                (row.get("cost_source") or {}).get("kind") != "component" or row.get("unit_price") is None):
            raise CostingValidationError("明细含不适用的子单取价版本。")
        if set(row["source_info"]) - {"component_use", "component_price"}:
            raise CostingValidationError("明细含非规范来源资料。")
    if _encoded(record) != _encoded(calculated):
        raise CostingValidationError("成本快照与规范明细、来源或复算金额不一致。")
    return record


def _adopt_batch(content):
    """Only a complete, authenticated upload of first revisions may enter this path."""
    records, revisions = content["records"], content["revisions"]
    if content["references"] is not None or len(records) != len(revisions):
        raise CostingValidationError("接入首版不能附带参考资料或旧修订。")
    originals = {}
    for row in records:
        if not isinstance(row, dict) or "migration" not in row:
            raise CostingValidationError("请使用未更改的完整接入首版。")
        originals[_identity(row.get("id"))] = fingerprint(row)
    if len(originals) != len(records):
        raise CostingValidationError("接入首版含重复编号。")
    verify_batch(list(originals.values()))
    buffer = RowBuffer(revisions=True)
    for revision in revisions:
        if (not isinstance(revision, dict) or set(revision) != REVISION_FIELDS or revision["before"] is not None
                or type(revision["version"]) is not int or revision["version"] != 1
                or not isinstance(revision["record_id"], str)
                or originals.pop(revision["record_id"], None) != fingerprint(revision["after"])):
            raise CostingValidationError("接入首版修订与原始资料不一致。")
        _positive_integer(revision["id"], "修订编号")
        converted = {**revision, "after": adopt(revision["after"], detail_snapshot)}
        buffer.append(converted, len(_encoded(converted)))
    if content["digest"] != snapshot_digest(content):
        raise CostingValidationError("接入首版校验失败。")
    revisions = buffer.finish()
    records = revisions.current() if isinstance(revisions, DiskRows) else [r["after"] for r in revisions]
    prepared = {**content, "records": records, "revisions": revisions}
    return {**prepared, "digest": snapshot_digest(prepared)}


def _validated_snapshot(snapshot: object, *, allow_empty: bool = False, detach: bool = True,
                        revision_sources: RevisionSources | None = None, intake: bool = False) -> dict:
    if not isinstance(snapshot, dict) or set(snapshot) != SNAPSHOT_FIELDS:
        raise CostingValidationError("成本迁移包字段不完整或含有未知字段。")
    version = snapshot["format_version"]
    if type(version) is not int or version != LEDGER_VERSION:
        raise CostingValidationError("成本包版本无效，仅支持新版规范成本包，请先整理旧资料。")
    # The standalone transfer owns a detached input; business sync already owns
    # the parsed archive tree. Neither path mutates the supplied snapshot.
    content = _content(snapshot, detach and not isinstance(snapshot, RebuiltLedger))
    if intake and any(isinstance(row, dict) and "migration" in row for row in content["records"]):
        content = _adopt_batch(content)
    records, revisions = content["records"], content["revisions"]
    minimum = 0 if allow_empty else 1
    if len(records) < minimum:
        raise CostingValidationError("成本迁移包至少需要包含一个型号。")
    if len(revisions) < minimum:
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
    record_ids = set()
    codes = set()
    item_owners = {}
    for row in records:
        record = _validate_record(row)
        if record["id"] in record_ids or record["code"].casefold() in codes:
            raise CostingValidationError("成本迁移包存在重复型号或编号。")
        record_ids.add(record["id"])
        codes.add(record["code"].casefold())
    identities = set()
    baseline = {}
    migrated = []
    revision_ids = set()
    for revision in revisions:
        if not isinstance(revision, dict) or set(revision) != REVISION_FIELDS:
            raise CostingValidationError("成本修订字段无效。")
        revision_id = _positive_integer(revision["id"], "修订编号")
        record_id = _identity(revision["record_id"])
        if revision_id in revision_ids or record_id not in record_ids:
            raise CostingValidationError("成本修订存在重复编号或无对应成本单。")
        revision_ids.add(revision_id)
        _positive_integer(revision["version"], "修订版本")
        after = _validate_record(revision["after"], historical=True)
        for item in after["items"]:
            if item_owners.setdefault(item["id"], record_id) != record_id:
                raise CostingValidationError("不同成本单共用了同一明细编号。")
        if (after["id"] != record_id or after["version"] != revision["version"]
                or after["updated_at"] != revision["created_at"] or after["updated_by"] != revision["actor"]):
            raise CostingValidationError("成本修订与其记录快照不一致。")
        if "intake" in after and after["version"] == 1:
            migrated.append(fingerprint(original_input(after)))
        if component_group(after) and not pricing_blocked(after):
            identities.add((record_id, after["code"], component_origin(after["kind"], record_id)))
        if after["source"] in {"normalized", "migrated"} and after["version"] == 1:
            baseline[record_id] = dependencies(after)
    migration_identity = verify_batch(migrated)
    check_component_graph(records)
    grouped = histories(revisions)
    for record in records:
        history = grouped.get(record["id"], [])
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
            check_revision(previous, after, migration_identity)
            initial_action = "import" if origin["source"] in {"normalized", "migrated"} else "create"
            if revision["action"] != (initial_action if version == 1 else "update"):
                raise CostingValidationError("成本修订操作无效。")
            previous = revision["after"]
        if _encoded(previous) != _encoded(record):
            raise CostingValidationError("成本单与最后一版修订不一致。")
    _check_graph(baseline)
    for revision in revisions:
        dependencies_used = check_component_prices(revision["after"], grouped, identities)
        if revision_sources is not None and dependencies_used:
            revision_sources[revision["id"]] = dependencies_used
    check_category_groups(content)
    digest = content["digest"]
    if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest) or not hmac.compare_digest(digest, snapshot_digest(content)):
        raise CostingValidationError("成本迁移包校验失败，资料可能已被修改。")
    # Check the same per-row framing on output before a response can start.
    for _ in transfer_chunks(content):
        pass
    return {**content, "records": by_id(records), "revisions": by_id(revisions)}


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
        return CostingTransferService.summary(snapshot, already)

    @staticmethod
    def summary(snapshot: dict, already: bool = False) -> dict:
        totals = [dict(code=row["code"], net_cost=row["net_cost"], manufacturing_cost=manufacturing_cost(row),
                       minimum_tax_price=displayed_cost(row)["minimum_tax_price"]) for row in snapshot["records"]]
        return {"digest": snapshot["digest"], "records": len(snapshot["records"]),
                "incomplete_count": sum(row["minimum_tax_price"] is None for row in totals),
                "revisions": len(snapshot["revisions"]), "items": sum(len(row["items"]) for row in snapshot["records"]),
                "totals": sorted(totals, key=lambda row: str(row["code"])),
                "already_imported": already, "can_apply": True}

    def preview(self, snapshot: object) -> dict:
        prepared = _validated_snapshot(snapshot, intake=True)
        with CostingTransferRepository(self.db_path) as repository:
            return self._status(prepared, repository)

    def apply(self, snapshot: object, *, actor: str, expected_digest: str) -> dict:
        actor = text(actor, "actor")
        if not actor:
            raise CostingValidationError("迁入成本资料必须记录当前操作人。")
        prepared = _validated_snapshot(snapshot, intake=True)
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
