from __future__ import annotations

import sqlite3
from datetime import datetime
from pathlib import Path
from uuid import uuid4

from PIL import Image, UnidentifiedImageError
from werkzeug.datastructures import FileStorage

from .config import PRODUCT_IMAGE_ARCHIVE_DIR, PRODUCT_IMAGE_DATA_PREFIX, PRODUCT_IMAGE_DIR, PRODUCT_IMAGE_THUMB_DIR
from .media_names import IMAGE_SLOT_FIELDS, IMAGE_SUFFIXES, media_name_key, safe_filename_part
from .platform.record_revision import EditConflict, revision_time
from .product_media_transaction import ProductMediaTransaction, media_write
from .product_image_processing import (
    PRODUCT_IMAGE_INPUT_MAX_BYTES,
    PRODUCT_IMAGE_MAX_PIXELS,
    PRODUCT_IMAGE_OUTPUT_SUFFIX,
    atomic_write_bytes,
    process_product_image,
    process_product_thumbnail,
)


def image_slot_field(slot: int) -> str:
    if not 1 <= slot <= len(IMAGE_SLOT_FIELDS):
        raise ValueError("产品图片位置必须在 1 到 5 之间。")
    return IMAGE_SLOT_FIELDS[slot - 1]


def product_image_storage_name(bld_no: object, suffix: str, slot: int = 1) -> str:
    return f"{safe_filename_part(bld_no, 'product')}_{slot}{suffix.lower()}"


def product_image_storage_candidates(bld_no: object, suffix: str, slot: int = 1) -> tuple[str, ...]:
    safe_bld = safe_filename_part(bld_no, "product")
    normalized_suffix = suffix.lower()
    canonical = product_image_storage_name(safe_bld, normalized_suffix, slot)
    legacy_suffixes = ("", "-1") if slot == 1 else (f"-{slot}",)
    return (canonical, *(f"{safe_bld}{slot_suffix}{normalized_suffix}" for slot_suffix in legacy_suffixes))


def product_image_fallback_names(code: object, slot: int):
    for suffix in (PRODUCT_IMAGE_OUTPUT_SUFFIX, ".jpg", ".jpeg", ".png"):
        yield from product_image_storage_candidates(code, suffix, slot)


def image_slot_owners(
    connection: sqlite3.Connection, *, names: set[str] | None = None, deleting: set[str] | None = None,
) -> dict[str, set[tuple[str, int]]]:
    """Index explicit references and reserve names an empty slot would discover on disk."""
    owners: dict[str, set[tuple[str, int]]] = {}
    # A fallback filename appends either no slot suffix or two characters (_2, -2, etc.).
    stems = {Path(name).stem for name in names or ()}
    stems.update({stem[:-2] for stem in stems})
    fields = ", ".join(IMAGE_SLOT_FIELDS)
    for row in connection.execute(f"SELECT bld_no, {fields} FROM products"):
        code = row["bld_no"]
        stem = media_name_key(safe_filename_part(code, "product"))
        check_fallback = names is None or stem in stems
        for slot, field in enumerate(IMAGE_SLOT_FIELDS, 1):
            reference = row[field] or ""
            keys = set()
            if reference.startswith(PRODUCT_IMAGE_DATA_PREFIX):
                keys.add(media_name_key(Path(reference[len(PRODUCT_IMAGE_DATA_PREFIX):]).name))
            # On whole-product deletion, a future empty slot could rediscover
            # a legacy file even when this slot currently has an explicit image.
            if check_fallback and (not reference or (deleting and code in deleting)):
                keys.update(media_name_key(name) for name in product_image_fallback_names(code, slot))
            for key in keys:
                if names is None or key in names:
                    owners.setdefault(key, set()).add((code, slot))
    return owners


def check_image_ownership(connection: sqlite3.Connection, code: str, slot: int, *paths: Path | None) -> None:
    names = {media_name_key(path.name) for path in paths if path is not None}
    if names and any(group - {(code, slot)} for group in image_slot_owners(connection, names=names).values()):
        raise EditConflict("图片文件名已被其他产品或图片位占用，请先核对编号和图片归属。")


