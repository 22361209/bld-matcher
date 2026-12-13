"""Resolve PDFs by product identity using the repository's own drawing root."""
from __future__ import annotations

import hashlib
import sqlite3
from pathlib import Path

from app.drawings import drawing_owners
from app.media_names import drawing_storage_name, media_name_key
from app.platform.record_revision import revision_time

from ._media_transaction import CheckedManifest, archive_media_files, media_copy_path, normalized_media_target


def display_name(value: object) -> str:
    """The original filename is an optional display label, never a storage path."""
    if not isinstance(value, str) or not value.isprintable() or "/" in value or "\\" in value:
        return ""
    return value if value.lower().endswith(".pdf") and len(value) <= 255 else ""


def product_drawing_sources(
    connection: sqlite3.Connection, products: list[dict[str, object]], root: Path,
) -> tuple[dict[Path, Path], dict[str, str], int]:
    """Map active product PDFs to portable paths, never export archives or orphan files."""
    sources: dict[Path, Path] = {}
    identities: dict[str, str] = {}
    if not root.is_dir():
        return sources, identities, 0
    owners = drawing_owners(connection, include_legacy_root=True)
    pdf = root / "pdf"
    if pdf.is_symlink():
        raise ValueError("产品图纸目录不能是链接，请先核对图纸。")
    for product in products:
        code = str(product["bld_no"])
        name = drawing_storage_name(code)
        stored = Path(str(product.get("drawing_path") or ""))
        relative = Path("pdf") / name
        source = root / relative
        if (stored.parent in (Path("drawings/pdf"), Path("drawings")) and stored.suffix.lower() == ".pdf"
                and (root / stored.relative_to("drawings")).is_file()):
            source = root / stored.relative_to("drawings")
        # As in product_drawing_path(), only pdf/ has an implicit fallback.
        # A root PDF can belong to a former product that used the same code.
        if not source.is_file():
            continue
        if any(owners.get(media_name_key(candidate), set()) != {code} for candidate in (name, source.name)):
            raise ValueError(f"产品 {code} 的图纸归属冲突，请核对编号及图纸文件后重新导出。")
        sources[relative] = source
        identities[relative.as_posix()] = code
    count = sum(1 for directory in (root, pdf) if directory.is_dir() for path in directory.iterdir()
                if path.suffix.lower() == ".pdf" and path.is_file())
    return sources, identities, max(0, count - len(sources))


def drawing_import_problem(connection: sqlite3.Connection, manifest: dict, products: list[dict]) -> str:
    """An unassigned legacy file must never become an unrelated local fallback."""
    if not isinstance(manifest, CheckedManifest) or not manifest.media_paths["drawings"]:
        return ""
    if "date_changes" in manifest:
        return "日期包不支持产品图纸，请使用完整包。"
    paths = manifest.media_paths["drawings"]
    by_name: dict[str, set[str]] = {}
    for row in products:
        if row.get("active") not in (0, "0", False):
            code = str(row["bld_no"])
            by_name.setdefault(media_name_key(drawing_storage_name(code)), set()).add(code)
    owners = drawing_owners(connection, include_legacy_root=True)
    identities = manifest.get("product_drawing_owners")
    if identities is not None and (not isinstance(identities, dict) or set(identities) != {p.as_posix() for p in paths}):
        return "产品图纸清单与文件不符，请从发送端重新导出。"
    seen = set()
    for path in paths:
        key = media_name_key(path.name)
        candidates = by_name.get(key, set())
        if (path.parent not in (Path("."), Path("pdf")) or len(candidates) != 1 or key in seen
                or (isinstance(identities, dict) and identities[path.as_posix()] != next(iter(candidates)))):
            return f"产品图纸 {path} 无法唯一对应包内启用产品，请核对发送端资料后重新导出。"
        if owners.get(key, set()) - candidates:
            return f"产品图纸 {path} 与本机其他产品归属冲突，请先核对图纸。"
        seen.add(key)
    return ""


def check_imported_drawings(connection: sqlite3.Connection, written: set[str]) -> None:
    if not written:
        return
    for owners in drawing_owners(connection).values():
        if len(owners) > 1 and owners.intersection(written):
            raise ValueError(f"产品 {'、'.join(sorted(owners))} 的图纸或图片文件名冲突，请先核对编号。")


