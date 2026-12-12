"""Confirm a single catalog price or a handed pair from an inquiry."""
from __future__ import annotations

import re

from .domain import ProductRecord, validated_price_value
from .ports import ProductRepository


class PricePreviewConflict(ValueError):
    pass


def opposite_model(code: str) -> str:
    # Keep the status letter and numeric revisions, including e.g. K8053LA-1.
    match = re.fullmatch(r"(.+?[0-9-])([LR])([A-E]?(?:-?\d+)*)", code, re.I | re.ASCII)
    if not match:
        return ""
    base, side, suffix = match.groups()
    return base + ("R" if side.upper() == "L" else "L") + suffix


def _snapshot(product: ProductRecord) -> dict:
    return dict(id=product.id, bld_no=product.bld_no, price=product.price_cny, version=product.updated_at)


def preview_prices(repository: ProductRepository, model: str, price: str) -> dict:
    if not re.fullmatch(r"[0-9]{1,8}(?:\.[0-9]{1,2})?", price):
        raise ValueError("含税单价应为非负数字，最多两位小数。")
    target = validated_price_value(price)
    product = repository.get_by_bld(model)
    if not product or not product.active:
        raise ValueError("产品不存在或已停用，请重新选择。")
    rows = [_snapshot(product)]
    opposite = opposite_model(product.bld_no)
    if opposite:
        peer = repository.get_by_bld(opposite)
        if peer and peer.active:
            rows.append(_snapshot(peer))
    return {"price": target, "rows": rows}


def save_prices(repository: ProductRepository, preview: dict, paired: bool, actor: str) -> list[str]:
    rows = preview["rows"]
    if paired and (len(rows) != 2 or opposite_model(rows[0]["bld_no"]).upper() != rows[1]["bld_no"].upper()):
        raise ValueError("没有可同步的对应产品。")
    selected = rows if paired else rows[:1]
    for row in selected:
        current = repository.get(row["id"])
        if not current or not current.active or _snapshot(current) != row:
            raise PricePreviewConflict("目录资料已变化，本次未更新。请重新核对价格。")
        updated = repository.update_price(
            current.id, price_cny=preview["price"], expected_updated_at=current.updated_at,
            actor=actor, inquiry_product=current,
        )
        if updated is None:
            raise PricePreviewConflict("目录资料已变化，本次未更新。请重新核对价格。")
    return [row["bld_no"] for row in selected]
