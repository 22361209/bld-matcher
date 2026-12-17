from __future__ import annotations

import sqlite3
from collections.abc import Callable
from pathlib import Path
from types import TracebackType

from app.database import connect
from app.drawings import build_drawings_zip
from app.platform.audit_store import log_event


class SQLiteInquiryRepository:
    def __init__(self, connection: sqlite3.Connection) -> None:
        self.connection = connection

    def audit(
        self,
        action: str,
        target_type: str,
        target_key: str,
        detail: str,
        *,
        actor: str,
    ) -> None:
        log_event(self.connection, action, target_type, target_key, detail, actor=actor)

    def build_drawings(self, rows: list[dict], output_path: Path) -> dict:
        return build_drawings_zip(self.connection, rows, output_path)


ConnectionFactory = Callable[[Path], sqlite3.Connection]


class SQLiteInquiryUnitOfWork:
    def __init__(self, database_path: Path, *, connection_factory: ConnectionFactory = connect) -> None:
        self.database_path = database_path
        self.connection_factory = connection_factory
        self.connection: sqlite3.Connection | None = None
        self.repository: SQLiteInquiryRepository
        self._committed = False

    def join(self, transaction: sqlite3.Connection) -> SQLiteInquiryUnitOfWork:
        if not transaction.in_transaction:
            raise RuntimeError("Expected active inquiry transaction")
        self.repository = SQLiteInquiryRepository(transaction)
        return self

    def __enter__(self) -> SQLiteInquiryUnitOfWork:
        self.connection = self.connection_factory(self.database_path)
        self.repository = SQLiteInquiryRepository(self.connection)
        self._committed = False
        return self

    def commit(self) -> None:
        if self.connection is None:
            raise RuntimeError("Inquiry unit of work is not active.")
        self.connection.commit()
        self._committed = True

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        if self.connection is None:
            return
        if exc_type is not None or not self._committed:
            self.connection.rollback()
        self.connection.close()
        self.connection = None
