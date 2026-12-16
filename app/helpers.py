from __future__ import annotations

import re
import shutil
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from uuid import uuid4

from flask import g, url_for
from werkzeug.utils import secure_filename

from .product_media import product_image_fallback_names, product_image_thumb_path

from .config import (
    BASE_DIR,
    CATALOG_PATH,
    DATA_DIR,
    OUTPUT_DIR,
    PRODUCT_IMAGE_DATA_PREFIX,
    PRODUCT_IMAGE_DIR,
    UPLOAD_DIR,
)
from .matcher import ProductCatalog


PRODUCT_IMAGE_SLOT_FIELDS = ("image_path", "image_path_2", "image_path_3", "image_path_4", "image_path_5")
PRODUCT_ITEM_SUFFIXES = (
    "Wishbone Control Arm",
    "Track Control Arm",
    "Control Arm",
    "Trailing Arm",
    "Draft Arm",
    "Arm",
    "Axle",
)


@lru_cache(maxsize=2048)
def _default_product_image_relative(bld_no: str) -> str:
    for suffix in ("jpg", "jpeg", "png", "webp"):
        relative = f"product_images/{bld_no}.{suffix}"
        if (BASE_DIR / "static" / relative).exists():
            return relative
    return ""


@lru_cache(maxsize=2048)
def _default_product_thumb_relative(bld_no: str) -> str:
    for suffix in ("jpg", "jpeg", "png", "webp"):
        relative = f"product_images/thumbs/{bld_no}.{suffix}"
        if (BASE_DIR / "static" / relative).exists():
            return relative
    return ""


@lru_cache(maxsize=4096)
def _data_product_image_name(bld_no: str, slot: int) -> str:
    """Probe data/product_images for a synced/uploaded image named by BLD number."""
    if not bld_no:
        return ""
    for name in product_image_fallback_names(bld_no, slot):
        if (PRODUCT_IMAGE_DIR / name).is_file():
            return name
    return ""


def clear_product_image_caches() -> None:
    """Drop disk-probe caches after media files change outside uploads (e.g. sync)."""
    _default_product_image_relative.cache_clear()
    _default_product_thumb_relative.cache_clear()
    _data_product_image_name.cache_clear()


def _product_keys(product) -> set[str]:
    return set(product.keys())


def product_image_url(product, slot: int = 1) -> str:
    fields = PRODUCT_IMAGE_SLOT_FIELDS
    field = fields[slot - 1] if 1 <= slot <= len(fields) else fields[0]
    keys = _product_keys(product)
    explicit = (product[field] if field in keys else "") or ""
    if explicit:
        if explicit.startswith(PRODUCT_IMAGE_DATA_PREFIX):
            return url_for("product_image_data", name=explicit[len(PRODUCT_IMAGE_DATA_PREFIX) :])
        if explicit.startswith(("http://", "https://", "/static/")):
            return explicit
        return url_for("static", filename=explicit.lstrip("/"))

    bld_no = product["bld_no"] if "bld_no" in product.keys() else ""
    data_name = _data_product_image_name(bld_no, slot)
    if data_name:
        return url_for("product_image_data", name=data_name)
    if slot != 1:
        return ""
    relative = _default_product_image_relative(bld_no)
    return url_for("static", filename=relative) if relative else ""


