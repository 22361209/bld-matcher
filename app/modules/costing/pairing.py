"""Stable row correspondence between two independently calculated cost sheets."""
from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
from uuid import uuid4

from .domain import MODE_INPUTS, CostingConflict, CostingValidationError, calculate_cost, number, text
from .line_categories import CATEGORY_ROLES, group_of
from .pair_codes import mirror_code, mirror_part_code
from .quote_roles import line_quote_role


PAIR_KINDS = ("shared", "handed", "local")
CODE_FIELDS = ("product_code", "part_code")
PRICE_FIELDS = ("amount", "unit_price", "processing_fee", "strap_rate")


def default_pair_kind(item: Mapping) -> str:
    if any(mirror_part_code(str(item.get(key) or "")) for key in CODE_FIELDS):
        return "handed"
    name = str(item.get("name") or "")
    return "handed" if ("左" in name) != ("右" in name) or mirror_part_code(name) else "shared"


def mirror_item_name(name: str) -> str:
    if ("左" in name) != ("右" in name):
        return name.translate(str.maketrans("左右", "右左"))
    return mirror_part_code(name) or name


def _kind(raw: Mapping, fallback: str) -> str:
    value = raw.get("pair_kind", fallback)
    if value not in PAIR_KINDS:
        raise CostingValidationError("请选择共用件、左右对应件或仅本件使用。", "pair_kind")
    return value


def _set_kind(item: dict, kind: str, peer_id: str = "") -> None:
    item.update(pair_kind=kind, peer_item_id=peer_id)


def _link(item: dict, other: dict, kind: str) -> None:
    _set_kind(item, kind, other["id"])
    _set_kind(other, kind, item["id"])


def _mirror_item(item: dict, raw: Mapping, kind: str) -> dict:
    other = deepcopy(item)
    other["id"] = uuid4().hex
    if kind == "handed":
        other["name"] = mirror_item_name(item["name"])
        for field in CODE_FIELDS:
            # An unrecognized handed part number must be entered for that side.
            suggested = mirror_part_code(item.get(field) or "") or ""
            other[field] = text(raw.get("peer_" + field, suggested), "peer_" + field)
        if other.get("weight_source") and other["product_code"].casefold() != other["weight_source"]["product_code"].casefold():
            other.update(weight_source=None, weight=None)
    _link(item, other, kind)
    return other


def _costed_with_links(record: dict, items: list[dict], previous: dict, **fields) -> dict:
    result = calculate_cost({**record, **fields, "items": items}, previous=previous)
    for calculated, original in zip(result["items"], items, strict=True):
        _set_kind(calculated, original["pair_kind"], original["peer_item_id"])
    return {**record, **result, "pair": record["pair"]}


def _indexed_rows(record: dict, rows: list[dict]) -> dict[str, Mapping]:
    supplied = {}
    for raw in rows:
        if not isinstance(raw, Mapping) or not isinstance(raw.get("id"), str) or raw["id"] in supplied:
            raise CostingValidationError("明细关系格式错误或重复。")
        supplied[raw["id"]] = raw
    if set(supplied) != {row["id"] for row in record["items"]}:
        raise CostingConflict("明细与预览不一致，请重新核对。")
    return supplied


def replace_existing_links(record: dict, peer: dict, rows: list[dict]) -> None:
    """Replace row links on two existing sheets without touching their contents or costs."""
    supplied = _indexed_rows(record, rows)
    targets = {row["id"]: row for row in peer["items"]}
    for target in targets.values():
        _set_kind(target, "local")
    for item in record["items"]:
        raw = supplied[item["id"]]
        kind = _kind(raw, "local")
        target_id = text(raw.get("peer_item_id"), "peer_item_id")
        if kind == "local":
            if target_id:
                raise CostingValidationError("仅本件使用的明细不能同时指定对侧明细。")
            _set_kind(item, kind)
            continue
        target = targets.pop(target_id, None)
        if target is None:
            raise CostingValidationError("每行只能对应唯一的对侧明细，请重新选择。")
        if text(target.get("mode", "fixed"), "mode") != text(item.get("mode", "fixed"), "mode"):
            raise CostingValidationError("两侧计价方式不同，请先分别核对计价方式。")
        if kind == "shared" and any(text(target.get(k), k) != text(item.get(k), k) for k in CODE_FIELDS):
            raise CostingValidationError("共用件的两项编码应相同，如使用不同编码，请选择左右对应件。")
        _link(item, target, kind)


