"""Manual product catalog packaging metadata, independent of costing."""

from collections.abc import Mapping

PACKAGING_LABELS = {
    "product_net_weight": "产品净重",
    "carton_gross_weight": "每箱毛重",
    "carton_quantity": "装箱数量",
    "carton_dimensions": "外箱尺寸",
    "inner_bag_dimensions": "内袋尺寸",
    "piece_volume": "单件体积",
}
PACKAGING_FIELDS = tuple(PACKAGING_LABELS)
PACKAGING_MAX_LENGTH = 120


def packaging_values(
    incoming: Mapping[str, object], previous: Mapping[str, object],
) -> dict[str, str]:
    values = {}
    for field, label in PACKAGING_LABELS.items():
        value = incoming.get(field, previous.get(field))
        text = "" if value is None else str(value).strip()
        if len(text) > PACKAGING_MAX_LENGTH or any(ord(char) < 32 for char in text):
            raise ValueError(f"{label}限 {PACKAGING_MAX_LENGTH} 字，且只能填写一行。")
        values[field] = text
    return values
