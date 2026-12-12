"""Compensate product image, thumbnail and PDF changes until SQLite commits."""
from __future__ import annotations

import logging
import sqlite3
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from uuid import uuid4


logger = logging.getLogger(__name__)


class ProductMediaTransaction:
    """Register undo actions only after each move actually succeeds."""

    def __init__(self) -> None:
        self._undo = ExitStack()
        self._obsolete_thumbnails: list[Path] = []

    def archive(self, source: Path, destination: Path) -> None:
        if not destination.parent.exists():
            destination.parent.mkdir(parents=True)
            self._undo.callback(destination.parent.rmdir)
        source.replace(destination)
        self._undo.callback(destination.replace, source)

    def preserve_thumbnail(self, source: Path) -> None:
        backup = source.with_name(f".{source.name}.{uuid4().hex}.replaced")
        source.replace(backup)
        self._undo.callback(backup.replace, source)
        self._obsolete_thumbnails.append(backup)

    def publish(self, temporary: Path, destination: Path) -> None:
        temporary.replace(destination)
        self._undo.callback(destination.unlink, missing_ok=True)

    def rollback(self) -> None:
        self._undo.close()

    def finalize(self) -> None:
        self._undo.pop_all()
        for backup in self._obsolete_thumbnails:
            try:
                backup.unlink(missing_ok=True)
            except OSError:
                logger.exception("Could not clean up replaced product thumbnail after commit")
        self._obsolete_thumbnails.clear()


@contextmanager
def media_write(
    connection: sqlite3.Connection, *, commit: bool, transaction: ProductMediaTransaction | None,
) -> Iterator[ProductMediaTransaction]:
    """Join a product edit or manage a single standalone file operation."""
    if transaction is not None:
        if commit:
            raise ValueError("产品媒体事务由外层统一提交。")
        yield transaction
        return
    files = ProductMediaTransaction()
    try:
        yield files
        if commit:
            connection.commit()
    except BaseException:
        try:
            files.rollback()
        finally:
            if commit:
                connection.rollback()
        raise
    files.finalize()
