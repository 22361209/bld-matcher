"""Exchange costing records inside a caller-owned business-sync transaction."""
from __future__ import annotations

from collections import defaultdict
import hashlib
from itertools import chain
import sqlite3

from app.platform.stamping_references import current_stamping_source_ids as current_stamping_source_ids

from .domain import CostingValidationError
from .transfer_rows import histories
from .repository import SQLiteCostingRepository
from .transfer_repository import read_category_groups, read_content
from .transfer_service import (
    RevisionSources, _encoded, _validated_snapshot, check_category_groups, check_component_graph, snapshot_digest,
)


class _ValidatedSnapshot(dict):
    """Reuse expensive history validation for the same request-owned archive tree."""

    def __init__(self, snapshot: object) -> None:
        self.revision_sources: RevisionSources = {}
        content = _validated_snapshot(snapshot, allow_empty=True, detach=False, revision_sources=self.revision_sources)
        super().__init__(content)
        self.verified_digest = content["digest"]


def validate_costing(snapshot: object) -> _ValidatedSnapshot:
    return _ValidatedSnapshot(snapshot)


def export_costing(connection: sqlite3.Connection) -> dict:
    content = read_content(connection)
    return validate_costing({**content, "digest": snapshot_digest(content)})


def costing_state(connection: sqlite3.Connection) -> str:
    """Include even history-only changes in the outer package's stale-preview token."""
    state = hashlib.sha256()
    for query in ("SELECT * FROM costing_records ORDER BY id",
                  "SELECT * FROM costing_revisions ORDER BY id",
                  "SELECT id, group_key FROM costing_line_categories ORDER BY id",
                  "SELECT * FROM costing_reference_data ORDER BY name"):
        state.update(query.encode("ascii"))
        for row in connection.execute(query):
            encoded = _encoded(tuple(row))
            state.update(len(encoded).to_bytes(8, "big"))
            state.update(encoded)
    return state.hexdigest()


def _history_status(record: dict, local: dict | None, incoming_history: list, local_history: list) -> tuple[str, str, int]:
    """Return the merge decision and the last identical version before any fork."""
    if local is None:
        return "new", "", 0
    if (len(local_history) != local["version"] or not local_history
            or _encoded(local_history[-1]["after"]) != _encoded(local)):
        raise CostingValidationError(f"本机型号 {local['code']} 与修改历史不一致，请核对后再同步。")
    # Revision IDs are SQLite row numbers allocated independently on each device.
    # Compare every common version including actor, action, source and exact amounts.
    for shared, (incoming, current) in enumerate(zip(incoming_history, local_history)):
        if _encoded({k: v for k, v in incoming.items() if k != "id"}) != _encoded({k: v for k, v in current.items() if k != "id"}):
            return "conflict", "两端的修改历史存在分歧，已保留本机成本单。", shared
    if record["version"] < local["version"]:
        return "stale", "", record["version"]
    if record["version"] > local["version"]:
        return "updated", "", local["version"]
    return "unchanged", "", local["version"]


