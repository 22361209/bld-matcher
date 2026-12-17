"""Confidential tube costs are not part of the general tube maintenance permission."""
from __future__ import annotations

from flask import Blueprint, flash, redirect, render_template, request, url_for

from app.platform.record_revision import EditConflict
from app.security import actor_name, permission_required

from .factory import get_tube_cost_service


tube_costs = Blueprint("tube_costs", __name__, url_prefix="/tubes/costs")
_PAGE_SIZE = 100


@tube_costs.after_request
def private_response(response):
    response.headers["Cache-Control"] = "no-store"
    return response


def _query() -> str:
    return request.args.get("q", "").strip()


def _list_url():
    return url_for("tube_costs.index", q=_query(), page=request.args.get("page", 1, type=int))


@tube_costs.get("")
@permission_required("view_cost_details")
def index():
    return _listing()


def _listing(*, error=None):
    query = _query()
    rows = get_tube_cost_service().list(query)
    total = len(rows)
    pages = max(1, (total + _PAGE_SIZE - 1) // _PAGE_SIZE)
    page = min(pages, max(1, request.args.get("page", 1, type=int)))
    offset = (page - 1) * _PAGE_SIZE

    def url(number):
        return url_for("tube_costs.index", q=query, page=number)

    links = []
    previous = 0
    for number in sorted({1, max(1, page - 1), page, min(pages, page + 1), pages}):
        if number - previous > 1:
            links.append({"gap": True})
        links.append({"page": number, "url": url(number), "current": number == page})
        previous = number
    pagination = dict(page=page, total_pages=pages, start=offset + 1 if total else 0,
                      end=min(offset + _PAGE_SIZE, total), has_prev=page > 1, has_next=page < pages,
                      prev_url=url(page - 1), next_url=url(page + 1), jump_url=url(1), links=links)
    return render_template("tube_costs.html", rows=rows[offset:offset + _PAGE_SIZE], query=query,
                           pagination=pagination, total=total, error=error)


def _editor(item_id, *, error=None):
    try:
        row = get_tube_cost_service().get(item_id)
    except EditConflict as exc:
        if error:
            return _listing(error=exc), 409
        flash(str(exc), "error")
        return redirect(_list_url(), code=303)
    url = url_for("tube_costs.edit", item_id=item_id, q=_query(), page=request.args.get("page", 1, type=int))
    stale = isinstance(error, EditConflict)
    return render_template("tube_cost_form.html", row=row, back_url=_list_url(), edit_url=url,
                           fields=request.form if error else row, error=error, stale=stale), (
        409 if stale else 422 if error else 200
    )


@tube_costs.get("/<int:item_id>")
@permission_required("manage_tube_costs")
def edit(item_id):
    return _editor(item_id)


@tube_costs.post("/<int:item_id>")
@permission_required("manage_tube_costs")
def save(item_id):
    try:
        saved = get_tube_cost_service().save(item_id, request.form, actor=actor_name())
    except ValueError as exc:
        return _editor(item_id, error=exc)
    flash(f"已保存 {saved['code']} 的管件成本。", "success")
    return redirect(_list_url(), code=303)


@tube_costs.post("/preview")
@permission_required("manage_tube_costs")
def preview():
    price = request.form.get("raw_price", "")
    try:
        plan = get_tube_cost_service().preview(_query(), price)
    except ValueError as exc:
        return render_template("tube_cost_batch.html", query=_query(), price=price, error=exc, plan=None), 422
    return render_template("tube_cost_batch.html", query=_query(), price=price, plan=plan)


@tube_costs.post("/apply")
@permission_required("manage_tube_costs")
def apply():
    price = request.form.get("raw_price", "")
    try:
        count = get_tube_cost_service().apply(_query(), price, request.form.get("digest", ""), actor=actor_name())
    except ValueError as exc:
        return render_template("tube_cost_batch.html", query=_query(), price=price, error=exc, plan=None), (
            409 if isinstance(exc, EditConflict) else 422
        )
    flash(f"已更新 {count} 个管件的管材单价。已保存的成本单保持原价。", "success")
    return redirect(_list_url(), code=303)