def establish_pair(record: dict, peer: dict, rows: list[dict] | None, *, mirror: bool) -> None:
    """Attach both sides to one pair; the caller owns versions, auditing and transaction."""
    if (record.get("pair") or peer.get("pair") or record["id"] == peer["id"]
            or mirror_code(record["code"]) != peer["code"] or record["kind"] != peer["kind"]):
        raise CostingConflict("这两张成本单无法建立左右配对，请重新预览。")
    pair_id = uuid4().hex
    record["pair"] = {"id": pair_id, "peer_id": peer["id"]}
    peer["pair"] = {"id": pair_id, "peer_id": record["id"]}
    if not mirror:
        if rows is None:
            raise CostingValidationError("请先核对两侧的明细关系。")
        replace_existing_links(record, peer, rows)
        return

    supplied = _indexed_rows(record, rows) if rows is not None else {}
    original_peer = deepcopy(peer)
    peer["items"] = []
    for item in record["items"]:
        raw = supplied.get(item["id"], {})
        kind = _kind(raw, default_pair_kind(item))
        if kind == "local":
            if raw.get("peer_item_id"):
                raise CostingValidationError("仅本件使用的明细不能同时指定对侧明细。")
            _set_kind(item, kind)
        else:
            peer["items"].append(_mirror_item(item, raw, kind))
    # Rows with identical quantities and prices inherit the historical cost snapshot.
    new_rows = {item["id"]: item for item in peer["items"]}
    missing_source = False
    for old, source in zip(original_peer["items"], record["items"], strict=True):
        corresponding = new_rows.get(source["peer_item_id"])
        if corresponding is not None:
            if source.get("weight_source") and not corresponding.get("weight_source"):
                missing_source = True
            old["id"] = corresponding["id"]
            if "product_code" in corresponding:
                old["product_code"] = corresponding["product_code"]
    overrides = {}
    if missing_source or len(peer["items"]) != len(record["items"]):
        # A new mirror with a different material basis has no confirmed scrap
        # allowance. Auto mode derives it from the remaining rows.
        overrides = {"approved_cost": None, "suggested_tax_price_override": None,
                     "scrap_credit_override": None, "scrap_credit": None, "theoretical_scrap": None}
    peer.update(_costed_with_links(peer, peer["items"], original_peer, **overrides))


def _apply_linked_edits(item: dict, prior: dict, target: dict, kind: str) -> None:
    mode = text(item["mode"], "mode")
    mode_changed = mode != text(prior.get("mode", "fixed"), "mode")
    if mode_changed:
        # A manually changed mode also propagates. Never reinterpret the other
        # side's carton count as assembly usage or infer its packing quantity.
        target_mode = text(target.get("mode", "fixed"), "mode")
        if mode == "package" and target_mode != "package":
            target["quantity"] = None
        elif target_mode == "package" and mode in ("unit", "weight"):
            target["quantity"] = "1"
        target["mode"] = mode
    linked_values = PRICE_FIELDS
    if kind == "shared" and mode == "package":
        linked_values += ("length", "width", "height")  # Dimensions belong to the shared carton, not the assembly.
    for field in linked_values:
        if field not in MODE_INPUTS[mode]:
            continue
        old = number(prior.get(field), field, allow_negative=True)
        if mode_changed or number(item.get(field), field, allow_negative=True) != old:
            target[field] = item.get(field)
    if kind == "shared":
        for field in CODE_FIELDS:
            if prior["pair_kind"] != "shared" or text(item.get(field), field) != text(prior.get(field), field):
                target[field] = item.get(field) or ""
        source = target.get("weight_source")
        if source and source["product_code"].casefold() != text(target.get("product_code"), "product_code").casefold():
            # An old catalog weight is not a manual decision for the new product on this side.
            target.update(weight_source=None, weight=None)
    _link(item, target, kind)


