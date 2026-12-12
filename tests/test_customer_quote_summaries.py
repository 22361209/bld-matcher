from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from app.database import connect
from app.modules.customers.infrastructure import QuoteCustomerReader
from app.modules.customers.service import CustomerService
from app.modules.quotes.repository import CUSTOMER_SUMMARY_BATCH_SIZE, SQLiteQuoteRepository, SQLiteQuoteUnitOfWork
from app.modules.quotes.service import QuoteService


class CustomerQuoteSummariesTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.database = Path(directory.name) / "customer-quote-summary.sqlite3"
        self.queries: list[str] = []

        def traced_connection(path):
            connection = connect(path)
            connection.set_trace_callback(self.queries.append)
            return connection

        self.quotes = QuoteService(
            lambda: SQLiteQuoteUnitOfWork(self.database, connection_factory=traced_connection),
            object(),
            object(),
            object(),
            object(),
        )
        self.customers = CustomerService(lambda: connect(self.database), QuoteCustomerReader(lambda: self.quotes))

    def seed(self, customers, quotes):
        with connect(self.database) as connection:
            connection.executemany(
                "INSERT INTO customers (id, name, sync_id) VALUES (?, ?, ?)",
                [(cid, name, f"customer-{cid}") for cid, name in customers],
            )
            connection.executemany(
                """
                INSERT INTO quote_records (
                    customer_id, customer_name, quote_no, bld_no, product_model,
                    quote_date, currency, sync_id, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'CNY', ?, '2026-12-01', '2026-12-01')
                """,
                [(*row, f"quote-{number}") for number, row in enumerate(quotes)],
            )
            connection.commit()

    def test_mixed_legacy_and_linked_rows_deduplicate_together_without_crossing_customers(self):
        customers = [(1, "Acme"), (2, "雪豹"), (3, "无报价")]
        self.seed(
            customers,
            [
                (1, "改名前的名称", "Q-SHARED", "A", "原型号", "2026-12-01"),
                (None, "aCMe", "Q-SHARED", "", "A", "2026-12-02"),
                (None, "ACME", "", "B", "B", "2026-12-03"),
                (None, "ACME", "", "", "C", "2026-12-04"),
                (2, "Acme", "Q-OTHER", "D", "D", "2026-12-06"),
                (None, "雪豹", "Q-SNOW", "E", "E", "2026-12-05"),
                (None, "ACME ", "Q-SPACE", "X", "X", "2026-12-30"),
            ],
        )
        actual = self.quotes.customer_summaries(customers)
        self.assertEqual(
            actual,
            {
                1: {"quote_count": 3, "product_count": 3, "latest_quote_date": "2026-12-04"},
                2: {"quote_count": 2, "product_count": 2, "latest_quote_date": "2026-12-06"},
                3: {"quote_count": 0, "product_count": 0, "latest_quote_date": ""},
            },
        )
        with connect(self.database) as connection:
            repository = SQLiteQuoteRepository(connection)
            # Keep the original single-customer query as the reference for mixed inputs.
            for selected in (customers, [(1, "旧名"), *customers], [(1, "Acme"), (99, "acme")]):
                expected = {cid: repository.customer_summary(cid, name) for cid, name in selected}
                self.assertEqual(self.quotes.customer_summaries(selected), expected)

        self.queries.clear()
        self.assertEqual(self.quotes.customer_summaries([]), {})
        self.assertEqual(self.queries, [])
        self.assertEqual(self.quotes.customer_summaries(customers[:1]), {1: actual[1]})
        self.assertEqual(len(self.queries), 1)

    def test_customer_list_queries_once_per_chunk_including_the_last_partial_chunk(self):
        count = 2 * CUSTOMER_SUMMARY_BATCH_SIZE + 1
        customers = [(cid, f"Account {cid}") for cid in range(1, count + 1)]
        self.seed(customers, [(cid, name.upper(), f"Q-{cid}", f"K-{cid}", "", "2026-12-01") for cid, name in customers])
        for legacy in (False, True):
            if legacy:
                with connect(self.database) as connection:
                    connection.execute("UPDATE quote_records SET customer_id = NULL WHERE id % 2 = 1")
                    connection.commit()
            with self.subTest(legacy=legacy):
                self.queries.clear()
                rows = self.customers.list_summaries()
                self.assertEqual(len(rows), count)
                self.assertTrue(all(row.quote_count == row.quoted_product_count == 1 for row in rows))
                self.assertEqual(len(self.queries), 4)  # one indexed legacy check plus three grouped queries