def check_discovered_image_ownership(
    connection: sqlite3.Connection, codes: set[str], image_dir: Path, *, filled: set[tuple[str, int]] | None = None,
) -> None:
    """Check the files blank slots would discover, including proposed new products in a sync preview."""
    if not codes or not image_dir.is_dir():
        return
    fields = ", ".join(IMAGE_SLOT_FIELDS)
    # Batch previews can have thousands of products and dozens of legacy names per product.
    available = {media_name_key(path.name) for path in image_dir.iterdir()} if len(codes) > 1 else None
    found: dict[str, set[tuple[str, int]]] = {}
    for code in sorted(codes):
        row = connection.execute(f"SELECT {fields} FROM products WHERE bld_no=?", (code,)).fetchone()
        for slot, field in enumerate(IMAGE_SLOT_FIELDS, 1):
            identity = (code, slot)
            if (row and row[field]) or (filled and identity in filled):
                continue
            for name in product_image_fallback_names(code, slot):
                if available is not None and media_name_key(name) not in available:
                    continue
                if (image_dir / name).is_file():
                    found.setdefault(media_name_key(name), set()).add(identity)
                    break
    if found:
        owners = image_slot_owners(connection, names=set(found))
        for name, slots in found.items():
            if len(slots | owners.get(name, set())) > 1:
                code, slot = min(slots)
                raise EditConflict(f"产品 {code} 的空图片位 {slot} 会引用其他产品或图片位的文件，请先核对图片归属。")


def product_image_deletion_paths(connection: sqlite3.Connection, codes: set[str], image_dir: Path) -> set[Path]:
    """Plan before deleting the rows. Leave every surviving owner's images and shared thumbnails in place."""
    if not codes or not image_dir.is_dir():
        return set()
    existing = {path.name for path in image_dir.iterdir() if path.is_file()}
    owners = image_slot_owners(connection, names={media_name_key(name) for name in existing}, deleting=codes)
    kept = {name for name, slots in owners.items() if any(code not in codes for code, _ in slots)}
    targets = owners.keys() - kept
    stems = {Path(name).stem for name in targets} - {Path(name).stem for name in kept}
    paths = {Path(name) for name in existing if media_name_key(name) in targets}
    thumbs = image_dir / "thumbs"
    if thumbs.is_dir():
        paths.update(Path("thumbs") / path.name for path in thumbs.iterdir()
                     if path.suffix.lower() == PRODUCT_IMAGE_OUTPUT_SUFFIX
                     and media_name_key(path.stem) in stems and path.is_file())
    return paths


def archive_product_images(connection: sqlite3.Connection, code: str, transaction: ProductMediaTransaction) -> None:
    for relative in sorted(product_image_deletion_paths(connection, {code}, PRODUCT_IMAGE_DIR)):
        source = PRODUCT_IMAGE_DIR / relative
        if source.is_symlink() or source.parent.is_symlink():
            raise ValueError("产品图片目录或文件是链接，请核对后再删除产品。")
        if relative.parent == Path("thumbs"):
            transaction.preserve_thumbnail(source)
        else:
            transaction.archive(source, _archive_path(code, source))


def _header_matches_image_suffix(header: bytes, suffix: str) -> bool:
    if suffix in {".jpg", ".jpeg"}:
        return header.startswith(b"\xff\xd8\xff")
    if suffix == ".png":
        return header.startswith(b"\x89PNG\r\n\x1a\n")
    if suffix == ".webp":
        return len(header) >= 12 and header[:4] == b"RIFF" and header[8:12] == b"WEBP"
    return False


def _rewind_file(file: FileStorage) -> None:
    try:
        file.stream.seek(0)
    except (AttributeError, OSError):
        pass


def validate_product_image_file(file: FileStorage) -> None:
    original_name = Path(file.filename or "").name.strip()
    if not original_name:
        raise ValueError("请选择产品图片文件。")
    suffix = Path(original_name).suffix.lower()
    if suffix not in IMAGE_SUFFIXES:
        raise ValueError("产品图片支持 JPG、PNG、WEBP。")
    try:
        file.stream.seek(0, 2)
        size = file.stream.tell()
        file.stream.seek(0)
        header = file.stream.read(16)
    finally:
        _rewind_file(file)
    if not header:
        raise ValueError("产品图片文件为空。")
    if not _header_matches_image_suffix(header, suffix):
        raise ValueError("文件内容不是支持的图片格式。")
    if size > PRODUCT_IMAGE_INPUT_MAX_BYTES:
        raise ValueError("单张产品图片源文件不能超过 30 MB。")
    try:
        with Image.open(file.stream) as opened:
            width, height = opened.size
            if width <= 0 or height <= 0 or width * height > PRODUCT_IMAGE_MAX_PIXELS:
                raise ValueError("产品图片总像素不能超过 5000 万。")
            if int(getattr(opened, "n_frames", 1) or 1) > 1:
                raise ValueError("产品图片不支持动画格式。")
            opened.verify()
    except ValueError:
        raise
    except (Image.DecompressionBombError, OSError, UnidentifiedImageError) as exc:
        raise ValueError("文件内容不是有效的产品图片。") from exc
    finally:
        _rewind_file(file)


