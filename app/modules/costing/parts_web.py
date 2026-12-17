"""Cost detail permissions protect all supplier and purchase price information."""
from __future__ import annotations

from flask import Blueprint, flash, jsonify, render_template, request

from app.security import actor_name, permission_required, wants_json_response

from app.platform.exact_json import money_json

from .part_categories import SimilarCategories
from .part_suppliers import SimilarSuppliers
from .parts_service import PartsService, today
from .web_support import register_error_handlers, service


parts = Blueprint("costing_parts", __name__, url_prefix="/costs/parts")
register_error_handlers(parts)


def _catalog() -> PartsService:
    return PartsService(service().db_path)


@parts.get("")
@permission_required("view_cost_details")
def index():
    filters = {"q": request.args.get("q", "").strip(), "sort": request.args.get("sort", "code")}
    columns = {k[3:]: tuple(request.args.getlist(k)) for k in request.args if k.startswith("cf_")}
    as_json = wants_json_response()
    result = _catalog().listing(filters["q"], filters["sort"], request.args.get("page", "1"), columns, options=not as_json)
    if as_json:
        return jsonify(ok=True, result=result)
    return render_template("costing_parts.html", result=result, filters=filters, today=today(),
                           category_rules=result["category_rules"],
                           category_records=result["category_records"],
                           column_filters=columns, column_filter_options=result.pop("column_filter_options"),
                           column_filter_query={"cf_" + key: list(values) for key, values in columns.items()})


@parts.post("/categories")
@permission_required("manage_cost_parts")
def create_category():
    data = request.get_json(silent=True)
    try:
        category = _catalog().save_category(data, actor=actor_name())
    except SimilarCategories as exc:
        return jsonify(ok=False, error=exc.message, similar=exc.similar), 409
    updated = isinstance(data, dict) and "id" in data
    flash(f"已{'修改' if updated else '新增'}零件类别「{category}」。", "success")
    return jsonify(ok=True, category=category), 200 if updated else 201


@parts.post("/categories/delete")
@permission_required("manage_cost_parts")
def delete_category():
    category = _catalog().delete_category(request.get_json(silent=True), actor=actor_name())
    flash(f"已删除零件类别「{category}」。", "success")
    return jsonify(ok=True, category=category)


@parts.get("/supplier-choices")
@permission_required("manage_cost_parts")
def supplier_choices():
    return jsonify(ok=True, suppliers=[{"id": s["id"], "name": s["name"]} for s in _catalog().suppliers()])


@parts.get("/suppliers")
@permission_required("manage_cost_suppliers")
def suppliers():
    return jsonify(ok=True, suppliers=_catalog().suppliers())


@parts.post("/suppliers")
@permission_required("manage_cost_suppliers")
def save_supplier():
    try:
        supplier = _catalog().save_supplier(request.get_json(silent=True), actor=actor_name())
    except SimilarSuppliers as exc:
        return jsonify(ok=False, error=exc.message, similar=exc.similar), 409
    return jsonify(ok=True, supplier=supplier), 201 if supplier["version"] == 1 else 200


@parts.post("/suppliers/delete")
@permission_required("manage_cost_suppliers")
def delete_supplier():
    supplier = _catalog().delete_supplier(request.get_json(silent=True), actor=actor_name())
    return jsonify(ok=True, supplier=supplier)


@parts.get("/lookup")
@permission_required("manage_costs")
def lookup():
    return jsonify(ok=True, candidates=_catalog().lookup(request.args.get("q", "")))


@parts.get("/<int:part_id>")
@permission_required("view_cost_details")
def detail(part_id: int):
    return jsonify(ok=True, part=_catalog().detail(part_id))


@parts.post("")
@permission_required("manage_cost_parts")
def save():
    part = _catalog().save(money_json(request), actor=actor_name())
    flash(f"零件 {part['code']} 已保存。", "success")
    return jsonify(ok=True, part=part), 201 if part["version"] == 1 else 200
