from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.database import connect
from app.modules.products import repository_queries
from app.modules.products.repository import SQLiteProductUnitOfWork
from app.modules.products.service import ProductService


class _Repository:
    def __init__(self) -> None:
        self.version = (1, "2026-07-20 10:00", 0, "", (1, 1), (0, 0), (0, 0))
        self.snapshots = 0

    def catalog_version(self) -> tuple[object, ...]:
        return self.version

    def catalog_snapshot(self) -> tuple[tuple[object, ...], list[dict], dict[str, str], set[str]]:
        self.snapshots += 1
        return self.version, [{"BLD NO.": "K-CACHE", "OE NO.1": "CACHE-OE"}], {}, set()


class _UnitOfWork:
    def __init__(self, repository: _Repository) -> None:
        self.repository = repository

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback) -> None:
        return None


class ProductCatalogCacheTests(unittest.TestCase):
    def test_excel_only_bootstraps_before_first_product_even_after_restart_and_workbook_change(self) -> None:
        from openpyxl import Workbook
        from app.modules.products import persistence

        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "db.sqlite3"
            path = Path(directory) / "catalog.xlsx"
            workbook = Workbook()
            sheet = workbook.active
            sheet.append(["BLD NO.", "ITEM", "OE NO.1"])
            sheet.append(["K9198", "Arm", "123"])
            workbook.save(path)
            with patch.object(persistence, "_BOOTSTRAPPED_SOURCES", set()):
                persistence.bootstrap_from_excel(database, path)
                with connect(database) as connection:
                    self.assertEqual(connection.execute("SELECT bld_no FROM products").fetchone()[0], "K9198")
                    connection.execute("DELETE FROM products")
            with patch.object(persistence, "_BOOTSTRAPPED_SOURCES", set()):
                persistence.bootstrap_from_excel(database, path)
                sheet.cell(2, 1).value = "K9201"
                workbook.save(path)
                workbook.close()
                persistence.bootstrap_from_excel(database, path)
                with connect(database) as connection:
                    self.assertEqual(connection.execute("SELECT COUNT(*) FROM products").fetchone()[0], 0)

    def test_concurrent_price_change_cannot_publish_old_rows_under_the_new_version(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "catalog.sqlite3"
            reader = ProductService(lambda: SQLiteProductUnitOfWork(database), lambda: None, lambda: {})
            writer = ProductService(reader.unit_of_work_factory, reader.bootstrap_port, reader.legacy_alias_port)
            product = writer.save({"bld_no": "K6009A", "price_cny": 100}, actor="tester")
            read_rows = repository_queries.rows_for_catalog
            snapshots = []

            def reprice_after_read(connection):
                self.assertTrue(connection.in_transaction)
                rows, aliases = read_rows(connection)
                snapshots.append(rows[0]["price_cny"])
                if len(snapshots) == 1:
                    writer.update_price(product.id, price_cny=170, expected_updated_at=product.updated_at, actor="tester")
                return rows, aliases

            # Keeping a connection open prevents the last connection's WAL cleanup masking a bad cache key.
            with connect(database), patch.object(repository_queries, "rows_for_catalog", side_effect=reprice_after_read):
                first = reader.catalog()
                self.assertEqual(first.by_bld["K6009A"]["price_cny"], 170)
                self.assertIs(reader.catalog(), first)
                self.assertEqual(snapshots, [100, 170])

    def test_continuous_writes_bound_retries_without_caching_a_stale_snapshot(self) -> None:
        repository = _Repository()
        service = ProductService(lambda: _UnitOfWork(repository), lambda: None, lambda: {})
        snapshot = repository.catalog_snapshot

        def changed_after_snapshot():
            result = snapshot()
            repository.version = (repository.snapshots + 1,)
            return result

        with patch.object(repository, "catalog_snapshot", side_effect=changed_after_snapshot):
            transient = service.catalog()
        self.assertEqual(repository.snapshots, 3)
        refreshed = service.catalog()
        self.assertIsNot(refreshed, transient)
        self.assertIs(service.catalog(), refreshed)
        self.assertEqual(repository.snapshots, 4)

    def test_catalog_warmup_is_read_only_and_regular_access_still_bootstraps(self) -> None:
        repository = _Repository()
        bootstrap_calls: list[bool] = []
        service = ProductService(
            lambda: _UnitOfWork(repository),
            lambda: bootstrap_calls.append(True),
            lambda: {},
        )

        warmed = service.warm_catalog()

        self.assertIsNotNone(warmed)
        self.assertEqual(bootstrap_calls, [])
        self.assertEqual(repository.snapshots, 1)

        self.assertIs(service.catalog(), warmed)
        self.assertEqual(bootstrap_calls, [True])
        self.assertEqual(repository.snapshots, 1)

    def test_catalog_reuses_cached_rows_when_version_is_unchanged(self) -> None:
        repository = _Repository()
        service = ProductService(lambda: _UnitOfWork(repository), lambda: None, lambda: {})

        first = service.catalog()
        second = service.catalog()

        self.assertIs(first, second)
        self.assertEqual(repository.snapshots, 1)

        repository.version = (2, "2026-07-20 10:01", 0, "", (2, 2), (0, 0), (0, 0))
        service.catalog()
        self.assertEqual(repository.snapshots, 2)


if __name__ == "__main__":
    unittest.main()
