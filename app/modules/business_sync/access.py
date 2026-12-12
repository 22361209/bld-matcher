from pathlib import Path

from app.platform.permissions import ALL_PERMISSION_KEYS
from app.security import can

from ._authorization import SyncAccess, SyncPermissionError as SyncPermissionError
from ._package_archive import package_contents
from ._schema import DATASETS


def current_access() -> SyncAccess:
    return SyncAccess(frozenset(key for key in ALL_PERMISSION_KEYS if can(key)))


def permitted_datasets(*, write: bool = False) -> dict:
    access = current_access()
    return {key: value for key, value in DATASETS.items() if access.allows(key, write=write)}


def require_package_access(path: Path, *, write: bool = False) -> None:
    access = current_access()
    access.require("sync_product_data")
    access.check(*package_contents(path), write=write)