def _plan(connection: sqlite3.Connection, snapshot: dict):
    if not isinstance(snapshot, _ValidatedSnapshot):
        snapshot = validate_costing(snapshot)
    elif snapshot.get("digest") != snapshot.verified_digest or snapshot_digest(snapshot) != snapshot.verified_digest:
        raise CostingValidationError("已核对的成本数据包发生变化，请重新上传。")
    target = read_content(connection)
    check_category_groups(target, snapshot, local_groups=read_category_groups(connection))
    local_records = target["records"]
    indexes, codes = {}, {}
    for index, row in enumerate(local_records):
        indexes[row["id"]] = index
        codes[row["code"].casefold()] = index
    owners = {item["id"]: revision["record_id"] for revision in target["revisions"] for item in revision["after"]["items"]}
    local_history = histories(target["revisions"])
    incoming_history = histories(snapshot["revisions"])
    counts = dict(new=0, updated=0, unchanged=0, conflict=0, stale=0, ignored_inactive=0)
    rows, conflicts, writes = [], [], []

    def describe(status, key, label, reason="", *, local_time="", incoming_time=""):
        counts[status] += 1
        row = {"status": status, "key": key, "label": label, "local_updated_at": local_time,
               "incoming_updated_at": incoming_time}
        if status == "conflict":
            conflicts.append({**row, "selectable": key == "references", "reason": reason, "fields": [], "all_fields": []})
        elif status in {"new", "updated"}:
            rows.append(row)

    decisions = {}
    shared_versions = {}
    parents = defaultdict(set)
    for record in snapshot["records"]:
        key = record["id"]
        local = local_records[indexes[key]] if key in indexes else None
        revisions = incoming_history[key]
        status, reason, shared_versions[key] = _history_status(record, local, revisions, local_history.get(key, []))
        if status in {"new", "updated"}:
            other = codes.get(record["code"].casefold())
            if other is not None and other != indexes.get(key):
                local = local_records[other]
                status, reason = "conflict", "本机已有相同型号的另一张成本单。"
            elif any(owners.get(item["id"], key) != key for revision in revisions for item in revision["after"]["items"]):
                status, reason = "conflict", "明细编号已用于本机另一张成本单的现有或历史明细。"
        decisions[key] = (status, reason, {k: local[k] for k in ("version", "updated_at")} if local else None)
        if status in {"new", "updated"}:
            for revision in revisions[local["version"] if local else 0:]:
                # A projected descendant can change even when the intervening
                # sheet has no new revision. Reuse the actual pricing dependencies.
                for child_id, version in snapshot.revision_sources.get(revision["id"], ()):
                    parents[child_id].add((key, version))

    # A skipped child must not leave an orphan, even in an intermediate revision.
    # Propagate only through pending references. Independent sheets can still merge.
    blocked = [key for key, (status, _, _) in decisions.items() if status == "conflict"]
    while blocked:
        child = blocked.pop()
        for key, version in parents.get(child, ()):
            # A later conflict cannot invalidate a price already verified on both devices.
            if version is not None and version <= shared_versions[child]:
                continue
            status, _, local = decisions[key]
            if status != "conflict":
                decisions[key] = ("conflict", "引用的子单存在同步冲突，相关成本单暂不写入。", local)
                blocked.append(key)

    for record in snapshot["records"]:
        key = record["id"]
        status, reason, local = decisions[key]
        describe(status, key, record["code"], reason, local_time=local["updated_at"] if local else "",
                 incoming_time=record["updated_at"])
        if status in {"new", "updated"}:
            prior_version = local["version"] if local else 0
            writes.append((prior_version, incoming_history[key][prior_version:]))

    # A first adoption is indivisible. A code/identity collision must not import
    # a subset which could never be re-exported as a verified ledger.
    if any(prior == 0 and group[0]["after"]["source"] == "migrated" for prior, group in writes):
        if any(group[0]["after"]["source"] == "migrated" and decisions[key][0] == "conflict"
               for key, group in incoming_history.items()):
            raise CostingValidationError("迁入首版含冲突，不能只写入部分型号。")
    if writes:
        check_component_graph(chain(local_records, (group[-1]["after"] for _, group in writes)))
    refs = snapshot["references"]
    reference_status = None
    if refs is not None:
        if target["references"] is None:
            reference_status = "new"
        elif _encoded(target["references"]) == _encoded(refs):
            reference_status = "unchanged"
        else:
            reference_status = "conflict"
        describe(reference_status, "references", "成本参考资料", "两端的成本参考资料不同，可选择采用包内参考资料。")
    for section in (rows, conflicts):
        section.sort(key=lambda row: row["label"])
    summary = {"label": "成本核算", "counts": counts, "rows": rows, "conflicts": conflicts,
               "records": len(snapshot["records"]), "items": sum(len(r["items"]) for r in snapshot["records"]),
               "revisions": len(snapshot["revisions"]), "has_references": refs is not None}
    return summary, writes, reference_status


def preview_costing(connection: sqlite3.Connection, snapshot: dict) -> dict:
    summary, _, _ = _plan(connection, snapshot)
    return summary


def apply_costing(connection: sqlite3.Connection, snapshot: dict, selected_conflicts: set[str]) -> dict:
    """Only append to a shared history; the caller controls commit, rollback, backup, and audit."""
    if not connection.in_transaction:
        raise RuntimeError("成本同步需要在业务数据同步事务内执行。")
    summary, writes, reference_status = _plan(connection, snapshot)
    allowed = {"references"} if reference_status == "conflict" else set()
    if not selected_conflicts.issubset(allowed):
        raise CostingValidationError("成本冲突选择无效，请重新预览。")
    repository = SQLiteCostingRepository(connection)
    for prior_version, revisions in writes:
        record = revisions[-1]["after"]
        if prior_version == 0:
            repository.insert(record)
        elif not repository.update(record, expected_version=prior_version):
            raise CostingValidationError("成本单在预览后已改变，请重新预览。")
        for revision in revisions:
            repository.add_revision(revision["before"], revision["after"], actor=revision["actor"], action=revision["action"])
    counts = summary["counts"]
    if reference_status == "new" or selected_conflicts:
        repository.save_references(snapshot["references"])
        if selected_conflicts:
            counts["conflict"] -= 1
            counts["updated"] += 1
    return counts
