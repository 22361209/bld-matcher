"""Only cost inputs, never a per-sheet approval, determine price availability."""
from .line_categories import role_of
from .stamping_identity import stamping_price_issue
from .weight_cost import scrap_unresolved


def purchased_weld_only(items) -> bool:
    """A whole weld group replaced by per-piece purchases has no stamping credit to establish."""
    weld = [row for row in items if role_of(row) == "weld"]
    return (bool(weld) and not any(row.get("scrap_expected") for row in items)
            and all(row["mode"] == "unit" and row.get("material_attribute") == "外购" for row in weld))


def pricing_blocked(sheet) -> bool:
    """Frozen pre-ADR 0073 snapshot validation only."""
    if sheet.get("credit_required") and sheet.get("scrap_credit_override") is None:
        return True
    return any(not row.get("category") or row.get("review_note") or stamping_price_issue(row)
               or scrap_unresolved(row, sheet.get("scrap_credit_override"))
               for row in sheet.get("items", ()))
