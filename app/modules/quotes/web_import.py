from __future__ import annotations

import logging
from pathlib import Path

from flask import flash, redirect, render_template, request, url_for

from app.helpers import user_upload_dir, user_upload_path
from app.security import actor_name

from .domain import QuoteValidationError
from .factory import get_quote_service
from .service import QuoteImportBusyError, QuoteImportError


logger = logging.getLogger(__name__)


def preview_response():
    file = request.files.get("quote_file")
    if not file or not file.filename:
        flash("请选择报价记录 Excel 文件。", "error")
        return redirect(url_for("quote_web.quotes"))
    if Path(file.filename).suffix.lower() not in {".xls", ".xlsx"}:
        flash("报价记录导入文件支持 .xls 和 .xlsx。", "error")
        return redirect(url_for("quote_web.quotes"))
    try:
        upload = user_upload_path(file.filename, prefix="quote-records")
        file.save(upload)
        service = get_quote_service(import_dir=upload.parent)
        preview = service.preview_import(
            upload, customer_name=request.form.get("customer_name", ""), currency=request.form.get("currency", ""),
        )
        token = service.encode_import_rows(preview["rows"]) if preview["counts"]["valid"] else ""
    except (QuoteValidationError, QuoteImportError) as exc:
        flash(str(exc), "error")
        return redirect(url_for("quote_web.quotes"))
    except OSError:
        logger.exception("Quote preview storage failed")
        flash("无法保存报价预览，请稍后重试。", "error")
        return redirect(url_for("quote_web.quotes"))
    return render_template("quote_import.html", preview=preview, payload=token)


def confirm_response():
    try:
        number, imported, skipped, replay = get_quote_service(import_dir=user_upload_dir()).confirm_import(
            request.form.get("payload", ""), actor=actor_name(),
        )
    except QuoteImportBusyError as exc:
        flash(str(exc), "error")
    except (QuoteImportError, QuoteValidationError) as exc:
        flash(f"导入数据无效：{exc}", "error")
    except Exception:
        logger.exception("Quote import failed")
        flash("导入失败，请稍后重试。", "error")
    else:
        if replay:
            flash(f"这份预览已导入报价单 {number}，没有重复新增记录。", "success")
        else:
            flash(f"报价记录导入完成：新增 {imported} 条，跳过 {skipped} 条。报价单 {number}", "success")
    return redirect(url_for("quote_web.quotes"))
