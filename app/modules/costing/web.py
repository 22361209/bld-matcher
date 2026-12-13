"""Main application routes use the existing account, permissions and CSRF boundary."""
from __future__ import annotations

from flask import Blueprint, flash, redirect, render_template, request, url_for

from app.security import actor_name, permission_required

from . import pair_views
from . import web_handlers as views
from .category_service import CategoryService
from .domain import CostingConflict, CostingValidationError
from .line_categories import CATEGORY_ROLES
from .web_support import register_error_handlers, service


costing = Blueprint("costing", __name__, url_prefix="/costs")
register_error_handlers(costing)


@costing.get("")
@permission_required("view_costs")
def index():
    return views.index()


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


@costing.get("/pairs")
@permission_required("view_cost_details")
def pairs():
    return pair_views.candidates()


@costing.post("/pairs")
@permission_required("manage_costs")
def mirror_selected():
    return pair_views.mirror_selected()


@costing.get("/pairs/<record_id>")
@permission_required("view_cost_details")
def pair_review(record_id: str):
    return pair_views.review(record_id)


@costing.post("/pairs/<record_id>")
@permission_required("manage_costs")
def apply_pair(record_id: str):
    return pair_views.apply_review(record_id)
