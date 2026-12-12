"""Rehearse a complete local backup in disposable private storage, never in place."""

from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unicodedata
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

if __package__:
    from . import backup_local_runtime as backup
else:
    import backup_local_runtime as backup


class RestoreError(RuntimeError):
    def __init__(self, code: str, *, violations: int = 0) -> None:
        self.code = code
        self.violations = violations
        super().__init__(code)


@dataclass(frozen=True)
class RestoredCopy:
    root: Path
    summary: dict[str, object]

    @property
    def database(self) -> Path:
        return self.root / backup.DATABASE_PATHS[0]

    def environment(self) -> dict[str, str]:
        """Minimal subprocess environment. Never parse or inherit backup credentials."""
        return {
            "BLD_DATA_DIR": str(self.root / "data"),
            "BLD_UPLOAD_DIR": str(self.root / "uploads"),
            "BLD_OUTPUT_DIR": str(self.root / "outputs"),
            "SECRET_KEY": secrets.token_urlsafe(48),
            "HOME": str(self.root.parent),
            "TMPDIR": str(self.root.parent),
            "PATH": os.defpath,
        }


def latest_backup() -> Path:
    candidates = [
        path for path in backup.DEFAULT_BACKUP_ROOT.glob("docker-desktop-*")
        if re.fullmatch(r"docker-desktop-[0-9]{8}T[0-9]{6}[+-][0-9]{4}-[0-9a-f]{8}", path.name)
    ]
    if not candidates:
        raise RestoreError("no-backup")
    # Never silently fall back to an older backup if the newest is incomplete.
    return max(candidates, key=lambda path: path.name)


def _unique_object(items: list[tuple[str, object]]) -> dict:
    result = dict(items)
    if len(result) != len(items):
        raise RestoreError("duplicate-key")
    return result


@contextmanager
def _directory(path: Path | str, parent: int | None = None) -> Iterator[int]:
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        yield descriptor
    finally:
        os.close(descriptor)


@contextmanager
def _regular_file(parent: int, name: str) -> Iterator[BinaryIO]:
    descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    with os.fdopen(descriptor, "rb") as source:
        metadata = os.fstat(descriptor)
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
            raise RestoreError("unsafe-file")
        yield source


def _manifest_bytes(parent: int) -> bytes:
    if "INCOMPLETE.json" in os.listdir(parent):
        raise RestoreError("incomplete")
    with _regular_file(parent, "manifest.json") as source:
        if os.fstat(source.fileno()).st_size > 64 * 1024 * 1024:
            raise RestoreError("invalid-manifest")
        return source.read()


def _inventory(raw: bytes) -> tuple[set[str], dict[str, dict]]:
    manifest = json.loads(raw, object_pairs_hook=_unique_object)
    if (not isinstance(manifest, dict) or manifest.get("status") != "complete"
            or manifest.get("sqlite_integrity_check") != "ok"
            or not isinstance(manifest.get("directories"), list) or not isinstance(manifest.get("files"), list)):
        raise RestoreError("invalid-manifest")
    seen: set[str] = set()

    def checked(path: object, *, directory: bool) -> str:
        if not isinstance(path, str) or "\\" in path or any(ord(ch) < 32 for ch in path):
            raise RestoreError("unsafe-path")
        parts = path.split("/")
        if (any(part in {"", ".", ".."} for part in parts)
                or (parts[0] not in backup.RUNTIME_DIRS and not (path == ".env" and not directory))):
            raise RestoreError("unsafe-path")
        key = unicodedata.normalize("NFC", path).casefold()
        if key in seen:
            raise RestoreError("duplicate-path")
        seen.add(key)
        if key in backup.DATABASE_FILES and (directory or path not in backup.DATABASE_PATHS):
            raise RestoreError("unsafe-database")
        return path

    directories = {checked(path, directory=True) for path in manifest["directories"]}
    files: dict[str, dict] = {}
    for item in manifest["files"]:
        if not isinstance(item, dict):
            raise RestoreError("invalid-manifest")
        path = checked(item.get("path"), directory=False)
        method = "sqlite-backup-api" if path in backup.DATABASE_PATHS else "file-copy"
        if (item.get("method") != method or type(item.get("size")) is not int or item["size"] < 0
                or not isinstance(item.get("sha256"), str) or not re.fullmatch("[0-9a-f]{64}", item["sha256"])):
            raise RestoreError("invalid-fingerprint")
        files[path] = item
    if not set(backup.RUNTIME_DIRS) <= directories or not {".env", backup.DATABASE_PATHS[0]} <= files.keys():
        raise RestoreError("incomplete-layout")
    return directories, files


def _copy_tree(parent: int, root: Path, directories: set[str], files: dict[str, dict]) -> None:
    remaining_dirs = directories.copy()
    remaining_files = files.copy()

    def visit(source: int, prefix: str) -> None:
        for name in os.listdir(source):
            if not prefix and name == "manifest.json":
                continue
            relative = prefix + name
            target = root / relative
            if relative in remaining_dirs:
                remaining_dirs.remove(relative)
                with _directory(name, source) as child:
                    target.mkdir(mode=0o700)
                    visit(child, relative + "/")
                continue
            entry = remaining_files.pop(relative, None)
            if entry is None:
                raise RestoreError("unexpected-entry")
            with _regular_file(source, name) as handle:
                if os.fstat(handle.fileno()).st_size != entry["size"]:
                    raise RestoreError("size-mismatch")
                fd = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
                with os.fdopen(fd, "wb") as destination:
                    shutil.copyfileobj(handle, destination, 1024 * 1024)
            if target.stat().st_size != entry["size"] or backup._sha256(target) != entry["sha256"]:
                raise RestoreError("copy-mismatch")

    visit(parent, "")
    if remaining_dirs or remaining_files:
        raise RestoreError("missing-entry")


