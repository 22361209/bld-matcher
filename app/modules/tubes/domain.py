from __future__ import annotations

import math
import re
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

from app.modules.exact_money import exact_real, fraction

from .weights import MANUAL_WEIGHT_CODES, exact_single_weight


TUBE_TYPES = ("普通管", "单法兰管", "双法兰管", "双喇叭管", "拉杆轴", "其他管件")


class TubeCodeConflict(ValueError):
    def __init__(self, code: str):
        super().__init__(f"管件编号 {code} 存在大小写冲突，请先核对管件编号和规格。")


def normalize_spec_search(value: object) -> str:
    return clean_text(value).replace(" ", "").replace("*", "×").replace("x", "×").replace("X", "×")


def spec_display_lines(value: object) -> tuple[str, ...]:
    spec_text = clean_text(value)
    match = re.match(r"^(.*?)(?:（法兰后）|（喇叭后）)(.*)$", spec_text)
    if match:
        return (match.group(1), match.group(2).strip())
    return (spec_text,)


def tolerance_only(value: object) -> str:
    match = re.search(r"(?:±|[+-])\s*\d.*$", clean_text(value))
    tolerance = match.group(0) if match else clean_text(value)
    if "/" not in tolerance:
        return tolerance
    sign = tolerance[0] if tolerance[:1] in {"±", "+", "-"} else ""
    return "\n".join(
        part if part[:1] in {"±", "+", "-"} or not sign else f"{sign}{part}"
        for part in (part.strip() for part in tolerance.split("/"))
        if part
    )


def clean_text(value: object) -> str:
    return str(value or "").strip()


def number_or_none(value: object, label: str = "管件数值", *, multiplier: int = 1) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    text = str(value).strip().replace(",", "")
    if not text:
        return None
    try:
        parsed = Decimal(text)
    except InvalidOperation:
        return None
    return exact_real(fraction(parsed) * multiplier, label)


def normalize_code(value: object) -> str:
    return re.sub(r"[（(].*?[）)]", "", clean_text(value)).strip()


def classify_tube(*, name: object, form_type: object, spec_text: object) -> str:
    source = " ".join((clean_text(name), clean_text(form_type), clean_text(spec_text)))
    if "拉杆轴" in source:
        return "拉杆轴"
    if re.search(r"单边(?:法兰|喇叭)", source):
        return "单法兰管"
    if re.search(r"双边喇叭|双喇叭", source):
        return "双喇叭管"
    if re.search(r"双边法兰|双法兰", source):
        return "双法兰管"
    if "管" in source:
        return "普通管"
    return "其他管件"


def borrowed_source(raw_code: object, note: object) -> str:
    raw = clean_text(raw_code)
    text = clean_text(note)
    if "借用" not in text:
        return ""
    matched = re.search(r"借用\s*([A-Za-z0-9]+(?:[-._][A-Za-z0-9]+)*)(?=$|[\s,，。;；、（(\u4e00-\u9fff])", text)
    if (not matched or text.count("借用") != 1
            or re.match(r"[\s,，、;；]*(?:或|和)?\s*[A-Za-z-]*\d", text[matched.end():])):
        raise ValueError("请核对借用说明，填写唯一完整的来源编号。")
    target = matched.group(1).upper()
    if not target.isdigit():
        return target
    prefix = re.match(r"^([A-Za-z]+)", raw)
    return f"{prefix.group(1).upper() if prefix else ''}{target}"


def _millimetres(value: object) -> float | None:
    return number_or_none(value, "计重尺寸", multiplier=1000)


def _derived_manual_weight(single) -> float:
    # A legacy workbook writes a manual snapshot, with no exact auto-mode dimensions to reprice from.
    try:
        return exact_real(single, "计算单重")
    except ValueError as exc:
        raise ValueError("推算单重无法精确保存。请核对 S 列手工单重，或在管件明细按原始尺寸启用自动计重。") from exc


def _workbook_weight(code, dimensions, count_cell, weight_cell, source):
    """Return kg per tube and whether the value was derived instead of read directly."""
    weight = number_or_none(weight_cell, "S 列重量")
    if weight is not None and (not math.isfinite(weight) or weight < 0):
        raise ValueError("请核对 S 列重量。")
    if source:
        return weight, False
    count = number_or_none(count_cell)
    if count_cell not in (None, "") and (count is None or not count.is_integer() or count < 1):
        raise ValueError("请核对 R 列数量。")
    if code.upper() in MANUAL_WEIGHT_CODES:
        if weight is None or (count is not None and count > 1):
            raise ValueError("特殊管件请核对单根手工重量，不可套用通用计重公式。")
        return weight, False
    if weight is None:
        if weight_cell not in (None, ""):
            raise ValueError("请核对 S 列重量。")
        single = exact_single_weight(dimensions)
        return (_derived_manual_weight(single) if single is not None else None), True
    if count is None or count == 1:
        return weight, False
    # Some 2026 sheets save kg for the group. Never divide a manual weight by R on a guess.
    single = exact_single_weight(dimensions)
    if single is not None:
        if fraction(weight) == single:
            return weight, False
        if fraction(weight) == single * fraction(count):
            return _derived_manual_weight(single), True
    raise ValueError("S 列重量无法按 M 至 Q 列尺寸核对为单根或整组重量，请确认单根重量和 R 列数量。")


