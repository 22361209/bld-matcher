"""Shared HTTP workflows; route adapters supply their own authentication boundary."""
from __future__ import annotations

from urllib.parse import urlencode

from flask import flash, jsonify, redirect, render_template, request, url_for

from app.platform.exact_json import money_json
from app.security import actor_name as actor, can, wants_json_response

from . import local_cutover
from .cost_basis import manufacturing_cost
from .domain import COST_KIND_LABELS, CostingConflict, CostingValidationError
from .editor_choices import editor_choices
from .formatters import editor_manufacturing, editor_unit_price
from .historical_categories import bushing_convert_ids
from .grid import (
    COLUMN_FILTER_FIELDS, FULL_LIST_RECORD_FIELDS, PRICE_LIST_COLUMNS, PRICE_LIST_RECORD_FIELDS, normalize_column_filters,
)
from .line_categories import group_of
from .web_support import costing_endpoint, service, weights


EDITOR_SCHEMA = "costing-normal-entry-v1"
EDIT_FIELDS = {"code", "kind", "name", "brand", "models", "remark",
               "items", "suggested_tax_price_override", "credit_required",
               "scrap_mode", "scrap_unit_price", "scrap_credit_override"}
ITEM_FIELDS = {"id", "category", "category_key", "category_version", "name", "estimate_mode", "estimate_amount",
               "estimate_scrap_expected", "grade_choice", "product_code", "material_attribute", "spec", "units_per_box",
               "grade_price_action", "supplier", "remark", "mode", "amount", "unit_price", "auto_grade_price",
               "quantity", "weight", "processing_fee", "length", "width", "height", "strap_rate", "review_note",
               "weight_choice", "scrap_expected", "cost_source", "part_price_mode", "picked_price_fraction",
               "copy_price_from", "confirm_component_use"}


def _body() -> tuple[dict, dict]:
    raw = money_json(request)
    if not isinstance(raw, dict):
        raise CostingValidationError("请提交有效的成本单。")
    # A rebuilt first edition can reuse both the old sheet ID and version.
    if (costing_endpoint() == "costing" and raw.get("editor_schema") != EDITOR_SCHEMA
            and local_cutover.requires_current_editor(service().db_path)):
        raise CostingConflict("成本账本已切换，请保留输入并刷新页面后重新核对。")
    if {"migration", "migration_review", "intake"} & raw.keys():
        raise CostingValidationError("请刷新后按成本明细保存。", "migration")
    if "approved_cost" in raw:
        raise CostingConflict("成本已改为按明细计算，请保留输入并刷新页面后重新提交。")
    # A cached old page must not promise changes to another document.
    if {"create_pair", "peer_version", "peer_code", "pair"} & raw.keys():
        raise CostingConflict("成本单已改为独立维护。请保留输入并刷新页面后重新提交。")
    data = {key: value for key, value in raw.items() if key in EDIT_FIELDS}
    if "copy_credit" in raw or "theoretical_scrap" in raw or "scrap_credit" in raw:
        raise CostingConflict("成本明细格式已更新，请刷新后按新格式填写。")
    if "items" in data:
        if not isinstance(data["items"], list):
            raise CostingValidationError("成本明细格式不正确。", "items")
        if any(isinstance(row, dict) and {"quote_role", "part_code", "pair_kind", "peer_item_id", "estimate_link"} & row.keys()
               for row in data["items"]):
            raise CostingConflict("请刷新后使用单一类别和编码，规格单独填写。")
        data["items"] = [{key: value for key, value in item.items() if key in ITEM_FIELDS}
                         if isinstance(item, dict) else item for item in data["items"]]
        # Only existing rows support partial edits from an older editor.
        updating = request.endpoint in ("costing.update", "costing_trial.update") or (
            request.endpoint in ("costing.preview", "costing_trial.preview") and raw.get("id")
        )
        for item in data["items"]:
            if isinstance(item, dict) and not (updating and item.get("id")):
                item.setdefault("category", "")
        if costing_endpoint() == "costing_trial" and any(
                isinstance(row, dict) and row.get("cost_source") for row in data["items"]):
            raise CostingValidationError("试用环境不能选择正式资料来源。")
        weights().apply(data["items"])
    return raw, data


def weight_lookup():
    lookup = weights()
    candidates = lookup.candidates(request.args.get("code"), request.args.get("kind", ""))
    if costing_endpoint() == "costing" and can("view_cost_details") and candidates:
        service().add_stamping_rates(candidates)
    return jsonify(ok=True, available=lookup.available, candidates=candidates)


def _canonical_list_url(full_list):
    """Move old HTML bookmarks' standalone filters into the visible column menus."""
    if "kind" not in request.args and "status" not in request.args:
        return None
    visible_columns = COLUMN_FILTER_FIELDS if full_list else PRICE_LIST_COLUMNS
    allowed = {"q", "sort", "page", "kind", "status", *(f"cf_{key}" for key in visible_columns)}
    args = {key: request.args.getlist(key) for key in allowed if key in request.args}
    for key, valid, visible in (("kind", COST_KIND_LABELS, True), ("status", ("draft", "ready"), full_list)):
        legacy = args.pop(key, [""])[0]
        if visible and legacy:
            if legacy not in valid:
                raise CostingValidationError("筛选条件无效。", key)
            args.setdefault("cf_" + key, [legacy])
    query = urlencode(args, doseq=True)
    return url_for(costing_endpoint() + ".index") + ("?" + query if query else "")


