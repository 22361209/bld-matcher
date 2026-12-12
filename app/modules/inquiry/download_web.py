from __future__ import annotations

import logging
from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path

from flask import flash, jsonify, redirect, request, send_file, url_for

from app.config import OUTPUT_DIR
from app.helpers import (
    clean_original_filename,
    download_name,
    result_output_path,
    unique_prefixed_path,
    user_file_label,
    user_output_dir,
)
from app.modules.inquiry.domain import parse_price_options
from app.modules.inquiry.factory import get_inquiry_service
from app.modules.inquiry.web_helpers import (
    customer_code_column_from_request,
    adjustments_from_request,
    header_rows_from_request,
    match_column_payload,
    match_columns_display,
    normalized_workbook_output_path,
    optional_match_columns,
    price_log_text,
    price_options_from_request,
    quote_output_paths,
    selected_match_columns,
    validated_user_upload_path,
    workbook_download_link,
    workbook_download_paths,
)
from app.modules.customers.factory import get_customer_service
from app.modules.quotes.factory import get_quote_service
from app.security import actor_name, can, can_any, permission_required, wants_json_response

logger = logging.getLogger(__name__)


def _write_quote_price_fields(price_cny: float, price_options: dict) -> dict:
    mode = price_options.get("price_mode")
    if mode == "tax":
        return {"tax_price": round(price_cny, 2), "currency": "CNY"}
    if mode == "net":
        net_price = (Decimal(str(price_cny)) / Decimal("1.1")).quantize(
            Decimal("1"),
            rounding=ROUND_HALF_UP,
        )
        return {"net_price": int(net_price), "currency": "CNY"}
    if mode == "usd":
        exchange_rate = float(price_options.get("exchange_rate") or 0)
        return {"tax_price": round(price_cny / 1.1 / exchange_rate, 2), "currency": "USD"}
    return {}


def _export_error(message: str, status: int = 400):
    if wants_json_response():
        return jsonify({"ok": False, "error": message}), status
    flash(message, "error")
    return redirect(url_for("index"))


