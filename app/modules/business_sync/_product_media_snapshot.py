"""Freeze only selected product files while edits are excluded, before compression."""
from __future__ import annotations

import shutil
from pathlib import Path

from app.database import connect
from app.product_image_processing import PRODUCT_IMAGE_LARGE_MAX_BYTES

from ._product_drawings import product_drawing_sources
from ._product_image_transfer import selected_image_sources
from ._schema import MAX_MEDIA_FILE_SIZE, MAX_PACKAGE_TOTAL_SIZE


def stage_product_media(
    database_path: Path, rows: list[dict[str, object]], staging: Path, *,
    image_dir: Path | None, drawing_dir: Path | None,
) -> tuple[dict[str, str], int]:
    if image_dir is None and drawing_dir is None:
        return {}, 0
    size = 0

    def stage(source: Path, target: Path, limit: int) -> None:
        nonlocal size
        stat = source.stat()
        if source.is_symlink() or stat.st_nlink > 1 or not source.is_file():
            raise ValueError(f"产品媒体 {source.name} 不是可安全导出的普通文件。")
        size += stat.st_size
        if stat.st_size > limit or size > MAX_PACKAGE_TOTAL_SIZE:
            raise ValueError("产品图片或图纸超出业务数据包大小限制。")
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)

    with connect(database_path) as connection:
        # A save may have committed since the shared database snapshot. Verify
        # all selected fields, including references that are omitted on the wire.
        connection.execute("BEGIN IMMEDIATE")
        for row in rows:
            local = connection.execute("SELECT * FROM products WHERE bld_no=?", (row["bld_no"],)).fetchone()
            if local is None or any(local[k] != v for k, v in row.items() if k not in ("change_at", "change_kind")):
                raise ValueError("导出期间产品资料、图片或图纸发生变化，请重新导出。")
        if image_dir is not None and image_dir.is_dir():
            for source in selected_image_sources(rows, image_dir):
                stage(source, staging / "product_images" / source.name, PRODUCT_IMAGE_LARGE_MAX_BYTES)
        if drawing_dir is not None:
            files, identities, omitted = product_drawing_sources(connection, rows, drawing_dir)
            for relative, source in files.items():
                stage(source, staging / "drawings" / relative, MAX_MEDIA_FILE_SIZE)
            return identities, omitted
    return {}, 0