def _unique_path(path: Path) -> Path:
    if not path.exists():
        return path
    stem = path.stem
    suffix = path.suffix
    counter = 2
    while True:
        candidate = path.with_name(f"{stem}_{counter}{suffix}")
        if not candidate.exists():
            return candidate
        counter += 1


def _safe_direct_image_name(name: str) -> str:
    return Path(name or "").name


def product_image_thumb_path(name: str) -> Path | None:
    safe_name = _safe_direct_image_name(name)
    if not safe_name:
        return None
    path = (PRODUCT_IMAGE_THUMB_DIR / f"{Path(safe_name).stem}{PRODUCT_IMAGE_OUTPUT_SUFFIX}").resolve()
    root = PRODUCT_IMAGE_THUMB_DIR.resolve()
    if root != path.parent:
        return None
    return path


def generate_product_image_thumb(source: Path) -> Path | None:
    destination = product_image_thumb_path(source.name)
    if destination is None:
        return None
    PRODUCT_IMAGE_THUMB_DIR.mkdir(parents=True, exist_ok=True)
    try:
        payload, _size = process_product_thumbnail(source)
        atomic_write_bytes(destination, payload)
        return destination
    except (OSError, ValueError):
        return None


def resolve_product_image_path(name: str) -> Path | None:
    safe_name = _safe_direct_image_name(name)
    if not safe_name:
        return None
    path = (PRODUCT_IMAGE_DIR / safe_name).resolve()
    root = PRODUCT_IMAGE_DIR.resolve()
    if root != path.parent:
        return None
    return path if path.exists() and path.is_file() else None


def resolve_product_image_thumb_path(name: str) -> Path | None:
    source = resolve_product_image_path(name)
    if not source:
        existing = product_image_thumb_path(name)
        return existing if existing and existing.is_file() else None
    destination = product_image_thumb_path(source.name)
    if destination is None:
        return None
    try:
        thumb_is_current = destination.exists() and destination.stat().st_mtime >= source.stat().st_mtime
    except OSError:
        thumb_is_current = False
    if thumb_is_current:
        return destination
    return generate_product_image_thumb(source)


def _fallback_product_image_path(bld_no: object, slot: int) -> Path | None:
    for name in product_image_fallback_names(bld_no, slot):
        candidate = resolve_product_image_path(name)
        if candidate is not None:
            return candidate
    return None


def unique_product_image_path(
    connection: sqlite3.Connection, product: sqlite3.Row, slot: int, *, renamed_to: str = "",
) -> Path | None:
    """Copy and rename only images whose product and slot are unambiguous."""
    code = product["bld_no"]
    reference = str(product[image_slot_field(slot)] or "")
    if reference:
        path = resolve_product_image_path(Path(reference).name)
        if path is None:
            raise ValueError(f"来源产品图片 {slot} 文件未找到，请先核对图片。")
    else:
        matches = [path for name in product_image_fallback_names(code, slot)
                   if (path := resolve_product_image_path(name)) is not None]
        if len(matches) > 1:
            raise EditConflict(f"产品 {code} 的图片位 {slot} 对应多张旧图片，请先核对图片归属。")
        if not matches:
            return None
        path = matches[0]
    # All original formats share a WebP thumbnail for the same stem.
    affected = {path}
    if renamed_to:
        affected.add(Path(product_image_storage_name(renamed_to, path.suffix, slot)))
    names = affected | {item.with_suffix(suffix) for item in affected for suffix in IMAGE_SUFFIXES}
    check_image_ownership(connection, code, slot, *names)
    return path


