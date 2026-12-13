from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from app.matcher import compact_text

from .bom_common import positive
from .domain import material_grade_for_code


def _parse_required_float(value: object, label: str) -> float:
    text = compact_text(value)
    if not text:
        raise ValueError(f"{label}不能为空。")
    try:
        return float(text)
    except ValueError as exc:
        raise ValueError(f"{label}必须是数字：{text}") from exc


def _format_material_int(value: float) -> int | float:
    return int(value) if float(value).is_integer() else value


def _format_material_spec(thickness: float, width: float, length: float, *, editing=False) -> str:
    # The stored presentation is part of the historical Excel import identity.
    text = str(float(thickness)) if editing else f"{thickness:.2f}".rstrip("0")
    if text.endswith("."):
        text += "0"
    return f"{text}×{_format_material_int(width)}×{_format_material_int(length)}"


def editable_spec(row) -> str:
    stored = row["spec_text"]
    dimensions = (row["thickness"], row["width"], row["length"])
    if all(isinstance(value, (int, float)) for value in dimensions) and stored == _format_material_spec(*dimensions):
        return _format_material_spec(*dimensions, editing=True)
    return stored  # Preserve custom descriptions on legacy rows.


def _parse_material_spec_text(value: object) -> tuple[float, float, float]:
    text = compact_text(value)
    if not text:
        raise ValueError("规格尺寸不能为空。")
    # A single hyphen between numbers is a separator. A second separator
    # followed by a minus sign must not turn a negative dimension positive.
    number = r"(\+?(?:\d+(?:\.\d*)?|\.\d+)(?:[Ee][+-]?\d+)?)"
    separator = r"(?:\s*[×xX*＊/／\\]\s*|[-－—]|\s+[-－—]\s+|\s+)"
    match = re.fullmatch(separator.join([number] * 3), text)
    if not match:
        raise ValueError("规格尺寸请按“厚度 宽度 长度”填写 3 个正数，例如 2.5 357 1260。")
    return positive(match[1], "厚度"), positive(match[2], "宽度"), positive(match[3], "长度")


def _parse_material_spec_query(value: object) -> list[float]:
    text = compact_text(value)
    if not text:
        return []
    normalized = re.sub(r"[×xX*＊/／\\\-－—]+", " ", text)
    parts = re.sub(r"\s+", " ", normalized).strip().split(" ")
    if not 1 <= len(parts) <= 3:
        return []
    try:
        return [float(part) for part in parts]
    except ValueError:
        return []


def _material_values_from_data(
    data: Mapping[str, object],
    *,
    source: str = "web",
    source_row: int = 0,
    require_detail_fields: bool = True,
) -> dict[str, Any]:
    model = compact_text(data.get("model"))
    if not model:
        raise ValueError("母件编码不能为空。")
    code = compact_text(data.get("code"))
    if require_detail_fields and not code:
        raise ValueError("零件编码不能为空。")
    part = compact_text(data.get("part"))
    if require_detail_fields and not part:
        raise ValueError("零件名称不能为空。")
    pieces = _parse_required_float(data.get("pieces"), "下料只数")
    if compact_text(data.get("spec_text")):
        thickness, width, length = _parse_material_spec_text(data.get("spec_text"))
    else:
        thickness = _parse_required_float(data.get("thickness"), "规格1")
        width = _parse_required_float(data.get("width"), "规格2")
        length = _parse_required_float(data.get("length"), "规格3")
        positive(thickness, "厚度")
        positive(width, "宽度")
        positive(length, "长度")
    positive(pieces, "下料只数")
    return {
        "model": model,
        "code": code,
        "material_grade": material_grade_for_code(code),
        "category": compact_text(data.get("category")),
        "car": compact_text(data.get("car")),
        "part": part,
        "spec_text": _format_material_spec(thickness, width, length),
        "pieces": pieces,
        "thickness": thickness,
        "width": width,
        "length": length,
        "active": 1 if str(data.get("active", "1")) != "0" else 0,
        "source": source,
        "source_row": int(source_row or 0),
    }
