"""Main application routes use the existing account, permissions and CSRF boundary."""
from __future__ import annotations

from flask import Blueprint, flash, g, jsonify, redirect, render_template, request, url_for

from app.security import actor_name, permission_required

from . import web_handlers as views
from .category_service import CategoryService
from .domain import CostingConflict, CostingValidationError
from .line_categories import CATEGORY_ROLES
from .plan_calculation import calculate_plan, find_models
from .web_support import register_error_handlers, service


costing = Blueprint("costing", __name__, url_prefix="/costs")
register_error_handlers(costing)


@costing.get("")
@permission_required("view_costs")
def index():
    return views.index()


@costing.get("/plans/models")
@permission_required("view_costs")
@permission_required("view_cost_details")
def plan_models():
    return jsonify(ok=True, **find_models(service(), request.args.get("q", "")))


@costing.get("/plans/calculate")
@permission_required("view_costs")
@permission_required("view_cost_details")
def plan_calculation():
    return jsonify(ok=True, result=calculate_plan(
        service(), request.args.get("model", ""), request.args.getlist("group"),
    ))


@costing.get("/price-trial")
@permission_required("view_costs")
@permission_required("view_cost_details")
def price_trial():
    return jsonify(ok=True, **service().sale_price_trial(
        int(g.user["id"]), record_id=request.args.get("record_id", ""), page=request.args.get("page", "1"),
    ))


@costing.post("/price-trial/default")
@permission_required("view_costs")
@permission_required("view_cost_details")
def price_trial_default():
    body = request.get_json(silent=True)
    if not isinstance(body, dict) or set(body) != {"formula"}:
        raise CostingValidationError("请只提交当前账号的试算公式。", "formula")
    return jsonify(ok=True, default_formula=service().set_sale_price_trial_default(int(g.user["id"]), body["formula"]))


@costing.get("/rules")
@permission_required("view_costs")
def rules():
    return render_template("costing_rules.html")


def _category_page(directory: CategoryService, selected_id: str | None, *, submitted=None, error=None):
    rows = directory.list()
    selected = next((row for row in rows if row["id"] == selected_id), None)
    if selected_id and not selected and error is None:
        flash("该成本类别已不存在。", "error")
        return redirect(url_for("costing.categories"), code=303)
    stale = bool(selected_id and submitted and (
        not selected or submitted.get("version") != str(selected["version"])
    ))
    return render_template("costing_categories.html", categories=rows, selected=selected, groups=CATEGORY_ROLES,
                           submitted=submitted or {}, stale=stale, invalid_field=getattr(error, "field", ""))


@costing.get("/categories")
@permission_required("manage_users")
@permission_required("manage_costs")
@permission_required("view_cost_details")
def categories():
    return _category_page(CategoryService(service().db_path), request.args.get("edit"))


@costing.post("/categories")
@permission_required("manage_users")
@permission_required("manage_costs")
@permission_required("view_cost_details")
def change_category():
    directory = CategoryService(service().db_path)
    form = request.form.to_dict()
    action = form.pop("action", "")
    form.pop("csrf_token", None)
    try:
        directory.change(action, form, actor=actor_name())
    except (CostingConflict, CostingValidationError) as error:
        flash(error.message, "error")
        selected_id = form.get("id") if action in {"update", "delete"} else None
        return _category_page(directory, selected_id, submitted=form, error=error), (
            409 if isinstance(error, CostingConflict) else 422
        )
    flash("已更新成本类别。", "success")
    return redirect(url_for("costing.categories"), code=303)


@costing.get("/new")
@permission_required("manage_costs")
def new():
    return views.new()


@costing.get("/<record_id>")
@permission_required("view_cost_details")
def edit(record_id: str):
    return views.edit(record_id)


@costing.post("/preview")
@permission_required("manage_costs")
def preview():
    return views.preview()


@costing.get("/weight-lookup")
@permission_required("manage_costs")
def weight_lookup():
    return views.weight_lookup()


@costing.post("/new")
@permission_required("manage_costs")
def create():
    return views.create()


@costing.post("/<record_id>")
@permission_required("manage_costs")
def update(record_id: str):
    return views.update(record_id)
