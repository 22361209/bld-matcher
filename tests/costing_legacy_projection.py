"""Synthetic v8 revisions from when a detail refresh repriced unsaved descendants."""
from copy import deepcopy
from fractions import Fraction

from app.modules.costing.component_prices import projection_id
from app.modules.costing.cost_basis import manufacturing_fraction
from app.modules.costing.domain import calculate_cost
from app.modules.costing.service import _assign_identity
from app.modules.costing.values import set_amount


def legacy_projection(costs, parent, child, price, changes):
    """Append a historical parent revision with one child and explicit v8 price evidence."""
    key = projection_id(changes)
    rows = deepcopy(parent["items"])
    for row in rows:
        assert row["cost_source"]["id"] == child["id"]
        set_amount(row, "unit_price", Fraction(price), places=18)
        row["source_info"]["component_price"] = {"version": child["version"], "projection": key}
    saved = calculate_cost(dict(parent, items=rows, source_info={"projections": {key: changes}}))
    _assign_identity(saved, "确认", before=parent)
    with costs._uow(True) as work:
        costs._save_edit(work.repository, parent, saved, saved["updated_by"])
        work.commit()
    return saved


def legacy_descendant(costs, parent):
    """Three levels. The middle sheet contains only one-unit copies of the same leaf."""
    middle = costs.get(parent["items"][0]["cost_source"]["id"])
    leaf = costs.get(middle["items"][0]["cost_source"]["id"])
    amount = manufacturing_fraction(leaf)
    rate = {"component_price": {"version": leaf["version"]}}
    set_amount(rate, "unit_price", amount, places=18)
    changes = {row["id"]: rate for row in middle["items"]}
    return legacy_projection(costs, parent, middle, amount * len(changes), changes)