def previous_drawing_paths(connection: sqlite3.Connection, manifest: dict) -> set[Path]:
    """Preview the existing explicit references that a canonical PDF can supersede."""
    if not isinstance(manifest, CheckedManifest) or not manifest.media_paths["drawings"]:
        return set()
    names = {media_name_key(path.name) for path in manifest.media_paths["drawings"]}
    result = set()
    for code, reference in connection.execute("SELECT bld_no, drawing_path FROM products WHERE drawing_path <> ''"):
        if media_name_key(drawing_storage_name(code)) not in names:
            continue
        stored = Path(reference)
        if stored.parent in (Path("drawings/pdf"), Path("drawings")) and stored.suffix.lower() == ".pdf":
            result.add(stored.relative_to("drawings"))
    return result


def _same_pdf(target: Path, backup: Path | None) -> bool:
    if backup is None or target.stat().st_size != backup.stat().st_size:
        return False
    with target.open("rb") as current, backup.open("rb") as old:
        return hashlib.file_digest(current, "sha256").digest() == hashlib.file_digest(old, "sha256").digest()


def apply_drawing_references(
    connection: sqlite3.Connection, manifest: dict, products: list[dict], root: Path, backup_root: Path,
    changes: list[tuple[Path, Path | None]],
) -> None:
    """Bind verified PDF copies to the actual local filenames, then retire exclusive old files."""
    if not isinstance(manifest, CheckedManifest) or not manifest.media_paths["drawings"]:
        return
    previous = previous_drawing_paths(connection, manifest)
    copied = {normalized_media_target(path.relative_to(root)): (path, backup)
              for path, backup in changes if path.is_relative_to(root)}
    by_name = {media_name_key(drawing_storage_name(r["bld_no"])): r["bld_no"]
               for r in products if r.get("active") not in (0, "0", False)}
    originals = manifest.get("product_drawing_names")
    for entry in manifest.media_paths["drawings"]:
        code = by_name[media_name_key(entry.name)]  # checked by drawing_import_problem
        key = normalized_media_target(media_copy_path("drawings", entry))
        row = connection.execute("SELECT * FROM products WHERE bld_no=?", (code,)).fetchone()
        if row is None or key not in copied:
            raise ValueError(f"未找到产品 {code} 或其图纸，整包导入已取消。")
        path, backup = copied[key]
        reference = (Path("drawings") / path.relative_to(root)).as_posix()
        original = display_name(originals.get(entry.as_posix())) if isinstance(originals, dict) else ""
        if reference == row["drawing_path"] and row["drawing_updated_at"] and _same_pdf(path, backup):
            if not original or original == row["drawing_original_name"]:
                continue
        connection.execute("""UPDATE products SET drawing_path=?, drawing_original_name=?, drawing_updated_at=?
                              WHERE id=?""",
                           (reference, original or path.name, revision_time(row["drawing_updated_at"]), row["id"]))
    archive_deleted_drawings(connection, previous, root, backup_root, changes)


def deletion_paths(connection: sqlite3.Connection, codes: set[str]) -> set[Path]:
    if not codes:
        return set()
    paths: set[Path] = set()
    for code, reference in connection.execute("SELECT bld_no, drawing_path FROM products"):
        if code not in codes:
            continue
        paths.add(Path("pdf") / drawing_storage_name(code))
        stored = Path(reference or "")
        if stored.parent in (Path("drawings/pdf"), Path("drawings")) and stored.suffix.lower() == ".pdf":
            paths.add(stored.relative_to("drawings"))
    return paths


def archive_deleted_drawings(
    connection: sqlite3.Connection, paths: set[Path], root: Path, backup_root: Path,
    changes: list[tuple[Path, Path | None]],
) -> None:
    # Resolve owners after the selected rows are gone. A surviving product
    # can still use the same file via its explicit path or legacy fallback.
    remaining = drawing_owners(connection, include_legacy_root=True)
    exclusive = {relative for relative in paths if media_name_key(relative.name) not in remaining}
    archive_media_files(exclusive, root, backup_root / "drawings", changes)