def _replace_shared_part(item: dict, target: dict) -> None:
    """Preserve the peer's own assembly usage, never its previous carton count."""
    if group_of(item) not in CATEGORY_ROLES:
        raise CostingValidationError("请填写共用零件的成本类别。", "category")
    mode = text(target.get("mode", "fixed"), "mode")
    usage = target.get("quantity") if mode in ("unit", "weight") else None
    expense = line_quote_role(target) not in ("assembly", "weld", "unknown")
    # Keep independent component assignments. Unmapped legacy labels and expense
    # lines instead take the verified category of the newly selected shared part.
    if mode in ("package", "freight") or expense or CATEGORY_ROLES.get(group_of(target)) not in ("weld", "assembly"):
        target.update(category=item["category"], quote_role="")
        for key in ("category_id", "category_group"):
            if key in item:
                target[key] = item[key]
            else:
                target.pop(key, None)
    target.update(mode="unit", quantity="1" if usage in (None, "") else usage,
                  name=item["name"], supplier=item["supplier"], unit_price=item["unit_price"],
                  product_code=item["product_code"], part_code=item["part_code"],
                  weight_source=None, scrap_expected=False)
    for key in ("amount", "weight", "processing_fee", "length", "width", "height", "strap_rate"):
        target[key] = None
    _link(item, target, "shared")


def update_peer_rows(before: dict, record: dict, peer: dict, raw_items: list, selected: set[str]) -> dict:
    """Apply the user's deltas only. Each side retains its own usage, notes and extra parts."""
    source_rows = {row["id"]: row for row in before["items"]}
    peer_items = deepcopy(peer["items"])
    targets = {row["id"]: row for row in peer_items}
    survivors = {row["id"] for row in record["items"]}
    removed = {row["peer_item_id"] for row in source_rows.values() if row["id"] not in survivors and row["peer_item_id"]}
    additions = []
    preceding_target = ""
    for item, raw in zip(record["items"], raw_items, strict=True):
        prior = source_rows.get(item["id"])
        kind = _kind(raw, prior["pair_kind"] if prior else default_pair_kind(item))
        target = targets.get(prior["peer_item_id"]) if prior and prior["peer_item_id"] else None
        if prior and prior["pair_kind"] != "local" and (target is None or target["peer_item_id"] != prior["id"]):
            raise CostingConflict("配对的明细关系不完整，请核对两侧成本单。")
        if kind == "local":
            _set_kind(item, kind)
            if target:
                _set_kind(target, kind)
        elif target is None:
            target = _mirror_item(item, raw, kind)
            additions.append((preceding_target, target))
        else:
            assert prior is not None  # Only a previously linked row can have a stored target.
            if item["id"] in selected and kind == "shared":
                _replace_shared_part(item, target)
            elif item["id"] in selected:
                if text(target.get("mode", "fixed"), "mode") != "unit":
                    raise CostingValidationError("左右对应件请先核对两侧按件用量并保存计价方式，或改为本侧独有。")
                # A handed selection explicitly sets the price, even if unchanged or blank on this side.
                target["unit_price"] = item["unit_price"]
                _link(item, target, kind)
            else:
                _apply_linked_edits(item, prior, target, kind)
        if target is not None:
            preceding_target = target["id"]
    peer_items = [row for row in peer_items if row["id"] not in removed]
    for preceding, added in additions:
        # Insert after the preceding paired line; preserve the peer's independent order.
        position = next((i + 1 for i, row in enumerate(peer_items) if row["id"] == preceding), 0)
        peer_items.insert(position, added)
    return _costed_with_links(peer, peer_items, peer)