def index():
    full_list = can("view_cost_list_full")
    details = can("view_cost_details")
    json_response = wants_json_response()
    canonical = _canonical_list_url(full_list) if not json_response else None
    if canonical:
        return redirect(canonical)
    visible_columns = COLUMN_FILTER_FIELDS if full_list else PRICE_LIST_COLUMNS
    filters = {key: request.args.get(key, "") for key in ("q", "kind", "status")}
    filters["sort"] = request.args.get("sort", "code")
    if not full_list:
        filters["status"] = ""
        if filters["sort"] == "updated":
            filters["sort"] = "code"
    column_filters = normalize_column_filters({
        field: request.args.getlist(f"cf_{field}") for field in visible_columns if f"cf_{field}" in request.args
    })
    try:
        page = int(request.args.get("page", "1"))
    except ValueError as exc:
        raise CostingValidationError("页码必须是整数。", "page") from exc
    result = service().list(q=filters["q"], kind=filters["kind"], status=filters["status"],
                            sort=filters["sort"], page=page, column_filters=column_filters, summary_only=not details,
                            facet_fields=None if json_response else visible_columns)
    if not details:
        allowed = FULL_LIST_RECORD_FIELDS if full_list else PRICE_LIST_RECORD_FIELDS
        result["records"] = [{key: row.get(key) for key in allowed} for row in result["records"]]
    if json_response:
        return jsonify(ok=True, result=result)
    options = result.pop("column_filter_options")
    return render_template("costing_list.html", result=result, filters=filters, column_filters=column_filters,
                           column_filter_options=options,
                           column_filter_query={f"cf_{field}": list(values) for field, values in column_filters.items()})


def new():
    catalog = service().category_catalog()
    copy_id = request.args.get("copy", "")
    if copy_id:
        try:
            record, copy_from = service().copy_draft(copy_id, catalog)
        except CostingConflict as exc:
            if wants_json_response():
                raise
            flash(exc.message, "error")
            return redirect(url_for(costing_endpoint() + ".edit", record_id=copy_id))
        for item in record["items"]:
            editor_unit_price(item)
            # A parked stamping row needs the full signed weight for either
            # immediate restoration or saving the new sheet as an estimate.
            parked = item.get("estimate_weight")
            grade = parked if parked and parked["kind"] == "stamping" else item.get("grade_source")
            if grade:
                item["grade_choice"] = weights().copy_token(grade, item=item)
            if item.get("weight_source"):
                item["weight_choice"] = weights().copy_token(item["weight_source"])
    else:
        record = {"code": "", "kind": "arm", "name": "", "brand": "", "models": "", "remark": "",
                  "scrap_credit": "0", "theoretical_scrap": None, "items": [],
                  "scrap_mode": "auto", "scrap_unit_price": "2", "scrap_credit_override": None}
        copy_from = ""
    return render_template("costing_edit.html", editor_schema=EDITOR_SCHEMA, record=record, is_new=True, can_edit=True,
                           copy_from=copy_from, revisions=[],
                           references=editor_choices(service().references(), catalog))


def edit(record_id: str):
    record = service().get(record_id)
    if wants_json_response():
        return jsonify(ok=True, record=record, manufacturing_cost=manufacturing_cost(record))
    editor_manufacturing(record)
    catalog = service().category_catalog()
    references = editor_choices(service().references(), catalog)
    references["bushing_convert_ids"] = bushing_convert_ids(record)
    references["saved_category_groups"] = {item["id"]: group_of(item) for item in record["items"]}
    for item in record["items"]:
        editor_unit_price(item)
        item["category"] = catalog.display_name(item)
    return render_template("costing_edit.html", editor_schema=EDITOR_SCHEMA, record=record, is_new=False,
                           can_edit=can("manage_costs"), revisions=service().revisions(record_id), copy_from="",
                            references=references)


def preview():
    raw, data = _body()
    # Preview is side-effect free and accepts an unnamed draft while the user enters its code.
    if not data.get("code"):
        data["code"] = "待填写型号"
    before = None
    if raw.get("id"):
        before = service().get(str(raw["id"]))
        if raw.get("version") != before["version"]:
            raise CostingConflict("成本单已被其他操作修改，请保留输入并重新打开核对。")
    result = service().preview(data, previous=before)
    for item in result["items"]:
        editor_unit_price(item)
    if not raw.get("code"):
        result["code"] = ""
        result["status"] = "draft"
    return jsonify(ok=True, record=result)


def create():
    _raw, data = _body()
    record = service().create(data, actor=actor())
    return jsonify(ok=True, record=record, manufacturing_cost=manufacturing_cost(record), url=url_for(costing_endpoint() + ".edit", record_id=record["id"])), 201


def update(record_id: str):
    raw, data = _body()
    version = raw.get("version")
    if type(version) is not int or version < 1:
        raise CostingValidationError("请提供当前成本单版本。", "version")
    record = service().update(record_id, data, expected_version=version, actor=actor())
    return jsonify(ok=True, record=record, manufacturing_cost=manufacturing_cost(record), url=url_for(costing_endpoint() + ".edit", record_id=record["id"]))
