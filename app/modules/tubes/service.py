from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal, ROUND_HALF_EVEN
from pathlib import Path
from typing import cast

from app.modules.exact_money import fraction, quantize

from .domain import tolerance_only
from .importer import load_tube_rows


class TubeService:
    def __init__(self, unit_of_work_factory) -> None:
        self.unit_of_work_factory = unit_of_work_factory

    def list_items(self, *, filters: Mapping[str, object], limit: int, offset: int) -> dict[str, object]:
        with self.unit_of_work_factory() as unit_of_work:
            raw_inner_tolerance_options = unit_of_work.repository.value_counts("inner_diameter_tolerance")
            expanded_filters = dict(filters)
            selected_inner_tolerances = tuple(
                str(value) for value in cast(tuple[object, ...], filters.get("inner_tolerances", ()))
            )
            if selected_inner_tolerances:
                selected = set(selected_inner_tolerances)
                expanded_filters["inner_tolerances"] = tuple(
                    str(option["value"])
                    for option in raw_inner_tolerance_options
                    if tolerance_only(option["value"]) in selected
                ) or (None,)
            total = unit_of_work.repository.count(filters=expanded_filters)
            records = unit_of_work.repository.list(filters=expanded_filters, limit=limit, offset=offset)
            counts = unit_of_work.repository.type_counts()
            blank_length_options = unit_of_work.repository.value_counts("blank_length_text")
            inner_tolerance_options = self._group_inner_tolerance_options(raw_inner_tolerance_options)
            purchase_base_options = unit_of_work.repository.value_counts("purchase_base")
            tolerance_options = unit_of_work.repository.number_counts("tolerance_mm")
            consumption_options = unit_of_work.repository.number_counts("consumption_mm")
        return {
            "records": records,
            "total": total,
            "counts": counts,
            "blank_length_options": blank_length_options,
            "inner_tolerance_options": inner_tolerance_options,
            "purchase_base_options": purchase_base_options,
            "tolerance_options": tolerance_options,
            "consumption_options": consumption_options,
        }

    @staticmethod
    def _group_inner_tolerance_options(raw_options: list[dict[str, object]]) -> list[dict[str, object]]:
        grouped: dict[str, int] = {}
        for option in raw_options:
            tolerance = tolerance_only(option["value"])
            if tolerance:
                grouped[tolerance] = grouped.get(tolerance, 0) + int(cast(int, option["count"]))
        return [
            {"value": tolerance, "label": tolerance, "count": count}
            for tolerance, count in sorted(grouped.items())
        ]

    def get_item(self, item_id: int, *, for_edit: bool = False) -> dict[str, object] | None:
        with self.unit_of_work_factory() as unit_of_work:
            return unit_of_work.repository.get(item_id, for_edit=for_edit)

    def bom_catalog(self):
        with self.unit_of_work_factory() as work:
            return work.repository.bom_catalog()

    def bom_detail(self, code: str) -> dict | None:
        with self.unit_of_work_factory() as work:
            rows = work.repository.costing_matches(code, exact_detail=True)
            return rows[0] if rows else None

    def costing_candidates(self, code: str) -> list[dict]:
        with self.unit_of_work_factory() as unit_of_work:
            rows = unit_of_work.repository.costing_matches(code)
        candidates = []
        for row in rows:
            if row["weight_kg"] is None:
                continue
            weight = Decimal(str(row["weight_kg"]))
            if not weight.is_finite() or not 0 < weight <= Decimal("1000000000000"):
                continue
            exponent = weight.as_tuple().exponent
            if isinstance(exponent, int) and exponent < -18:
                weight = quantize(fraction(weight), 18, rounding=ROUND_HALF_EVEN)
            if weight:
                candidates.append({"code": row["code"], "source_code": row["source_code"], "name": row["tube_type"],
                                   "spec": row["spec_text"], "gross_weight": format(weight, "f")})
        return candidates

    def save(self, data: Mapping[str, object], *, actor: str, expected_revision: str | None = None) -> int:
        with self.unit_of_work_factory() as unit_of_work:
            item_id = unit_of_work.repository.save(data, actor=actor, expected_revision=expected_revision)
            unit_of_work.commit()
            return item_id

    def import_workbook(self, workbook_path: Path, *, actor: str) -> int:
        rows = load_tube_rows(workbook_path)
        with self.unit_of_work_factory() as unit_of_work:
            imported = unit_of_work.repository.import_rows(rows, actor=actor)
            unit_of_work.commit()
            return imported
