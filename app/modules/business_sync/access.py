from pathlib import Path

from app.security import can

from ._package_archive import package_contents
from ._schema import DATASETS, DELETION_PERMISSIONS


def development_access(*, write: bool = False) -> bool:
    return can("view_development") and can("view_development_files") and (not write or can("edit_development"))


def costing_access(*, write: bool = False) -> bool:
    return can("view_cost_details") and (not write or can("manage_costs"))


def catalog_access(*, write: bool = False) -> bool:
    return can("edit_catalog_prices" if write else "view_catalog_prices")


def permitted_datasets(*, write: bool = False) -> dict:
    checks = {"products": catalog_access, "development": development_access, "costing": costing_access}
    return {key: value for key, value in DATASETS.items() if key not in checks or checks[key](write=write)}


def can_access_package(path: Path, *, write: bool = False) -> bool:
    if not can("sync_product_data"):
        return False
    datasets, drawings = package_contents(path)
    return (not drawings or can("view_product_drawings")) and set(datasets).issubset(permitted_datasets(write=write))


def permitted_deletions() -> set[str]:
    return {key for key, permission in DELETION_PERMISSIONS.items() if can(permission)}
