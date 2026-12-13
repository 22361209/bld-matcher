"""Shared HTTP workflows; route adapters supply their own authentication boundary."""
from __future__ import annotations

from dataclasses import asdict

from urllib.parse import urlencode

from flask import flash, jsonify, redirect, render_template, request, url_for

from app.security import actor_name as actor, can, wants_json_response

from .domain import COST_KIND_LABELS, CostingConflict, CostingValidationError
from .editor_choices import editor_choices
from .historical_categories import BUSHING_EXCLUDED_TERMS, bushing_convert_ids, suggested_line_category
from .grid import (
    COLUMN_FILTER_FIELDS, FULL_LIST_RECORD_FIELDS, PRICE_LIST_COLUMNS, PRICE_LIST_RECORD_FIELDS, normalize_column_filters,
)
from .line_categories import can_edit_quote_role
from .pair_codes import mirror_code
from .quote_scenarios import OPTIONS, Scope
from .scrap_detail import scrap_detail
from .web_support import costing_endpoint, import_owner, imports, service, weights


EDIT_FIELDS = {"code", "kind", "name", "brand", "models", "remark", "approved_cost", "scrap_credit", "theoretical_scrap",
               "items", "suggested_tax_price_override", "create_pair", "peer_version",
               "scrap_mode", "scrap_unit_price", "scrap_credit_override"}
ITEM_FIELDS = {"quote_role", "id", "category", "category_key", "category_version", "name",
               "product_code", "material_attribute", "part_code", "supplier", "remark", "mode", "amount", "unit_price",
               "quantity", "weight", "processing_fee", "length", "width", "height", "strap_rate", "review_note", "pair_kind",
               "peer_product_code", "peer_part_code", "weight_choice", "scrap_expected", "selected_part_code"}


def _body() -> tuple[dict, dict]:
    raw = request.get_json(silent=True)
    if not isinstance(raw, dict):
        raise CostingValidationError("请提交有效的成本单。")
    data = {key: value for key, value in raw.items() if key in EDIT_FIELDS}
    if "items" in data:
        if not isinstance(data["items"], list):
            raise CostingValidationError("成本明细格式不正确。", "items")
        data["items"] = [{key: value for key, value in item.items() if key in ITEM_FIELDS}
                         if isinstance(item, dict) else item for item in data["items"]]
        if request.endpoint not in ("costing.update", "costing.preview") and any(
            isinstance(item, dict) and "selected_part_code" in item for item in data["items"]
        ):
            raise CostingValidationError("只有正式成本单已配对的明细才能联动选件。")
        # Only existing rows support partial edits from an older editor.
        updating = request.endpoint in ("costing.update", "costing_trial.update") or (
            request.endpoint in ("costing.preview", "costing_trial.preview") and raw.get("id")
        )
        for item in data["items"]:
            if isinstance(item, dict) and not (updating and item.get("id")):
                item.setdefault("category", "")
        weights().apply(data["items"])
    return raw, data


def weight_lookup():
    lookup = weights()
    return jsonify(ok=True, available=lookup.available,
                   candidates=lookup.candidates(request.args.get("code"), request.args.get("kind", "")))


def _canonical_list_url(full_list):
    """Move old HTML bookmarks' standalone filters into the visible column menus."""
    if "kind" not in request.args and "status" not in request.args:
        return None
    visible_columns = COLUMN_FILTER_FIELDS if full_list else PRICE_LIST_COLUMNS
    allowed = {"q", "sort", "page", "kind", "status", "stage", *OPTIONS, *(f"cf_{key}" for key in visible_columns)}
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
    quote_query = {key: request.args.getlist(key) for key in ("stage", *OPTIONS) if key in request.args}
    scope = Scope.from_query(quote_query)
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
                            quote_scope=scope if not json_response or quote_query else None,
                            facet_fields=None if json_response else visible_columns)
    if not details:
        allowed = FULL_LIST_RECORD_FIELDS if full_list else PRICE_LIST_RECORD_FIELDS
        result["records"] = [{key: row.get(key) for key in allowed} for row in result["records"]]
    if json_response:
        return jsonify(ok=True, result=result)
    options = result.pop("column_filter_options")
    return render_template("costing_list.html", result=result, filters=filters, column_filters=column_filters,
                           column_filter_options=options, selection=asdict(scope),
                           quote_query={key: values[0] for key, values in quote_query.items()},
                           column_filter_query={f"cf_{field}": list(values) for field, values in column_filters.items()})


