from __future__ import annotations

from functools import lru_cache

from app.config import DB_PATH, UPLOAD_DIR

from .service import CostingService
from .transfer_preview_service import CostingTransferPreviewService
from .transfer_service import CostingTransferService


@lru_cache(maxsize=1)
def get_costing_service() -> CostingService:
    return CostingService(DB_PATH)


def get_transfer_previews(secret: str) -> CostingTransferPreviewService:
    return CostingTransferPreviewService(CostingTransferService(DB_PATH), UPLOAD_DIR / "costing", secret)