def product_image_thumb_url(product, slot: int = 1) -> str:
    fields = PRODUCT_IMAGE_SLOT_FIELDS
    field = fields[slot - 1] if 1 <= slot <= len(fields) else fields[0]
    keys = _product_keys(product)
    explicit = (product[field] if field in keys else "") or ""
    if explicit:
        if explicit.startswith(PRODUCT_IMAGE_DATA_PREFIX):
            return url_for("product_image_thumb_data", name=explicit[len(PRODUCT_IMAGE_DATA_PREFIX) :])
        if explicit.startswith("/static/product_images/"):
            source_name = Path(explicit).name
            thumb_relative = f"product_images/thumbs/{Path(source_name).stem}.webp"
            if (BASE_DIR / "static" / thumb_relative).is_file():
                return url_for("static", filename=thumb_relative)
        return url_for("product_image_thumb_data", name=f"missing-{slot}.webp")

    bld_no = product["bld_no"] if "bld_no" in product.keys() else ""
    data_name = _data_product_image_name(bld_no, slot)
    if data_name:
        return url_for("product_image_thumb_data", name=data_name)
    if slot != 1:
        return ""
    relative = _default_product_thumb_relative(bld_no)
    if relative:
        return url_for("static", filename=relative)
    return url_for("product_image_thumb_data", name=f"missing-{slot}.webp") if product_image_url(product, slot) else ""


def product_image_urls(product, *, allow_thumb_only: bool = False) -> list[dict[str, str]]:
    images = []
    for slot in range(1, len(PRODUCT_IMAGE_SLOT_FIELDS) + 1):
        url = product_image_url(product, slot)
        thumb = product_image_thumb_url(product, slot)
        if allow_thumb_only and not url and not thumb:
            bld_no = product["bld_no"] if "bld_no" in _product_keys(product) else ""
            for name in product_image_fallback_names(bld_no, slot) if bld_no else ():
                candidate = product_image_thumb_path(name)
                if candidate and candidate.is_file():
                    thumb = url_for("product_image_thumb_data", name=name)
                    break
        if not (url or (allow_thumb_only and thumb)):
            continue
        image = {"slot": str(slot), "label": f"图片 {slot}", "url": url, "thumb": thumb}
        if allow_thumb_only:
            # A placeholder is useful in grids, but is not a successful preview.
            thumb_prefix = url_for("product_image_thumb_data", name="-").removesuffix("-")
            image["preview_thumb"] = f"{thumb}?preview=1" if thumb.startswith(thumb_prefix) else thumb
        images.append(image)
    return images


def product_item_display_lines(value: object) -> list[str]:
    text = str(value or "").strip()
    if not text:
        return []

    lines = [line.strip() for line in re.split(r"[\r\n]+", text) if line.strip()]
    if len(lines) > 1:
        return lines

    normalized = re.sub(r"\s+", " ", text)
    for suffix in PRODUCT_ITEM_SUFFIXES:
        match = re.search(rf"\b{re.escape(suffix)}$", normalized, flags=re.IGNORECASE)
        if not match:
            continue
        if match.start() == 0:
            return [normalized]
        prefix = normalized[: match.start()].strip(" ,-/")
        tail = normalized[match.start() :].strip()
        if prefix and tail:
            return [prefix, tail]
    return [normalized]


def bootstrap_catalog() -> None:
    if CATALOG_PATH.exists():
        return
    candidates = sorted((BASE_DIR / "产品目录").glob("*.xlsx"))
    if candidates:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        shutil.copy2(candidates[0], CATALOG_PATH)


def load_catalog() -> ProductCatalog | None:
    bootstrap_catalog()
    from app.modules.products.factory import get_product_service

    return get_product_service().catalog()


def safe_upload_name(filename: str) -> str:
    name = secure_filename(filename)
    suffix = Path(filename).suffix.lower()
    if not name:
        return f"upload-{datetime.now().strftime('%Y%m%d%H%M%S')}{suffix}"
    if suffix and not Path(name).suffix:
        return f"{name}{suffix}"
    return name


def user_file_label() -> str:
    user = getattr(g, "user", None)
    if not user:
        return "anonymous"
    username = str(user["username"] if "username" in user.keys() else "").strip()
    label = secure_filename(username)
    if label:
        return label
    user_id = str(user["id"] if "id" in user.keys() else "").strip()
    return f"user{user_id}" if user_id else "user"


def user_dir_slug() -> str:
    user = getattr(g, "user", None)
    if not user:
        return "anonymous"
    user_id = str(user["id"] if "id" in user.keys() else "").strip() or "0"
    return f"u{user_id}-{user_file_label()}"


