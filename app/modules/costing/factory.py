from __future__ import annotations

from functools import lru_cache

from app.config import DB_PATH, UPLOAD_DIR

from .service import CostingService
from .parts_service import PartsService
from .repository import SQLiteCostingUnitOfWork
from .transfer_preview_service import CostingTransferPreviewService
from .transfer_service import CostingTransferService


@lru_cache(maxsize=1)
def get_costing_service() -> CostingService:
    return CostingService(DB_PATH)


def costing_writer(transaction: object) -> CostingService:
    return CostingService(DB_PATH, unit_of_work_factory=lambda write: SQLiteCostingUnitOfWork(
        DB_PATH, write=write, transaction=transaction,
    ))


def parts_service(transaction=None) -> PartsService:
    return PartsService(DB_PATH, transaction=transaction)


def get_transfer_previews(secret: str) -> CostingTransferPreviewService:
    return CostingTransferPreviewService(CostingTransferService(DB_PATH), UPLOAD_DIR / "costing", secret)