def new():
    catalog = service().category_catalog()
    copy_id = request.args.get("copy", "")
    if copy_id:
        original = service().get(copy_id)
        # A copy is priced as a new record, even when its source has historical totals.
        record = service().calculate(original)
        for key in ("source_info", "pair", "peer_code", "peer_version", "peer_has_manual_price"):
            record.pop(key, None)
        record["code"] = ""
        for item in record["items"]:
            item["category"] = suggested_line_category(item, catalog=catalog, kind=record["kind"])
            for key in ("id", "source_info", "pair_kind", "peer_item_id", "quote_role", "category_id", "category_group"):
                item.pop(key, None)
            item.setdefault("material_attribute", "")
            if item.get("weight_source"):
                item["weight_choice"] = weights().copy_token(item["weight_source"])
        copy_from = original["code"]
    else:
        record = {"code": "", "kind": "arm", "name": "", "brand": "", "models": "", "remark": "",
                  "approved_cost": None, "scrap_credit": "0", "theoretical_scrap": None, "items": [],
                  "scrap_mode": "auto", "scrap_unit_price": "2", "scrap_credit_override": None}
        copy_from = ""
    return render_template("costing_edit.html", record=record, is_new=True, can_edit=True,
                           copy_from=copy_from, revisions=[], scrap=scrap_detail(record.get("source_info")),
                           references=editor_choices(imports().references(), catalog))


def edit(record_id: str):
    record = service().get(record_id)
    if wants_json_response():
        return jsonify(ok=True, record=record)
    catalog = service().category_catalog()
    references = editor_choices(imports().references(), catalog)
    references["bushing_convert_ids"] = bushing_convert_ids(record)
    references["bushing_excluded_terms"] = BUSHING_EXCLUDED_TERMS
    references["editable_role_ids"] = [item["id"] for item in record["items"] if can_edit_quote_role(item)]
    references["category_context_by_id"] = {item["id"]: catalog.context_name(item) for item in record["items"]}
    for item in record["items"]:
        item["category"] = catalog.display_name(item)
    return render_template("costing_edit.html", record=record, is_new=False, can_edit=can("manage_costs"),
                           revisions=service().revisions(record_id), candidate_code=mirror_code(record["code"]), copy_from="",
                           scrap=scrap_detail(record.get("source_info")), references=references)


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
    if not raw.get("code"):
        result["code"] = ""
        result["status"] = "draft"
    return jsonify(ok=True, record=result)


def _warn_peer_weight(record):
    if record.get("peer_missing_weight"):
        flash(f"对侧 {record['peer_code']} 的配对零件缺少重量，请打开对侧重新取重或核对后手填。", "warning")


def create():
    _raw, data = _body()
    record = service().create(data, actor=actor())
    _warn_peer_weight(record)
    return jsonify(ok=True, record=record, url=url_for(costing_endpoint() + ".edit", record_id=record["id"])), 201


def update(record_id: str):
    raw, data = _body()
    version = raw.get("version")
    if type(version) is not int or version < 1:
        raise CostingValidationError("请提供当前成本单版本。", "version")
    record = service().update(record_id, data, expected_version=version, actor=actor())
    _warn_peer_weight(record)
    return jsonify(ok=True, record=record, url=url_for(costing_endpoint() + ".edit", record_id=record["id"]))


def import_page():
    return render_template("costing_import.html", preview=None, preview_token="")


def preview_import():
    preview, token = imports().preview(request.files.get("file"), owner=import_owner())
    if wants_json_response():
        return jsonify(ok=True, preview=preview, preview_token=token)
    return render_template("costing_import.html", preview=preview, preview_token=token)


def apply_import():
    raw = request.get_json(silent=True) if request.is_json else request.form
    if request.is_json and not isinstance(raw, dict):
        raise CostingValidationError("请提交有效的导入预览凭证。")
    token = raw.get("preview_token", "") if raw else ""
    selected = raw.get("replace_references", []) if request.is_json and raw else request.form.getlist("replace_references")
    result = imports().apply(token, owner=import_owner(), actor=actor(), replace_references=selected)
    if wants_json_response() or request.is_json:
        return jsonify(ok=True, **result)
    flash(f"已导入 {result['imported']} 个型号。", "success")
    return redirect(url_for(costing_endpoint() + ".index"))
