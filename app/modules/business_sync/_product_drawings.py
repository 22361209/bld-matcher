"""Resolve PDFs by product identity using the repository's own drawing root."""
from __future__ import annotations

import sqlite3
from pathlib import Path

from app.drawings import drawing_owners
from app.media_names import drawing_storage_name, media_name_key

from ._media_transaction import CheckedManifest, archive_media_files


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
        if (stored.parent == Path("drawings/pdf") and stored.suffix.lower() == ".pdf"
                and (pdf / stored.name).is_file()):
            source = pdf / stored.name
        elif not source.is_file():
            # Early packages kept active PDFs directly under drawings/.
            relative = Path(name)
            source = root / relative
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