def _archive_path(product_bld_no: object, source: Path) -> Path:
    archive_dir = PRODUCT_IMAGE_ARCHIVE_DIR / safe_filename_part(product_bld_no, "product")
    return _unique_path(archive_dir / f"{datetime.now().strftime('%Y%m%d-%H%M%S')}-{source.name}")


def save_product_image(
    conn: sqlite3.Connection, product: sqlite3.Row, file: FileStorage, slot: int = 1, *,
    commit: bool = True, transaction: ProductMediaTransaction | None = None,
) -> Path:
    field = image_slot_field(slot)
    original_name = Path(file.filename or "").name.strip()
    if not original_name:
        raise ValueError("请选择产品图片文件。")
    if Path(original_name).suffix.lower() not in IMAGE_SUFFIXES:
        raise ValueError("产品图片支持 JPG、PNG、WEBP。")
    processed = process_product_image(file.stream)

    PRODUCT_IMAGE_DIR.mkdir(parents=True, exist_ok=True)
    PRODUCT_IMAGE_ARCHIVE_DIR.mkdir(parents=True, exist_ok=True)

    destination = PRODUCT_IMAGE_DIR / product_image_storage_name(
        product["bld_no"], PRODUCT_IMAGE_OUTPUT_SUFFIX, slot
    )
    destination_thumb = product_image_thumb_path(destination.name)
    if destination_thumb is None:
        raise ValueError("产品图片缩略图路径无效。")
    temporary = destination.with_name(f".{destination.name}.{uuid4().hex}.uploading")
    temporary_thumb = destination_thumb.with_name(f".{destination_thumb.name}.{uuid4().hex}.uploading")

    image_path = product[field] if field in product.keys() else ""
    existing_path = None
    if str(image_path or "").startswith(PRODUCT_IMAGE_DATA_PREFIX):
        existing_path = resolve_product_image_path(str(image_path)[len(PRODUCT_IMAGE_DATA_PREFIX) :])
    elif not image_path:
        existing_path = _fallback_product_image_path(product["bld_no"], slot)

    with media_write(conn, commit=commit, transaction=transaction) as changes:
        try:
            check_image_ownership(conn, product["bld_no"], slot, existing_path, destination)
            atomic_write_bytes(temporary, processed.large)
            atomic_write_bytes(temporary_thumb, processed.thumbnail)
            image_targets = {path for path in (existing_path, destination) if path and path.exists()}
            for source in image_targets:
                changes.archive(source, _archive_path(product["bld_no"], source))

            thumbnail_targets = {
                path
                for path in (
                    product_image_thumb_path(existing_path.name) if existing_path else None,
                    destination_thumb,
                )
                if path and path.exists()
            }
            for source in thumbnail_targets:
                changes.preserve_thumbnail(source)
            changes.publish(temporary, destination)
            changes.publish(temporary_thumb, destination_thumb)
            conn.execute(
                f"UPDATE products SET {field} = ?, updated_at = ? WHERE id = ?",
                (f"{PRODUCT_IMAGE_DATA_PREFIX}{destination.name}", revision_time(product["updated_at"]), product["id"]),
            )
        finally:
            temporary.unlink(missing_ok=True)
            temporary_thumb.unlink(missing_ok=True)
    return destination


def delete_product_image(
    conn: sqlite3.Connection, product: sqlite3.Row, slot: int = 1, *,
    commit: bool = True, transaction: ProductMediaTransaction | None = None,
) -> Path | None:
    field = image_slot_field(slot)
    image_path = product[field] if field in product.keys() else ""
    existing_path = None
    if str(image_path or "").startswith(PRODUCT_IMAGE_DATA_PREFIX):
        existing_path = resolve_product_image_path(str(image_path)[len(PRODUCT_IMAGE_DATA_PREFIX) :])

    archived_path = None
    with media_write(conn, commit=commit, transaction=transaction) as changes:
        if existing_path:
            check_image_ownership(conn, product["bld_no"], slot, existing_path)
            archived_path = _archive_path(product["bld_no"], existing_path)
            changes.archive(existing_path, archived_path)
            existing_thumb = product_image_thumb_path(existing_path.name)
            if existing_thumb and existing_thumb.exists():
                changes.preserve_thumbnail(existing_thumb)
        conn.execute(
            f"UPDATE products SET {field} = '', updated_at = ? WHERE id = ?",
            (revision_time(product["updated_at"]), product["id"]),
        )
    return archived_path
