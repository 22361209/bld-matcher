from collections.abc import Mapping

from app.platform.record_revision import record_revision

from .specification import editable_spec


def material_revision(row: Mapping[str, object]) -> str:
    computed = {"scrap_weight", "scrap_percent", "unit_weight"}
    snapshot = {key: value for key, value in row.items() if key not in computed}
    # A rounded label submitted by a pre-upgrade form must not be interpreted
    # as an explicit change from the exact value now shown by the editor.
    return record_revision({"item": snapshot, "exact_spec": True})


def material_edit_fields(row: Mapping[str, object]) -> dict:
    return {"item": dict(row, spec_text=editable_spec(row)), "revision": material_revision(row)}
