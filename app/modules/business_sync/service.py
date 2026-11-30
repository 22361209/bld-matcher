from __future__ import annotations

from collections.abc import Collection
from pathlib import Path

from ._date_changes import DateRange, Selection

from .infrastructure import BusinessSyncRepository


class BusinessSyncService:
    def __init__(self, repository: BusinessSyncRepository) -> None:
        self.repository = repository

    def export(
        self,
        *,
        output_path: Path,
        selected: tuple[str, ...],
        actor: str,
        include_drawings: bool = False,
        include_images: bool = False,
        include_material_drawings: bool = False,
        date_range: DateRange | None = None,
    ) -> Path:
        return self.repository.export(
            output_path=output_path,
            selected=selected,
            date_range=date_range,
            include_drawings=include_drawings,
            include_images=include_images,
            include_material_drawings=include_material_drawings,
            actor=actor,
        )

    def preview(self, package_path: Path, *, permitted_deletions: Collection[str] = ()) -> dict[str, object]:
        return self.repository.preview(package_path, permitted_deletions=permitted_deletions)

    def apply(
        self,
        package_path: Path,
        *,
        backup_path: Path,
        actor: str,
        expected_token: str,
        selected_conflicts: dict[str, set[str]] | None = None,
        customer_mappings: dict[str, str | None] | None = None,
        include_drawings: bool = False,
        include_images: bool = False,
        include_material_drawings: bool = False,
        deactivate_local_only: bool = False,
        selected_deletions: Selection | None = None,
        permitted_deletions: Collection[str] = (),
    ) -> dict[str, dict[str, int]]:
        return self.repository.apply(
            package_path,
            backup_path=backup_path,
            actor=actor,
            expected_token=expected_token,
            selected_conflicts=selected_conflicts or {},
            customer_mappings=customer_mappings,
            include_drawings=include_drawings,
            include_images=include_images,
            include_material_drawings=include_material_drawings,
            deactivate_local_only=deactivate_local_only,
            selected_deletions=selected_deletions or {},
            permitted_deletions=permitted_deletions,
        )
