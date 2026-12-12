from collections.abc import Mapping

from app.platform.record_revision import record_revision


def material_revision(row: Mapping[str, object]) -> str:
    computed = {"scrap_weight", "scrap_percent", "unit_weight"}
    return record_revision({key: value for key, value in row.items() if key not in computed})
