from __future__ import annotations

import json
import re
import sqlite3
import stat
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import NamedTuple

from app.database import connect
from app.platform.audit_store import log_event

from .artifacts import artifact_sha256
from .clock import datetime_text
from .runtime_config import RuntimeSettings


INQUIRY_UPLOAD_PREFIXES = ("inquiry-", "inquiry-text-")
MATERIAL_UPLOAD_PREFIXES = ("material-plan-", "material-data-")
INQUIRY_OUTPUT_PATTERN = re.compile(r"^re\d{6}-")
MATERIAL_OUTPUT_PATTERN = re.compile(r"料单(?:_\d+)?\.xlsx$")


class FileStamp(NamedTuple):
    device: int
    inode: int
    size: int
    modified_ns: int
    changed_ns: int


def _stamp(path: Path) -> FileStamp | None:
    try:
        info = path.lstat()
    except OSError:
        return None
    if not stat.S_ISREG(info.st_mode):
        return None
    return FileStamp(info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _backup_members(entry: Path) -> tuple[Path, ...]:
    if entry.is_dir():
        return tuple(sorted(p for p in entry.rglob("*") if p.is_file()))
    media = entry.with_name(entry.name + ".media")
    siblings = _backup_members(media) if media.is_dir() and not media.is_symlink() else ()
    return (*siblings, entry)


def _expired_backup_sets(root: Path, cutoff: float, stamps: dict[Path, FileStamp]) -> dict[Path, tuple[Path, ...]]:
    """A sync database and its .media tree expire together, even when copy2 kept old timestamps."""
    expired = {}
    if root.is_dir():
        for entry in root.iterdir():
            if entry.is_symlink() or entry.name.endswith(".media"):
                continue
            try:
                if entry.stat().st_mtime > cutoff:
                    continue
                members = _backup_members(entry)
                snapshot = {p: value for p in members if (value := _stamp(p)) and value.modified_ns <= cutoff * 1e9}
                if members and len(snapshot) == len(members):
                    expired[entry] = members
                    stamps.update(snapshot)
            except OSError:
                continue
    return expired


@dataclass(frozen=True, slots=True)
class RetentionPlan:
    generated_at: str
    stamps: dict[Path, FileStamp]
    backup_sets: dict[Path, tuple[Path, ...]]
    files: dict[str, tuple[Path, ...]]
    artifact_ids: tuple[str, ...]
    job_ids: tuple[str, ...]
    idempotency_ids: tuple[int, ...]

    def summary(self) -> dict[str, object]:
        file_counts = {category: len(paths) for category, paths in self.files.items()}
        return {
            "generated_at": self.generated_at,
            "files": file_counts,
            "artifacts": len(self.artifact_ids),
            "jobs": len(self.job_ids),
            "idempotency_records": len(self.idempotency_ids),
            "total_files": sum(file_counts.values()),
        }


class RuntimeRetentionService:
    def __init__(
        self,
        database_path: Path,
        *,
        upload_root: Path,
        output_root: Path,
        backup_roots: tuple[Path, ...],
        settings: RuntimeSettings,
    ) -> None:
        self.database_path = database_path
        self.upload_root = upload_root.resolve()
        self.output_root = output_root.resolve()
        self.backup_roots = tuple(root.resolve() for root in backup_roots)
        self.settings = settings

    def _protected_outputs(self, connection: sqlite3.Connection, stamp: str) -> set[Path]:
        # Registered originals are part of the recoverable contract record.
        protected = {
            (self.output_root / row[0]).resolve()
            for row in connection.execute("SELECT file_path FROM contract_documents WHERE file_path <> ''")
        }
        protected.update(
            Path(row[0]).resolve()
            for row in connection.execute(
                "SELECT storage_path FROM api_artifacts WHERE expires_at > ? AND storage_path <> ''", (stamp,)
            )
        )
        return protected

    def build_plan(self, *, now: datetime | None = None) -> RetentionPlan:
        current = now or datetime.now()
        stamp = datetime_text(current)
        with connect(self.database_path) as connection:
            protected = self._protected_outputs(connection, stamp)
            expired_artifacts = connection.execute(
                "SELECT id, storage_path, size_bytes, sha256 FROM api_artifacts WHERE expires_at <= ?",
                (stamp,),
            ).fetchall()
            artifact_ids = tuple(str(row["id"]) for row in expired_artifacts)
            job_ids = tuple(
                str(row["id"])
                for row in connection.execute(
                    """
                    SELECT id FROM background_jobs
                    WHERE status IN ('completed', 'failed', 'cancelled') AND expires_at <= ?
                    """,
                    (stamp,),
                ).fetchall()
            )
            idempotency_ids = tuple(
                int(row["id"])
                for row in connection.execute(
                    "SELECT id FROM api_idempotency_keys WHERE expires_at <= ?",
                    (stamp,),
                ).fetchall()
            )

        # The timestamp deciding eligibility and the identity used at removal must come from the same stat.
        uploads = self._expired_files(self.upload_root, current=current, retention_days_for=self._upload_retention_days)
        outputs = self._expired_files(self.output_root, current=current, retention_days_for=self._output_retention_days)
        for row in expired_artifacts:
            path = self._allowed_file(Path(str(row["storage_path"])), (self.output_root,))
            if path is None or path in outputs or path in protected:
                continue
            # A contract download expires independently of the original's retention policy.
            if self._is_contract_output(path):
                continue
            snapshot = _stamp(path)
            try:
                if snapshot and snapshot.size == row["size_bytes"] and artifact_sha256(path) == row["sha256"]:
                    outputs[path] = snapshot
            except OSError:
                continue
        for path in protected:
            outputs.pop(path, None)
        cutoff = (current - timedelta(days=self.settings.backup_retention_days)).timestamp()
        backups: dict[Path, FileStamp] = {}
        backup_sets = {entry: paths for root in self.backup_roots
                       for entry, paths in _expired_backup_sets(root, cutoff, backups).items()}
        files = {"uploads": tuple(sorted(uploads)), "outputs": tuple(sorted(outputs)), "backups": tuple(sorted(backups))}
        return RetentionPlan(
            generated_at=stamp,
            stamps=uploads | outputs | backups,
            backup_sets=backup_sets,
            files=files,
            artifact_ids=artifact_ids,
            job_ids=job_ids,
            idempotency_ids=idempotency_ids,
        )

    def apply(self, plan: RetentionPlan, *, actor: str = "runtime-cleanup") -> dict[str, object]:
        def unchanged(path: Path) -> bool:
            return path in plan.stamps and plan.stamps[path] == _stamp(path) and path.resolve() == path

        def remove(path: Path, roots: tuple[Path, ...]) -> int:
            try:
                if self._allowed_file(path, roots) == path and unchanged(path):
                    path.unlink()
                    return 1
            except OSError:
                pass
            return 0

        removed_files = sum(remove(path, (self.upload_root,)) for path in plan.files["uploads"])
        for entry, members in plan.backup_sets.items():
            if _backup_members(entry) != members or not all(unchanged(p) for p in members):
                continue
            for path in members:
                if not remove(path, self.backup_roots):
                    break
                removed_files += 1

        with connect(self.database_path) as connection:
            # Registration cannot acquire the writer lock between this check and removal.
            connection.execute("BEGIN IMMEDIATE")
            protected = self._protected_outputs(connection, plan.generated_at)
            removed_files += sum(remove(path, (self.output_root,)) for path in plan.files["outputs"]
                                 if path not in protected)
            self._delete_ids(connection, "api_artifacts", "id", plan.artifact_ids)
            if plan.job_ids:
                self._delete_ids(connection, "background_job_events", "job_id", plan.job_ids)
                self._delete_ids(connection, "background_jobs", "id", plan.job_ids)
            self._delete_ids(connection, "api_idempotency_keys", "id", plan.idempotency_ids)
            summary = plan.summary()
            summary["removed_files"] = removed_files
            log_event(
                connection,
                "执行运行数据保留期清理",
                "runtime_retention",
                plan.generated_at,
                json.dumps(summary, ensure_ascii=False, sort_keys=True),
                actor=actor,
            )
            connection.commit()
        self._remove_empty_directories((self.upload_root, self.output_root, *self.backup_roots))
        return summary

    @staticmethod
    def _delete_ids(
        connection: sqlite3.Connection,
        table: str,
        column: str,
        values: tuple[object, ...],
    ) -> None:
        if not values:
            return
        placeholders = ", ".join("?" for _ in values)
        connection.execute(f"DELETE FROM {table} WHERE {column} IN ({placeholders})", values)

    @staticmethod
    def _expired_files(
        root: Path, *, current: datetime, retention_days_for: Callable[[Path], int],
    ) -> dict[Path, FileStamp]:
        expired: dict[Path, FileStamp] = {}
        for path in root.rglob("*"):
            days = retention_days_for(path)
            if days and (value := _stamp(path)) and value.modified_ns <= (current - timedelta(days=days)).timestamp() * 1e9:
                expired[path] = value
        return expired

    @staticmethod
    def _is_inquiry_upload(path: Path) -> bool:
        return path.name.startswith(INQUIRY_UPLOAD_PREFIXES)

    @staticmethod
    def _is_material_upload(path: Path) -> bool:
        return path.name.startswith(MATERIAL_UPLOAD_PREFIXES)

    @staticmethod
    def _is_inquiry_output(path: Path) -> bool:
        return bool(INQUIRY_OUTPUT_PATTERN.match(path.name)) or path.name.startswith("drawings-")

    def _upload_retention_days(self, path: Path) -> int:
        if self._is_inquiry_upload(path):
            return self.settings.inquiry_upload_retention_days
        if self._is_material_upload(path):
            return self.settings.material_upload_retention_days
        return self.settings.upload_retention_days

    def _is_contract_output(self, path: Path) -> bool:
        return bool({"采购合同", "销售合同"}.intersection(path.relative_to(self.output_root).parts))

    def _output_retention_days(self, path: Path) -> int:
        if self._is_contract_output(path):
            return self.settings.contract_output_retention_days
        if self._is_inquiry_output(path):
            return self.settings.inquiry_output_retention_days
        if MATERIAL_OUTPUT_PATTERN.search(path.name):
            return self.settings.material_output_retention_days
        return self.settings.output_retention_days

    @staticmethod
    def _allowed_file(path: Path, roots: tuple[Path, ...]) -> Path | None:
        if path.is_symlink():
            return None
        absolute = path.expanduser().resolve(strict=False)
        for root in roots:
            root_absolute = root.resolve(strict=False)
            if root_absolute in absolute.parents:
                return absolute
        return None

    @staticmethod
    def _remove_empty_directories(roots: tuple[Path, ...]) -> None:
        for root in roots:
            if not root.is_dir():
                continue
            directories = sorted((path for path in root.rglob("*") if path.is_dir()), reverse=True)
            for directory in directories:
                try:
                    directory.rmdir()
                except OSError:
                    continue
