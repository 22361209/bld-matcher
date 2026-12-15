"""One-time local cutover. Only an offline, verified backup can authorize a replacement."""
from __future__ import annotations

import base64
import hashlib
import json
import os
from pathlib import Path
import re
import time

from .cutover_store import check_layout, protected_state, replace_rows

from .transfer_codec import encoded, read_transfer
from .transfer_repository import CostingTransferRepository, has_local_cutover
from .transfer_service import CostingTransferService, _validated_snapshot, check_category_groups, snapshot_digest
from .values import CostingConflict


_ENV = "BLD_LOCAL_LEDGER_PERMIT"
_TTL = 900
_VERSION = Path("/app/.deployment-version")
_DATABASE = Path("/app/data/products.sqlite3")


def local_deployment() -> bool:
    return bool(os.environ.get(_ENV))


def requires_current_version(connection) -> bool:
    """Guard in-flight clients during cutover and on every subsequent deployment."""
    return local_deployment() or has_local_cutover(connection)


def requires_current_editor(path: Path) -> bool:
    with CostingTransferRepository(path) as repo:
        return requires_current_version(repo.connection)


def _require(ok, message="本机成本切换校验失败，已停止。"):
    if not ok:
        raise CostingConflict(message)


def check_source(source: Path, sha256: str) -> dict:
    """The host verifies the raw bytes and independent private manifest before downtime."""
    _require(source.is_absolute() and source.resolve(strict=True) == source and source.is_file())
    with source.open("rb") as stream:
        _require(hashlib.file_digest(stream, "sha256").hexdigest() == sha256, "指定接入文件与已验文件不同。")
        stream.seek(0)
        raw = read_transfer(stream)
    _require(raw["references"] is None and raw["records"]
             and all("migration" in row for row in raw["records"]))
    return _validated_snapshot(raw, intake=True)


def _before(repo, prepared):
    check_layout(repo.connection)
    _require(not repo.cutover_done(), "本机账本已切换，不允许再次替换。")
    old = repo.read_content()
    check_category_groups(old, prepared, local_groups=repo.category_groups())
    _require(old["records"] and old["revisions"] and old["references"] is None)
    return dict(old=snapshot_digest(old), protected=protected_state(repo.connection),
                old_records=len(old["records"]), old_revisions=len(old["revisions"]))


def _replace(repo, prepared, baseline, actor):
    result = _summary(prepared, baseline)
    replace_rows(repo, prepared)
    _require(snapshot_digest(repo.read_content()) == prepared["digest"], "新账本复读不一致，已回滚。")
    repo.audit_cutover(actor, result)
    _require(repo.cutover_done() and protected_state(repo.connection) == baseline["protected"],
             "其他资料核对不一致，已回滚。")
    return result


def issue(db_path: Path, source: Path, sha256: str, version: str, backup: Path) -> str:
    """Rehearse and roll back against the verified restore directory, never the live DB."""
    _require(db_path.resolve(strict=True) == db_path and db_path.stat().st_nlink == 1
             and db_path.parents[1].name == "restored" and db_path.parents[2].name.startswith("bld-restore-")
             and db_path.parts[-2:] == ("data", "products.sqlite3") and re.fullmatch("[0-9a-f]{7}", version))
    manifest = (backup / "manifest.json").read_bytes()
    _require(json.loads(manifest)["status"] == "complete" and not (backup / "INCOMPLETE.json").exists())
    prepared = check_source(source, sha256)
    with CostingTransferRepository(db_path, write=True) as repo:
        baseline = _before(repo, prepared)
        _require(baseline["old"] != prepared["digest"])
        _replace(repo, prepared, baseline, "备份演练")
        # No commit. Re-open to verify the original ledger survived rollback.
    with CostingTransferRepository(db_path) as repo:
        _require(_before(repo, prepared) == baseline)
    payload = dict(baseline=baseline, source=sha256, target=prepared["digest"], version=version,
                   backup=hashlib.sha256(manifest).hexdigest(), expires=int(time.time()) + _TTL)
    return base64.urlsafe_b64encode(encoded(payload)).decode("ascii")


def _runtime_matches(path: Path, version: str) -> bool:
    return (path == _DATABASE and path.resolve(strict=True) == path and path.stat().st_nlink == 1
            and os.getenv("BLD_COST_MIGRATION_REQUIRED") == "1"
            and os.getenv("BLD_COST_MIGRATION_MANIFEST") == "/app/data/costing-migration-manifest.json"
            and _VERSION.read_text().strip() == version)


def _grant(path: Path):
    value = os.getenv(_ENV, "")
    _require(value, "本次更新没有本机账本切换授权。")
    grant = json.loads(base64.urlsafe_b64decode(value))
    _require(_runtime_matches(path, grant["version"]))
    _require(0 < grant["expires"] - time.time() <= _TTL, "本机切换授权已过期。")
    return grant


def pending(path: Path) -> bool:
    # Keep old records inaccessible to the new editor until the atomic change is visible.
    if not os.environ.get(_ENV):
        return False
    with CostingTransferRepository(path) as repo:
        return not repo.cutover_done()


def report(path: Path) -> dict | None:
    if not local_deployment():
        return None
    try:
        grant = _grant(path)
    except CostingConflict:
        return None
    with CostingTransferRepository(path) as repo:
        if not repo.cutover_done():
            return {"available": True}
        content = repo.read_content()
        same = snapshot_digest(content) == grant["target"]
        if not same:
            return {"changed": True}
        result = _summary({**content, "digest": grant["target"]}, grant["baseline"])
        assert repo.connection is not None
        return dict(result, verified=protected_state(repo.connection) == grant["baseline"]["protected"])


def _summary(prepared, baseline):
    result = CostingTransferService.summary(prepared)
    return dict(result, replacing=True, priced=result["records"] - result["incomplete_count"],
                old_records=baseline["old_records"], old_revisions=baseline["old_revisions"])


def check_upload(path, stream):
    grant = _grant(path)
    _require(hashlib.file_digest(stream, "sha256").hexdigest() == grant["source"], "未选择本次核验的原文件。")
    stream.seek(0)
    return hashlib.sha256(encoded(grant)).hexdigest()


def transfer(path, snapshot, binding, *, actor=None, expected_digest=None):
    grant = _grant(path)
    _require(hashlib.sha256(encoded(grant)).hexdigest() == binding)
    _require(snapshot["references"] is None and all("migration" in r for r in snapshot["records"]))
    prepared = _validated_snapshot(snapshot, intake=True)
    _require(prepared["digest"] == grant["target"])
    if actor is not None:
        _require(isinstance(actor, str) and actor.strip() and expected_digest == grant["target"])
    with CostingTransferRepository(path, write=actor is not None) as repo:
        baseline = _before(repo, prepared)
        _require(baseline == grant["baseline"], "本机资料已偏离备份，不能替换。")
        _require(_grant(path) == grant)
        if actor is None:
            return _summary(prepared, baseline)
        result = _replace(repo, prepared, baseline, actor)
        _require(_grant(path) == grant)
        repo.commit()
        return result