def user_upload_dir(*, create: bool = True) -> Path:
    path = UPLOAD_DIR / user_dir_slug()
    if create:
        path.mkdir(parents=True, exist_ok=True)
    return path


def user_output_dir(*, create: bool = True) -> Path:
    path = OUTPUT_DIR / user_dir_slug()
    if create:
        path.mkdir(parents=True, exist_ok=True)
    return path


def user_upload_path(filename: str, prefix: str = "") -> Path:
    safe_name = safe_upload_name(filename)
    label = user_file_label()
    timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    prefix_text = f"{prefix}-" if prefix else ""
    # Distinct names may collapse to the same ASCII basename after sanitization.
    # Retain the prefix (retention policy) and suffix, including compound .tar.gz.
    stem = f"{prefix_text}{timestamp}-{uuid4().hex}-{label}-"
    return user_upload_dir() / f"{stem}{safe_name[-(240 - len(stem)):]}"


def clean_original_filename(filename: str, fallback_suffix: str = "") -> str:
    name = Path(filename or "").name.replace("/", "").replace("\\", "").strip()
    if not name:
        name = f"source{fallback_suffix}"
    if fallback_suffix and not Path(name).suffix:
        name = f"{name}{fallback_suffix}"
    return name


def result_output_path(original_filename: str, fallback_suffix: str = "", output_dir: Path | None = None) -> Path:
    source_name = clean_original_filename(original_filename, fallback_suffix=fallback_suffix)
    destination = output_dir or user_output_dir()
    destination.mkdir(parents=True, exist_ok=True)
    prefix = f"re{datetime.now().strftime('%y%m%d')}-{user_file_label()}-"
    candidate = destination / f"{prefix}{source_name}"
    if not candidate.exists():
        return candidate

    stem = Path(source_name).stem
    suffix = Path(source_name).suffix
    counter = 2
    while True:
        numbered = destination / f"{prefix}{stem}_{counter}{suffix}"
        if not numbered.exists():
            return numbered
        counter += 1


def user_output_dirs() -> tuple[Path, ...]:
    """The immutable account ID owns every historical label, including names later reassigned."""
    current = user_output_dir(create=False)
    user = getattr(g, "user", None)
    if not user or "id" not in user.keys() or not OUTPUT_DIR.is_dir():
        return (current,)
    prefix = f"u{int(user['id'])}-"
    return tuple(path for path in OUTPUT_DIR.iterdir()
                 if path.name.startswith(prefix) and not path.is_symlink() and path.is_dir())


def user_recent_outputs(pattern: str = "*", limit: int | None = 8) -> list[Path]:
    files = (path for directory in user_output_dirs() for path in directory.rglob(pattern)
             if path.is_file() and not path.is_symlink())
    return sorted(files, key=lambda path: path.stat().st_mtime, reverse=True)[:limit]


def all_recent_outputs(pattern: str = "*", limit: int | None = 8) -> list[Path]:
    if not OUTPUT_DIR.exists():
        return []
    files = [path for path in OUTPUT_DIR.rglob(pattern) if path.is_file()]
    return sorted(files, key=lambda path: path.stat().st_mtime, reverse=True)[:limit]


def download_name(path: Path) -> str:
    resolved = path.resolve()
    output_root = OUTPUT_DIR.resolve()
    if output_root in resolved.parents:
        return resolved.relative_to(output_root).as_posix()
    return path.name


def unique_prefixed_path(directory: Path, filename: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    candidate = directory / filename
    if not candidate.exists():
        return candidate
    stem = candidate.stem
    suffix = candidate.suffix
    counter = 2
    while True:
        numbered = directory / f"{stem}_{counter}{suffix}"
        if not numbered.exists():
            return numbered
        counter += 1


def column_display(index: int) -> str:
    label = ""
    index += 1
    while index:
        index, remainder = divmod(index - 1, 26)
        label = chr(65 + remainder) + label
    return label