def register(app) -> None:
    def _send_match_result_download(require_match_column: bool = False):
        return_link = wants_json_response()
        service = get_inquiry_service()
        if not service.catalog_available():
            return _export_error("请先上传产品目录。")

        upload_path = validated_user_upload_path()
        if not upload_path:
            return _export_error("询价源文件不存在，请重新上传。")

        match_columns = selected_match_columns() if require_match_column else optional_match_columns()
        if require_match_column and match_columns is None:
            return _export_error("请选择有效的匹配列。")
        match_columns = match_columns or []

        price_options, price_error = price_options_from_request()
        if price_error:
            return _export_error(price_error)
        if price_options.get("price_mode") != "none" and not can_any(
            "add_customer_prices", "edit_customer_prices", "delete_customer_prices"
        ):
            return _export_error("没有权限导出带单价的查询结果。", 403)
        try:
            adjustments = adjustments_from_request()
        except ValueError as exc:
            return _export_error(str(exc))
        if adjustments and not can("edit_customer_prices"):
            return _export_error("没有权限调整本次报价产品或单价。", 403)

        original_filename = request.form.get("original_filename") or upload_path.name
        output_name = Path(request.form.get("output_name") or "").name
        output_path = (
            user_output_dir() / output_name
            if output_name
            else result_output_path(original_filename, fallback_suffix=upload_path.suffix)
        )
        output_path, export_path = workbook_download_paths(
            normalized_workbook_output_path(output_path, upload_path.suffix), return_link,
        )
        try:
            summary = service.analyze_workbook(
                upload_path,
                export_path,
                match_column=match_column_payload(match_columns),
                header_rows=header_rows_from_request(upload_path),
                write_output=True,
                options=parse_price_options(price_options, default="none"),
                adjustments=adjustments,
            )
            detail_prefix = f"手动选择 {match_columns_display(match_columns)} 列；" if match_columns else ""
            service.record_export(
                original_filename,
                summary,
                detail_prefix,
                detail_suffix=price_log_text(price_options),
                actor=actor_name(),
            )
            if return_link:
                export_path.replace(output_path)
        except ValueError as exc:
            return _export_error(f"生成失败：{exc}")
        except Exception:
            logger.exception("Inquiry export failed")
            return _export_error("生成失败，请稍后重试。", 500)
        finally:
            if return_link:
                export_path.unlink(missing_ok=True)

        if return_link:
            return jsonify(ok=True, **workbook_download_link(output_path))
        return send_file(output_path, as_attachment=True)

    @app.post("/match/download")
    @permission_required("generate_match")
    def download_match_result():
        return _send_match_result_download()

    @app.post("/match/column/download")
    @permission_required("generate_match")
    def download_match_column_result():
        return _send_match_result_download(require_match_column=True)

    @app.post("/match/write-quotes")
    @permission_required("add_customer_prices")
    def write_match_quotes():
        service = get_inquiry_service()

        if not service.catalog_available():
            return _export_error("请先上传产品目录。")

        upload_path = validated_user_upload_path()
        if not upload_path:
            return _export_error("询价源文件不存在，请重新上传。")

        customer_name = request.form.get("customer_name", "").strip()
        if not customer_name:
            return _export_error("写入报价前请填写客户名称。")
        if not get_customer_service().find_by_name(customer_name):
            return _export_error(f"客户 {customer_name} 未登记，请先在客户列表中新增。")

        price_options, price_error = price_options_from_request()
        if price_error:
            return _export_error(price_error)
        try:
            adjustments = adjustments_from_request()
        except ValueError as exc:
            return _export_error(str(exc))
        if adjustments and not can("edit_customer_prices"):
            return _export_error("没有权限调整本次报价产品或单价。", 403)
        if price_options.get("price_mode") == "none":
            return _export_error("未选择单价方式，无法写入报价；请先在下载弹窗中选择含税或不含税单价。")

        match_columns = optional_match_columns() or []
        customer_code_column = customer_code_column_from_request()
        original_filename = request.form.get("original_filename") or upload_path.name
        remark = request.form.get("remark", "").strip()
        output_path, temporary_path = quote_output_paths(original_filename, upload_path.suffix)
        try:
            summary = service.analyze_workbook(
                upload_path,
                temporary_path,
                match_column=match_column_payload(match_columns),
                header_rows=header_rows_from_request(upload_path),
                write_output=True,
                options=parse_price_options(price_options, default="none"),
                customer_code_column=customer_code_column,
                adjustments=adjustments,
            )
            temporary_path.replace(output_path)
        except ValueError as exc:
            temporary_path.unlink(missing_ok=True)
            output_path.unlink(missing_ok=True)
            return _export_error(f"生成失败：{exc}")
        except Exception:
            logger.exception("Quote write-back analysis failed")
            temporary_path.unlink(missing_ok=True)
            output_path.unlink(missing_ok=True)
            return _export_error("生成失败，请稍后重试。", 500)

        rows_data: list[dict] = []
        seen_keys: set[tuple[str, str]] = set()
        skipped = 0
        actor = actor_name()
        try:
            attachment_path = output_path.resolve().relative_to(OUTPUT_DIR.resolve()).as_posix()
        except ValueError:
            output_path.unlink(missing_ok=True)
            return _export_error("报价文件保存位置无效。", 500)
        for row in summary["rows"]:
            bld_no = str(row.get("bld_no") or "").strip()
            price_cny = row.get("price_cny")
            if not bld_no or " / " in bld_no or price_cny is None:
                skipped += 1
                continue
            customer_product_code = str(row.get("customer_product_code") or "").strip()
            key = (bld_no, customer_product_code)
            if key in seen_keys:
                continue
            seen_keys.add(key)
            data = {
                "customer_name": customer_name,
                "bld_no": bld_no,
                "customer_product_code": customer_product_code,
                "quoted_by": actor,
                "source_type": "excel",
                "source_text": original_filename,
                "attachment_path": attachment_path,
                "remark": remark,
            }
            data.update(_write_quote_price_fields(float(price_cny), price_options))
            rows_data.append(data)

        try:
            written_records, service_skipped, quote_no = get_quote_service().create_many(rows_data, actor=actor)
        except Exception:
            logger.exception("Quote write-back failed")
            output_path.unlink(missing_ok=True)
            return _export_error("写入报价失败，请稍后重试。", 500)
        skipped += service_skipped
        written = len(written_records)
        if not written:
            output_path.unlink(missing_ok=True)
            return _export_error("没有可写入的报价行：需要命中有 BLD 号且带单价的条目。")

        quotes_url = url_for("quote_web.quotes", customer_name=customer_name, quote_no=quote_no) + "#quote-results"
        if wants_json_response():
            return jsonify(
                {
                    "ok": True,
                    "written": written,
                    "skipped": skipped,
                    "quote_no": quote_no,
                    "quotes_url": quotes_url,
                    "download_url": url_for("download", name=download_name(output_path)),
                    "download_filename": output_path.name,
                }
            )
        flash(f"已写入 {written} 条报价记录（跳过 {skipped} 条未命中或无单价行）。", "success")
        return redirect(quotes_url)

    @app.post("/match/drawings/download")
    @permission_required("generate_match")
    def download_match_drawings():
        service = get_inquiry_service()
        if not service.catalog_available():
            flash("请先上传产品目录。", "error")
            return redirect(url_for("index"))

        upload_path = validated_user_upload_path()
        if not upload_path:
            flash("询价源文件不存在，请重新上传。", "error")
            return redirect(url_for("index"))

        match_columns = optional_match_columns()
        original_filename = request.form.get("original_filename") or upload_path.name
        safe_original = clean_original_filename(original_filename, fallback_suffix=upload_path.suffix)
        source_stem = Path(safe_original).stem or "inquiry"
        zip_path = unique_prefixed_path(
            user_output_dir(),
            f"drawings-{datetime.now().strftime('%y%m%d')}-{user_file_label()}-{source_stem}.zip",
        )
        try:
            adjustments = adjustments_from_request()
            if adjustments and not can("edit_customer_prices"):
                return _export_error("没有权限调整本次询价。", 403)
            summary = service.analyze_workbook(
                upload_path,
                user_output_dir() / "__drawing-match-preview.xlsx",
                match_column=match_column_payload(match_columns),
                header_rows=header_rows_from_request(upload_path),
                write_output=False,
                adjustments=adjustments,
            )
            detail_prefix = f"手动选择 {match_columns_display(match_columns)} 列；" if match_columns else ""
            service.package_drawings(
                summary["rows"],
                zip_path,
                detail_prefix=detail_prefix,
                matched=summary["matched"],
                actor=actor_name(),
            )
        except ValueError as exc:
            flash(f"图纸打包失败：{exc}", "error")
            return redirect(url_for("index"))
        except Exception:
            logger.exception("Inquiry drawing package failed")
            flash("图纸打包失败，请稍后重试。", "error")
            return redirect(url_for("index"))

        return send_file(zip_path, as_attachment=True)
