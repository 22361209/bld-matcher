from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import uuid4

from flask import flash, make_response, redirect, render_template, request, send_file

from app.helpers import user_file_label, user_output_dir
from app.modules.products.domain import ProductFilterValidationError
from app.modules.products.factory import get_product_service
from app.modules.products.catalog_navigation import (
    PRODUCT_PAGE_SIZE, _product_filters, _product_query_args, _request_page,
    _product_page_url, _product_brand_preview_url, _product_pagination,
)
from app.modules.products.presentation import product_web_payload
from app.platform.record_revision import record_revision
from app.security import actor_name, can, permission_required


def _product_list_payload(record, *, include_price: bool, language: str) -> dict[str, Any]:
    payload = product_web_payload(record, include_price=include_price, include_drawing=can("view_product_drawings"), language=language)
    if can("edit_products"):
        payload["copy_revision"] = record_revision(record.web_payload())
    return payload


def _product_list_context(*, include_admin_preview: bool) -> dict[str, Any]:
    filters = _product_query_args()
    service = get_product_service()
    requested_page = _request_page()
    page = service.search(
        filters,
        limit=PRODUCT_PAGE_SIZE,
        offset=(requested_page - 1) * PRODUCT_PAGE_SIZE,
    )
    pagination = _product_pagination(filters, requested_page, page.total)
    current_page = int(pagination["page"])
    if current_page != requested_page:
        page = service.search(
            filters,
            limit=PRODUCT_PAGE_SIZE,
            offset=(current_page - 1) * PRODUCT_PAGE_SIZE,
        )
    context: dict[str, Any] = {
        "products": [
            _product_list_payload(record, language=filters.language, include_price=can("view_catalog_prices"))
            for record in page.records
        ],
        "total_products": page.total,
        "product_page_size": PRODUCT_PAGE_SIZE,
        "pagination": pagination,
        "product_canonical_url": _product_page_url(filters, current_page),
        "catalog_language": filters.language,
        "catalog_visibility": filters.visibility,
        "query": filters.query,
        "bld_query": filters.bld_query or filters.query,
        "oe_query": filters.oe_query,
        "status": filters.status,
        "filter_options": service.filter_options(filters).web_payload(),
        "column_filters": {
            "brand": [*filters.brands, *(("",) if filters.brand_blank else ())],
            "item": [*filters.items, *(("",) if filters.item_blank else ())],
            "product_status": [
                *filters.product_statuses,
                *(("",) if filters.product_status_blank else ()),
            ],
        },
        "stats": service.stats().as_dict(),
    }
    if include_admin_preview and can("import_catalog"):
        preview_requested = request.args.get("brand_preview") == "1"
        context["brand_normalization_preview_requested"] = preview_requested
        context["brand_normalization_preview_url"] = _product_brand_preview_url(filters, current_page)
        context["brand_normalization_preview"] = (
            service.preview_brand_normalization() if preview_requested else None
        )
    return context


def register(app) -> None:
    @app.get("/products")
    @permission_required("view_products")
    def products():
        try:
            context = _product_list_context(include_admin_preview=True)
        except ProductFilterValidationError as exc:
            return f"筛选条件无效：{exc}", 400, {"Content-Type": "text/plain; charset=utf-8"}
        return render_template("products.html", **context)

    @app.get("/products/fragment")
    @permission_required("view_products")
    def products_fragment():
        try:
            context = _product_list_context(include_admin_preview=False)
        except ProductFilterValidationError as exc:
            return f"筛选条件无效：{exc}", 400, {"Content-Type": "text/plain; charset=utf-8"}
        response = make_response(render_template("_products_results.html", **context))
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.get("/products/export")
    @permission_required("view_products")
    @permission_required("export_catalog")
    def export_products_options():
        try:
            filters = _product_filters(request.args, default_status="all")
        except ProductFilterValidationError as exc:
            return f"筛选条件无效：{exc}", 400, {"Content-Type": "text/plain; charset=utf-8"}
        return render_template("export_catalog.html", status=filters.status,
                               catalog_language=filters.language, catalog_visibility=filters.visibility)

    @app.post("/products/export")
    @permission_required("view_products")
    @permission_required("export_catalog")
    def export_products():
        try:
            filters = _product_filters(request.form, default_status="all")
        except ProductFilterValidationError as exc:
            return f"筛选条件无效：{exc}", 400, {"Content-Type": "text/plain; charset=utf-8"}
        language = request.form.get("export_language") or request.form.get("lang") or None
        if language is not None and language not in {"en", "zh"}:
            return "导出语言无效。", 400
        export_format = request.form.get("export_format", "bld")
        if export_format not in {"bld", "brand"}:
            export_format = "bld"
        format_label = "brand" if export_format == "brand" else "bld"
        stem = f"catalog-export-{format_label}-{user_file_label()}-{datetime.now().strftime('%y%m%d')}"
        output_path = user_output_dir() / f"{stem}-{uuid4().hex}.xlsx"
        exported = get_product_service().export_catalog(
            output_path,
            filters=filters,
            export_format=export_format,
            language=language,
            actor=actor_name(),
            include_price=can("view_catalog_prices"),
        )
        if not exported:
            flash("当前筛选条件下没有可导出的产品。", "error")
            return redirect(_product_page_url(filters, 1))
        return send_file(output_path, as_attachment=True, download_name=f"{stem}.xlsx")
