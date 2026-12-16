from __future__ import annotations

import sqlite3
from functools import lru_cache
from pathlib import Path

from werkzeug.datastructures import FileStorage

from .domain import ProductFilters, ProductRecord, item_filter_key
from .option_labels import OptionLabels, load_option_labels


class ProductRepositoryContext:
    """Typed collaboration surface shared by the repository responsibility mixins."""

    connection: sqlite3.Connection
    database_path: Path
    _read_labels: OptionLabels | None = None

    def _catalog_labels(self) -> OptionLabels:
        """Share one lookup across counts, filtering, rendering and exports in a read unit of work."""
        if self._read_labels is None:
            labels = load_option_labels(self.connection)

            def brand_keys(series: str) -> str:
                return "\n".join(labels.brand_keys(series))

            def status_key(status: str) -> str:
                return labels.key("product_status", status)

            def item_label(item: str, item_zh: str, language: str) -> str:
                return item_filter_key(labels.item(item, item_zh, language))

            def status_label(status: str, language: str) -> str:
                return labels.status(status, language, multiline=False)

            # The same handful of terms occur on many rows. Cache within this connection only.
            for name, arity, fn in (
                ("PRODUCT_BRAND_KEYS", 1, brand_keys),
                ("PRODUCT_STATUS_KEY", 1, status_key),
                ("PRODUCT_BRANDS", 2, labels.brands),
                ("PRODUCT_ITEM_LABEL", 3, item_label),
                ("PRODUCT_STATUS_LABEL", 2, status_label),
            ):
                self.connection.create_function(name, arity, lru_cache(maxsize=512)(fn), deterministic=True)
            self._read_labels = labels
        return self._read_labels

    def _rows(
        self,
        filters: ProductFilters,
        *,
        limit: int | None,
        offset: int = 0,
        sort_by: str = "bld",
    ) -> list[sqlite3.Row]:
        raise NotImplementedError

    def get(self, product_id: int) -> ProductRecord | None:
        raise NotImplementedError

    def get_by_bld(self, bld_no: str) -> ProductRecord | None:
        raise NotImplementedError

    def backup_database(self, target_path: Path) -> None:
        raise NotImplementedError

    def begin_media_write(self) -> None:
        raise NotImplementedError

    def delete_drawing(self, product_id: int, *, actor: str) -> ProductRecord:
        raise NotImplementedError

    def save_image(self, product_id: int, file: object, *, slot: int, actor: str) -> ProductRecord:
        raise NotImplementedError

    def save_drawing(self, product_id: int, file: object, *, actor: str) -> ProductRecord:
        raise NotImplementedError

    def _save_product_drawing(
        self,
        connection: sqlite3.Connection,
        product: sqlite3.Row,
        file: FileStorage,
        *,
        commit: bool,
    ) -> Path:
        raise NotImplementedError

    def _log_event(
        self,
        connection: sqlite3.Connection,
        action: str,
        target_type: str,
        target_key: str,
        detail: str = "",
        actor: str = "",
    ) -> None:
        raise NotImplementedError
