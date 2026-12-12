from __future__ import annotations

import sqlite3
from pathlib import Path

from app.config import (
    DRAWING_ARCHIVE_DIR,
    DRAWING_PDF_DIR,
    PRODUCT_IMAGE_ARCHIVE_DIR,
    PRODUCT_IMAGE_DIR,
)
from app.drawings import drawing_storage_name, product_drawing_path, safe_filename_part
from app.product_media import (
    PRODUCT_IMAGE_DATA_PREFIX,
    image_slot_field,
    product_image_storage_name,
    product_image_thumb_path,
    resolve_product_image_path,
)


class ProductRenameMediaTransaction:
    """Rename product media immediately and reverse completed moves on failure."""

    def __init__(self, old_bld_no: str, new_bld_no: str, product_row: sqlite3.Row) -> None:
        self.old_bld_no = old_bld_no
        self.new_bld_no = new_bld_no
        self.product_row = product_row
        self.moves: list[tuple[Path, Path]] = []
        self.completed: list[tuple[Path, Path]] = []
        self.rolled_back = False

    def _plan(self) -> list[tuple[Path, Path]]:
        moves: list[tuple[Path, Path]] = []
        old_safe = safe_filename_part(self.old_bld_no, "product")
        new_safe = safe_filename_part(self.new_bld_no, "product")

        for slot in range(1, 6):
            field = image_slot_field(slot)
            reference = str(self.product_row[field] or "") if field in self.product_row.keys() else ""
            if not reference.startswith(PRODUCT_IMAGE_DATA_PREFIX):
                continue
            source = resolve_product_image_path(reference[len(PRODUCT_IMAGE_DATA_PREFIX) :])
            if source is None:
                continue
            target_name = product_image_storage_name(self.new_bld_no, source.suffix, slot)
            target = PRODUCT_IMAGE_DIR / target_name
            moves.append((source, target))
            thumb_source = product_image_thumb_path(source.name)
            if thumb_source is not None and thumb_source.exists():
                thumb_target = product_image_thumb_path(target_name)
                if thumb_target is not None:
                    moves.append((thumb_source, thumb_target))

        source_drawing = product_drawing_path(self.product_row)
        if source_drawing is not None:
            target_drawing = DRAWING_PDF_DIR / drawing_storage_name(self.new_bld_no)
            moves.append((source_drawing, target_drawing))

        old_image_archive = PRODUCT_IMAGE_ARCHIVE_DIR / old_safe
        new_image_archive = PRODUCT_IMAGE_ARCHIVE_DIR / new_safe
        if old_image_archive.exists():
            moves.append((old_image_archive, new_image_archive))

        old_drawing_archive = DRAWING_ARCHIVE_DIR / old_safe
        new_drawing_archive = DRAWING_ARCHIVE_DIR / new_safe
        if old_drawing_archive.exists():
            moves.append((old_drawing_archive, new_drawing_archive))

        return moves

    def begin(self) -> None:
        self.moves = self._plan()
        for source, target in self.moves:
            if target.exists():
                raise FileExistsError(f"目标文件已存在，无法重命名：{target}")
            target.parent.mkdir(parents=True, exist_ok=True)
            source.replace(target)
            self.completed.append((source, target))

    def rollback(self) -> None:
        if self.rolled_back:
            return
        for source, target in reversed(self.completed):
            if target.exists():
                target.replace(source)
        self.rolled_back = True

    def finalize(self) -> None:
        pass
