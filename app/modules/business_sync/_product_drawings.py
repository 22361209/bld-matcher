"""Resolve product PDFs using the receiving repository's drawing root only."""
from __future__ import annotations

import sqlite3
from pathlib import Path

from app.drawings import drawing_owners
from app.media_names import drawing_storage_name, media_name_key

from ._media_transaction import archive_media_files


def check_imported_drawings(connection: sqlite3.Connection, written: set[str]) -> None:
    if not written:
        return
    for owners in drawing_owners(connection).values():
        if len(owners) > 1 and owners.intersection(written):
            raise ValueError(f"产品 {'、'.join(sorted(owners))} 的图纸或图片文件名冲突，请先核对编号。")


def deletion_paths(connection: sqlite3.Connection, codes: set[str]) -> set[Path]:
    if not codes:
        return set()
    paths: set[Path] = set()
    for code, reference in connection.execute("SELECT bld_no, drawing_path FROM products"):
        if code not in codes:
            continue
        paths.add(Path("pdf") / drawing_storage_name(code))
        stored = Path(reference or "")
        if stored.parent == Path("drawings/pdf") and stored.suffix.lower() == ".pdf":
            paths.add(Path("pdf") / stored.name)
    return paths


def archive_deleted_drawings(
    connection: sqlite3.Connection, paths: set[Path], root: Path, backup_root: Path,
    changes: list[tuple[Path, Path | None]],
) -> None:
    # Resolve owners after the selected rows are gone. A surviving product
    # can still use the same file via its explicit path or legacy fallback.
    remaining = drawing_owners(connection)
    exclusive = {relative for relative in paths if media_name_key(relative.name) not in remaining}
    archive_media_files(exclusive, root, backup_root / "drawings", changes)
