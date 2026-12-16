"""Permissions for an entire business package, including implicitly added BOM tables."""
from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass

from app.platform.permissions import PERMISSION_BY_KEY

from ._schema import BOM_DATASETS, DATASETS, DELETION_PERMISSIONS


# No default access for newly introduced datasets. Reads are required on every operation.
READ = {
    "customers": ("view_customers",),
    "products": ("view_products", "view_catalog_prices"),
    "product_options": ("view_products", "view_catalog_prices"),
    "quotes": ("view_customer_prices",),
    "tubes": ("manage_tube_items",),
    "materials": ("manage_material_items",),
    "costing": ("view_cost_details",),
    "development": ("view_development", "view_development_files"),
}
WRITE = {
    "customers": (),
    "products": ("edit_products", "edit_catalog_prices"),
    "product_options": (),  # Only an actual option write requires management rights.
    "quotes": (),
    "tubes": (),
    "materials": (),
    "costing": ("manage_costs",),
    "development": ("edit_development",),
}
ROW_RIGHTS = {
    "customers": ("add_customers", "edit_customers"),
    "quotes": ("add_customer_prices", "edit_customer_prices"),
    "product_options": ("manage_product_options", "manage_product_options"),
}
DRAWING_RIGHTS = {"drawings": "view_product_drawings", "material_drawings": "view_material_drawings"}


class SyncPermissionError(ValueError):
    """A missing permission prevents use of the entire package."""


@dataclass(frozen=True, slots=True)
class SyncAccess:
    granted: frozenset[str]

    def allows(self, key: str, *, write: bool = False) -> bool:
        key = "materials" if key in BOM_DATASETS else key
        if "sync_product_data" not in self.granted or key not in READ or not self.granted.issuperset(READ[key]):
            return False
        if not write:
            return True
        # Row-level rights are checked inside the transaction. Unchanged rows need no write right.
        return key in WRITE and self.granted.issuperset(WRITE[key])

    def row_denial(self, key: str, *, new: bool, identity_changed: bool) -> str:
        if key not in ROW_RIGHTS:
            return ""
        required = [ROW_RIGHTS[key][0 if new else 1]]
        if identity_changed:
            required.append("change_customer_identity")
        return "、".join(PERMISSION_BY_KEY[permission].label for permission in required if permission not in self.granted)

    def require(self, permission: str) -> None:
        if permission not in self.granted:
            raise SyncPermissionError(f"缺少「{PERMISSION_BY_KEY[permission].label}」权限，整包操作已取消。")

    def check(self, datasets: Collection[str], media: Collection[str], *, write: bool = False) -> None:
        self.require("sync_product_data")
        for item, permission in DRAWING_RIGHTS.items():
            if item in media:
                self.require(permission)
        for key in datasets:
            if not self.allows(key, write=write):
                label = DATASETS[key][2]
                action = "导入" if write else "查看"
                raise SyncPermissionError(f"没有{label}的{action}权限，整包操作已取消。")

    def deletions(self) -> set[str]:
        return {key for key, right in DELETION_PERMISSIONS.items() if right in self.granted and self.allows(key, write=True)}
