from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Protocol, Self

from app.matcher import ProductCatalog


class InquiryRepository(Protocol):
    def audit(self, action: str, target_type: str, target_key: str, detail: str, *, actor: str) -> None: ...

    def build_drawings(self, rows: list[dict], output_path: Path) -> dict: ...


class InquiryUnitOfWork(Protocol):
    @property
    def repository(self) -> InquiryRepository: ...

    def join(self, transaction) -> Self: ...

    def __enter__(self) -> Self: ...

    def __exit__(self, exc_type, exc, traceback) -> None: ...

    def commit(self) -> None: ...


InquiryUnitOfWorkFactory = Callable[[], InquiryUnitOfWork]


class CatalogProvider(Protocol):
    def catalog(self) -> ProductCatalog | None: ...
