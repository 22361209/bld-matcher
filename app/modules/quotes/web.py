from __future__ import annotations

import logging
from pathlib import Path, PurePosixPath

from flask import Blueprint, flash, jsonify, make_response, redirect, render_template, request, send_file, url_for

from app.config import OUTPUT_DIR
from app.security import (
    actor_name, can, can_generate_contract_from_quote, permission_required, safe_referrer, wants_json_response,
)

from .domain import QuoteValidationError, quote_price_text
from .factory import get_quote_service
from .list_query import filters_from_request, page_url, pagination as build_pagination, requested_page
from .web_import import confirm_response, preview_response
from .service import QuoteNotFoundError, QuoteVersionConflictError
from .web_context import quote_edit_payload


logger = logging.getLogger(__name__)
quote_web = Blueprint("quote_web", __name__)
quote_web.add_app_template_filter(quote_price_text, "quote_price")
QUOTE_PAGE_SIZE = 100
WEB_EDITABLE_QUOTE_FIELDS = (
    "customer_name",
    "bld_no",
    "customer_product_code",
    "tax_price",
    "net_price",
    "currency",
    "quote_date",
    "remark",
)


def _quote_attachment_path(reference: str) -> Path | None:
    candidate = PurePosixPath(reference)
    if not reference or candidate.is_absolute() or ".." in candidate.parts:
        return None
    path = (OUTPUT_DIR / candidate.as_posix()).resolve()
    output_root = OUTPUT_DIR.resolve()
    if output_root not in path.parents or not path.is_file():
        return None
    return path


def _web_quote_data() -> dict[str, str]:
    return {field: request.form.get(field, "") for field in WEB_EDITABLE_QUOTE_FIELDS if field in request.form}


@quote_web.get("/customer-prices")
@permission_required("view_customer_prices")
def old_customer_prices_redirect():
    return redirect(url_for("quote_web.quotes"))


@quote_web.get("/quotes", endpoint="quotes")
@permission_required("view_customer_prices")
def quotes():
    return render_template("quotes.html", **_quote_list_context())


def _quote_list_context() -> dict[str, object]:
    filters = filters_from_request()
    requested = requested_page()
    can_edit_quotes = can("edit_customer_prices")
    can_delete_quotes = can("delete_customer_prices")
    links = {}
    try:
        service = get_quote_service()
        first_page = service.list_records(filters, limit=QUOTE_PAGE_SIZE, offset=0)
        pagination = build_pagination(filters, requested, first_page.total, page_size=QUOTE_PAGE_SIZE)
        page_number = pagination["page"]
        page = (
            first_page
            if page_number == 1
            else service.list_records(
                filters,
                limit=QUOTE_PAGE_SIZE,
                offset=(page_number - 1) * QUOTE_PAGE_SIZE,
            )
        )
        latest = None
        if can("view_price_history") and filters["customer_name"] and filters["bld_no"]:
            latest = service.latest(
                customer_name=filters["customer_name"],
                bld_no=filters["bld_no"],
            )
        stats = service.stats().as_dict()
        quote_filter_options = service.filter_options(filters)
        quote_column_filters = filters["column_filters"]
        records = page.records
        if records and can_delete_quotes and can_edit_quotes:
            links = service.deletion_links(records)
        total = page.total
    except QuoteValidationError as exc:
        flash(exc.message, "error")
        records = []
        latest = None
        stats = {"total": 0, "customers": 0, "models": 0}
        pagination = build_pagination(filters, 1, 0, page_size=QUOTE_PAGE_SIZE)
        total = 0
        quote_filter_options = {}
        quote_column_filters = {}
    except Exception:
        logger.exception("Quote page query failed")
        flash("查询失败，请稍后重试。", "error")
        records = []
        latest = None
        stats = {"total": 0, "customers": 0, "models": 0}
        pagination = build_pagination(filters, 1, 0, page_size=QUOTE_PAGE_SIZE)
        total = 0
        quote_filter_options = {}
        quote_column_filters = {}
    return {
        "records": records,
        "latest": latest,
        "filters": filters,
        "quote_filter_options": quote_filter_options,
        "quote_column_filters": quote_column_filters,
        "quote_filter_state": {
            "options": quote_filter_options,
            "selected": quote_column_filters,
        },
        "quote_edit_payloads": {
            record.id: quote_edit_payload(record, allow_delete=can_delete_quotes, drawing_links=links.get(record.id))
            for record in records
        }
        if can_edit_quotes
        else {},
        "total_records": total,
        "stats": stats,
        "pagination": pagination,
        "page_size": QUOTE_PAGE_SIZE,
        "canonical_url": page_url(filters, pagination["page"]).split("#", 1)[0],
    }


@quote_web.get("/quotes/fragment", endpoint="quotes_fragment")
@permission_required("view_customer_prices")
def quotes_fragment():
    response = make_response(render_template("_quote_results.html", **_quote_list_context()))
    response.headers["Cache-Control"] = "no-store"
    return response


