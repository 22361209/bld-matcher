"""Shared media naming rules, independent of the live runtime configuration."""
from __future__ import annotations

import re
import unicodedata


PRODUCT_IMAGE_DATA_PREFIX = "data_product_images/"
IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp"}
IMAGE_SLOT_FIELDS = ("image_path", "image_path_2", "image_path_3", "image_path_4", "image_path_5")
INVALID_FILENAME_CHARS = r'[\\/:*?"<>|\r\n]+'


def media_name_key(name: str) -> str:
    """Portable identity across case-sensitive and Unicode-normalizing filesystems."""
    return unicodedata.normalize("NFC", name).casefold()


def safe_filename_part(value: object, fallback: str = "file") -> str:
    text = "" if value is None else str(value)
    text = re.sub(INVALID_FILENAME_CHARS, "_", text)
    text = re.sub(r"\s+", " ", text).strip(" ._")
    return (text[:120].strip(" ._") or fallback)


def drawing_storage_name(bld_no: object) -> str:
    return f"{safe_filename_part(bld_no, 'drawing')}.pdf"