@dataclass(frozen=True, slots=True)
class TubeImportRow:
    code: str
    tube_type: str
    spec_text: str
    weight_kg: float | None
    tolerance_mm: float | None
    consumption_mm: float | None
    outer_diameter_mm: float | None
    inner_diameter_mm: float | None
    blank_length_text: str
    inner_diameter_tolerance: str
    purchase_base: int
    borrowed_from: str
    note: str
    source_sheet: str
    source_row: int
    weight_length_mm: float | None = None
    weight_recomputed: bool = False
    raw_code: str = ""

    @property
    def abbreviated_borrow(self) -> bool:
        return bool(self.borrowed_from and re.search(r"借用\s*[0-9]+(?![A-Za-z0-9._-])", self.note))

    def verified_weight(self, prior: float | None) -> float | None:
        """A calculated fallback cannot turn an existing manual decision into a new one."""
        label = f"{self.source_sheet} 第 {self.source_row} 行 {self.code}"
        weight = self.weight_kg
        if prior is not None:
            if self.code.upper() in MANUAL_WEIGHT_CODES and (weight != prior or self.borrowed_from):
                raise ValueError(f"{label} 请在管件编辑页核对特殊手工重量。")
            if self.weight_recomputed:
                if weight is None or prior != weight:
                    raise ValueError(f"{label} 无法核对原手工重量，请确认后填写 S 列单重。")
                return prior
            if self.borrowed_from and weight is None:
                return prior
        if not self.borrowed_from and weight is None:
            raise ValueError(f"{label} 缺少重量，请补齐 S 列单重或 M 至 Q 列计重参数。")
        return weight


def validate_unique_rows(rows: Sequence[TubeImportRow]) -> None:
    def label(row: TubeImportRow) -> str:
        weight = f"{row.weight_kg} kg" if row.weight_kg is not None else "未填重量"
        return f"第 {row.source_row} 行 {row.raw_code or row.code}（{weight}）"

    by_code: dict[str, TubeImportRow] = {}
    for row in rows:
        prior = by_code.get(row.code.casefold())
        if prior is not None:
            raise ValueError(
                f"管件编号重复：{prior.source_sheet} {label(prior)}与{label(row)}对应同一编号 {row.code}，请核对后重新导入。"
            )
        by_code[row.code.casefold()] = row


def row_from_2026(values: Sequence[Any], row_number: int) -> TubeImportRow | None:
    if len(values) < 19:
        return None
    raw_code = values[3]
    code = normalize_code(raw_code)
    if not code:
        return None
    spec_text = clean_text(values[4]) or clean_text(values[5])
    note = clean_text(values[11])
    for column, value in zip("MNOPQRS", values[12:19], strict=True):
        if isinstance(value, str) and ("," in value or "，" in value):
            if not re.fullmatch(r"[+-]?[1-9][0-9]{0,2}(?:,[0-9]{3})+(?:\.[0-9]+)?", value.strip()):
                raise ValueError(f"2026 第 {row_number} 行 {code}：{column} 列数字分组不明确，请核对并使用小数点。")
    try:
        dimensions = {
            "outer_diameter_mm": number_or_none(values[12]),
            "inner_diameter_mm": number_or_none(values[13]),
            "weight_length_mm": _millimetres(values[14]),
            "tolerance_mm": _millimetres(values[15]),
            "consumption_mm": _millimetres(values[16]),
        }
        source = borrowed_source(raw_code, note)
        weight, derived = _workbook_weight(code, dimensions, values[17], values[18], source)
    except ValueError as exc:
        raise ValueError(f"2026 第 {row_number} 行 {code}：{exc}") from exc
    return TubeImportRow(
        code=code,
        raw_code=clean_text(raw_code),
        tube_type=classify_tube(name=values[9], form_type=values[10], spec_text=spec_text),
        spec_text=spec_text,
        weight_kg=weight,
        weight_recomputed=derived,
        **dimensions,
        blank_length_text=clean_text(values[8]),
        inner_diameter_tolerance=clean_text(values[6]),
        purchase_base=_purchase_base(note),
        borrowed_from=source,
        note=note,
        source_sheet="2026",
        source_row=row_number,
    )


def _purchase_base(note: str) -> int:
    match = re.search(r"(?:一(?:个|只)?|1)\s*产品\s*(?:用)?\s*(\d+)\s*个", note)
    return int(match.group(1)) if match else 1