@quote_web.get("/quotes/number/<quote_no>", endpoint="quote_number_detail")
@permission_required("view_customer_prices")
def quote_number_detail(quote_no: str):
    service = get_quote_service()
    records, drawing_links = service.records_with_drawings(quote_no)
    contract_documents = service.contract_documents_by_quote_no(quote_no) if can("view_contracts") else []
    drawing_options = service.drawing_link_options_for_records(records) if can("edit_customer_prices") else {}
    attachments = []
    seen_paths: set[str] = set()
    for record in records:
        if record.attachment_path in seen_paths or not _quote_attachment_path(record.attachment_path):
            continue
        seen_paths.add(record.attachment_path)
        attachments.append(
            {
                "name": Path(record.attachment_path).name,
                "url": url_for("quote_web.download_quote_attachment", quote_no=quote_no, quote_id=record.id),
            }
        )
    response = make_response(
        render_template(
            "_quote_number_detail.html",
            quote_no=quote_no,
            records=records,
            attachments=attachments,
            contract_documents=contract_documents,
            can_create_contract=can_generate_contract_from_quote(),
            drawing_links=drawing_links,
            drawing_options=drawing_options,
        )
    )
    response.headers["Cache-Control"] = "no-store"
    return response


@quote_web.get("/quotes/number/<quote_no>/attachment/<int:quote_id>", endpoint="download_quote_attachment")
@permission_required("view_customer_prices")
def download_quote_attachment(quote_no: str, quote_id: int):
    record = next(
        (item for item in get_quote_service().records_by_quote_no(quote_no) if item.id == quote_id),
        None,
    )
    path = _quote_attachment_path(record.attachment_path) if record else None
    if path is None:
        flash("报价文件不存在或无权访问。", "error")
        return redirect(url_for("quote_web.quotes", quote_no=quote_no) + "#quote-results")
    return send_file(path, as_attachment=True, download_name=path.name)


@quote_web.post("/quotes/save", endpoint="save_quote")
@permission_required("add_customer_prices")
def save_quote():
    actor = actor_name()
    values = _web_quote_data()
    values.update({"quoted_by": actor, "source_type": "manual"})
    try:
        get_quote_service().create(values, actor=actor)
    except QuoteValidationError as exc:
        flash(f"保存失败：{exc.message}", "error")
        return redirect(url_for("quote_web.quotes"))
    except Exception:
        logger.exception("Quote save failed")
        flash("保存失败，请稍后重试。", "error")
        return redirect(url_for("quote_web.quotes"))
    flash("报价记录已保存。", "success")
    return redirect(
        url_for(
            "quote_web.quotes",
            customer_name=request.form.get("customer_name", ""),
            bld_no=request.form.get("bld_no", ""),
        )
        + "#quote-results"
    )


def _change_quote(quote_id: int, *, delete: bool):
    def respond(message: str, status: int):
        if status == 200 or not wants_json_response():
            flash(message, "success" if status == 200 else "error")
        if wants_json_response():
            return (jsonify({"ok": True}) if status == 200 else jsonify({"ok": False, "error": message})), status
        return redirect(safe_referrer(url_for("quote_web.quotes") + "#quote-results"))

    versions = request.form.getlist("version")
    version = versions[0].strip() if len(versions) == 1 else ""
    if not (version.isascii() and version.isdigit() and len(version) <= 19 and int(version) > 0):
        return respond("报价表单版本已失效，请刷新后再操作。", 409)
    try:
        if delete:
            get_quote_service().delete(
                quote_id, actor=actor_name(), expected_version=int(version),
                expected_drawings=request.form.get("drawing_version", ""),
            )
        else:
            get_quote_service().update(quote_id, _web_quote_data(), actor=actor_name(), expected_version=int(version))
    except QuoteValidationError as exc:
        return respond(f"修正失败：{exc.message}", 400)
    except QuoteNotFoundError:
        return respond("报价记录不存在，请刷新后核对。", 404)
    except QuoteVersionConflictError:
        if delete:
            return respond("报价记录或图纸关联已变化，请刷新核对后再删除。", 409)
        return respond("报价记录已被其他操作修改，请刷新页面后核对。", 409)
    except Exception:
        logger.exception("Quote mutation failed", extra={"quote_id": quote_id})
        return respond("报价操作失败，请稍后重试。", 500)
    return respond("报价记录已删除。" if delete else "报价记录已修正，并保留修改日志。", 200)


@quote_web.post("/quotes/<int:quote_id>/edit", endpoint="edit_quote")
@permission_required("edit_customer_prices")
def edit_quote(quote_id: int):
    return _change_quote(quote_id, delete=False)


@quote_web.post("/quotes/<int:quote_id>/delete", endpoint="delete_quote")
@permission_required("delete_customer_prices")
def delete_quote(quote_id: int):
    return _change_quote(quote_id, delete=True)


@quote_web.post("/quotes/import/preview", endpoint="quote_import_preview")
@permission_required("add_customer_prices")
def quote_import_preview():
    return preview_response()


@quote_web.post("/quotes/import/apply", endpoint="quote_import_apply")
@permission_required("add_customer_prices")
def quote_import_apply():
    return confirm_response()


def register(app) -> None:
    app.register_blueprint(quote_web)