def _integrity(root: Path, database: Path) -> None:
    # Only verified private copies are opened by SQLite. Do not read any business rows.
    if (root.name != "restored" or not root.parent.name.startswith("bld-restore-")
            or root.is_relative_to(backup.PROJECT_DIR)
            or database not in (root / name for name in backup.DATABASE_PATHS)
            or database.resolve(strict=True) != database or not database.is_file()
            or database.stat().st_nlink != 1 or database.stat().st_size < 512):
        raise RestoreError("invalid-database")
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as connection:
        if connection.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise RestoreError("integrity-failed")
        try:
            backup.check_business_database(connection, database.name)
        except backup.BackupError as error:
            raise RestoreError(error.code, violations=error.violations) from None


def _probe() -> None:
    """Internal child entry, with no public path argument or service startup."""
    from app.database import connect
    from app.platform.runtime import RuntimeHealthService
    from app.platform.runtime_config import RuntimeSettings

    workspace = Path.cwd()
    database = workspace / "restored" / backup.DATABASE_PATHS[0]
    if (not workspace.name.startswith("bld-restore-") or database.resolve(strict=True) != database
            or database.stat().st_nlink != 1 or database.is_relative_to(backup.PROJECT_DIR)):
        raise RestoreError("unsafe-destination")
    with connect(database):
        pass  # Use the project's normal schema and migrations without creating any users.
    health = RuntimeHealthService(database, RuntimeSettings())
    report = health.readiness()
    if not report.ready:
        raise RestoreError("not-ready")
    audit = health.inspect_restored_files(workspace / "restored")
    print(json.dumps({"ready": True, "migration": report.checks["migrations"]["expected"],
                      "business_probe": report.checks["business_probe"]["ok"], "file_audit": audit}))


def _rehearse(copy: RestoredCopy, files: dict[str, dict]) -> None:
    databases = [copy.root / path for path in backup.DATABASE_PATHS if path in files]
    for database in databases:
        _integrity(copy.root, database)
    command = (
        "import sys; sys.path.insert(0,sys.argv[1]); "
        "from tools.rehearse_local_restore import _probe; _probe()"
    )
    child = subprocess.run(
        [sys.executable, "-I", "-B", "-c", command, str(backup.PROJECT_DIR)],
        cwd=copy.root.parent, env=copy.environment(), timeout=180,
        stdin=subprocess.DEVNULL, capture_output=True, check=False,
    )
    if child.returncode:
        raise RestoreError("migration-or-readiness-failed")
    probe = json.loads(child.stdout)
    if (not isinstance(probe, dict) or probe.get("ready") is not True or probe.get("business_probe") is not True
            or not isinstance(probe.get("file_audit"), dict)):
        raise RestoreError("not-ready")
    _integrity(copy.root, copy.database)
    copy.summary.update(databases=len(databases), integrity=True, **probe)


@contextmanager
def restored_copy(backup_dir: Path | None = None) -> Iterator[RestoredCopy]:
    """Yield a fully checked, migrated private copy and erase it on leaving the context."""
    try:
        source = (backup_dir or latest_backup()).expanduser()
        if source.is_symlink():
            raise RestoreError("unsafe-source")
        source = source.resolve(strict=True)
        temporary_parent = Path(tempfile.gettempdir()).resolve(strict=True)
    except OSError:
        raise RestoreError("unavailable") from None
    if source.is_relative_to(backup.PROJECT_DIR):
        raise RestoreError("unsafe-source")
    if temporary_parent.is_relative_to(backup.PROJECT_DIR) or temporary_parent.is_relative_to(source):
        raise RestoreError("unsafe-destination")
    with tempfile.TemporaryDirectory(prefix="bld-restore-", dir=temporary_parent) as temporary:
        try:
            root = Path(temporary).resolve(strict=True) / "restored"
            root.mkdir(mode=0o700)
            with _directory(source) as parent:
                raw = _manifest_bytes(parent)
                directories, files = _inventory(raw)
                total = sum(item["size"] for item in files.values())
                if shutil.disk_usage(root).free < total:
                    raise RestoreError("insufficient-space")
                _copy_tree(parent, root, directories, files)
                if raw != _manifest_bytes(parent):
                    raise RestoreError("manifest-changed")
            result = RestoredCopy(root, {"files": len(files), "directories": len(directories), "bytes": total})
            _rehearse(result, files)
        except (OSError, ValueError, RecursionError, sqlite3.Error, backup.BackupError, subprocess.SubprocessError):
            raise RestoreError("verification-failed") from None
        yield result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Verify the latest local backup in disposable private storage.")
    parser.add_argument("--backup-dir", type=Path, help="Specific complete backup directory. Defaults to latest.")
    args = parser.parse_args(argv)
    try:
        with restored_copy(args.backup_dir) as copy:
            report = copy.summary.copy()
    except (RestoreError, OSError) as error:
        code = error.code if isinstance(error, RestoreError) else "temporary-storage-error"
        failure: dict[str, object] = {"status": "failed", "error_code": code}
        if isinstance(error, RestoreError) and error.violations:
            failure["foreign_key_violations"] = error.violations
        print(json.dumps(failure), file=sys.stderr)
        return 1
    audit = report.pop("file_audit")
    assert isinstance(audit, dict)
    failed = len(audit["failures"])
    print(json.dumps({"status": "failed" if failed else "ok", "cleaned_up": True, **report,
                      "file_audit": {"counts": audit["counts"], "failures": failed, "review": len(audit["review"])}},
                     sort_keys=True))
    return int(bool(failed))


if __name__ == "__main__":
    raise SystemExit(main())
