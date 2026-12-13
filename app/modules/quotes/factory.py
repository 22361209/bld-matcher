from __future__ import annotations

from pathlib import Path

from app.config import DB_PATH

from .infrastructure import (
    ContractDocumentDirectoryAdapter,
    CustomerDirectoryAdapter,
    CustomerDrawingDirectoryAdapter,
    ExcelQuoteImportAdapter,
    FileImportLockAdapter,
    ProductCatalogAdapter,
)
from .repository import SQLiteQuoteUnitOfWork
from .service import QuoteService


def get_quote_service(*, import_dir: Path | None = None) -> QuoteService:
    return QuoteService(
        lambda: SQLiteQuoteUnitOfWork(DB_PATH),
        ExcelQuoteImportAdapter(import_dir),
        FileImportLockAdapter(),
        ProductCatalogAdapter(),
        CustomerDirectoryAdapter(),
        ContractDocumentDirectoryAdapter(),
        CustomerDrawingDirectoryAdapter(),
    )
