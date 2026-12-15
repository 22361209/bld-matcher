"""Authenticated price selection and previewed updates in the main application."""
from flask import Blueprint, jsonify, request

from app.security import actor_name, permission_required

from .cost_refresh import CostRefreshService
from .formatters import editor_unit_price
from .values import CostingValidationError
from .web_support import register_error_handlers, service


refresh_routes = Blueprint("costing_refresh", __name__, url_prefix="/costs")
register_error_handlers(refresh_routes)


@refresh_routes.get("/references/lookup")
@permission_required("manage_costs")
@permission_required("view_cost_details")
def reference_lookup():
    candidates = service().lookup_prices(request.args.get("q"))
    for item in candidates:
        editor_unit_price(item)
    return jsonify(ok=True, candidates=candidates)


@refresh_routes.post("/refresh/<action>")
@permission_required("manage_costs")
@permission_required("view_cost_details")
def refresh(action):
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or action not in ("preview", "confirm"):
        raise CostingValidationError("请先预览更新范围。")
    scope = data.get("scope")
    if scope == "all" and set(data) <= {"scope", "token"}:
        args = {}
    elif (scope == "sheet" and isinstance(data.get("id"), str) and data["id"]
          and set(data) <= {"scope", "token", "id", "version"}):
        args = {"record_id": data["id"], "version": data.get("version")}
    else:
        raise CostingValidationError("请选择更新本单或所有成本单。")
    refresh_service = CostRefreshService(service())
    result = (refresh_service.preview(**args) if action == "preview"
              else refresh_service.confirm(data.get("token"), actor=actor_name(), **args))
    return jsonify(ok=True, **result)
