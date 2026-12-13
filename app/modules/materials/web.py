from __future__ import annotations

import logging
from pathlib import Path
from uuid import uuid4
from typing import Any, cast

from flask import abort, flash, jsonify, redirect, render_template, request, send_file, session, url_for

from app.helpers import (
    all_recent_outputs,
    clean_original_filename,
    user_file_label,
    user_output_dir,
    user_recent_outputs,
    user_upload_path,
    user_upload_dir,
)
from app.security import actor_name, can, permission_required, wants_json_response

from app.platform.record_revision import EditConflict
from .edit_revision import material_edit_fields, material_revision
from .factory import get_material_service
from .infrastructure import MaterialImportBusyError
from .list_query import column_filters_from_request, pagination as build_pagination


logger = logging.getLogger(__name__)
MATERIAL_PAGE_SIZE = 50
MATERIAL_HISTORY_LIMIT = 500


def _request_page() -> int:
    try:
        return max(1, int(request.args.get("page", "1") or 1))
    except ValueError:
        return 1


def register(app) -> None:
    @app.get("/materials")
    @permission_required("generate_material_sheet")
    def materials():
        service = get_material_service()
        material_history_query = request.args.get("material_history_q", "").strip()
        output_reader = all_recent_outputs if can("manage_users") else user_recent_outputs
        material_history_files = service.history_rows(
            output_reader("*料单*.xlsx", limit=MATERIAL_HISTORY_LIMIT),
            material_history_query,
        )
        return render_template(
            "materials.html",
            show_material_items=False,
            material_file_stats=service.source_stats(),
            material_stats=service.stats(),
            material_history_files=material_history_files,
            material_history_query=material_history_query,
        )

    @app.get("/materials/items/history")
    @permission_required("manage_material_items")
    def legacy_material_items():
        service = get_material_service()
        query = request.args.get("q", "")
        status = request.args.get("status", "active")
        column_filters = column_filters_from_request()
        first_page = service.list_items(
            query=query,
            status=status,
            limit=MATERIAL_PAGE_SIZE,
            offset=0,
            column_filters=column_filters,
        )
        pagination = build_pagination(
            query,
            status,
            _request_page(),
            first_page.total,
            page_size=MATERIAL_PAGE_SIZE,
            column_filters=column_filters,
        )
        page_number = int(cast(Any, pagination["page"]))
        page = (
            first_page
            if page_number == 1
            else service.list_items(
                query=query,
                status=status,
                limit=MATERIAL_PAGE_SIZE,
                offset=(page_number - 1) * MATERIAL_PAGE_SIZE,
                column_filters=column_filters,
            )
        )
        material_filter_options = service.filter_options(
            query=query,
            status=status,
            column_filters=column_filters,
        )
        return render_template(
            "materials.html",
            show_material_items=True,
            material_file_stats=service.source_stats(),
            material_stats=page.stats,
            material_items=page.records, material_revision=material_revision,
            total_material_items=page.total,
            material_page_size=MATERIAL_PAGE_SIZE,
            pagination=pagination,
            query=query,
            status=status,
            material_filter_options=material_filter_options,
            material_column_filters=column_filters,
        )

    @app.get("/materials/template")
    @permission_required("manage_material_items")
    def download_material_template():
        path = get_material_service().create_template()
        return send_file(path, as_attachment=True, download_name="生产计划模板.xlsx")

    @app.post("/materials/generate")
    @permission_required("generate_material_sheet")
    def generate_materials():
        file = request.files.get("plan")
        if not file or not file.filename:
            flash("请选择生产计划 Excel 文件。", "error")
            return redirect(url_for("materials"))
        if Path(file.filename).suffix.lower() != ".xlsx":
            flash("生产计划请使用 .xlsx 文件。", "error")
            return redirect(url_for("materials"))
        upload_path = user_upload_path(file.filename, prefix="material-plan")
        file.save(upload_path)
        try:
            output_path, _summary = get_material_service().generate_sheet(
                upload_path,
                user_output_dir(),
                filename_prefix=f"{user_file_label()}-",
                actor=actor_name(),
            )
        except ValueError as exc:
            flash(f"生成失败：{exc}", "error")
            return redirect(url_for("materials"))
        except Exception:
            logger.exception("Material sheet generation failed")
            flash("生成失败，请稍后重试。", "error")
            return redirect(url_for("materials"))
        return send_file(output_path, as_attachment=True)

    @app.post("/materials/data")
    @permission_required("manage_material_items")
    def upload_material_data():
        try:
            if request.form.get("confirm") == "1":
                receipt = session.get("bom_import")
                preview_id = request.form.get("preview_id")
                if not preview_id or not isinstance(receipt, dict) or receipt.get("preview_id") != preview_id:
                    raise ValueError("此预览已失效，请在最新预览页确认或重新选择文件。")
                # Only the matching tab may consume the current preview.
                session.pop("bom_import")
                original_name, digest = receipt["original_name"], receipt["digest"]
                upload_path = user_upload_dir() / Path(receipt["basename"]).name
                if not upload_path.is_file():
                    raise ValueError("预览文件已失效，请重新选择文件。")
            else:
                file = request.files.get("material_data")
                if not file or not file.filename or Path(file.filename).suffix.lower() != ".xlsx":
                    raise ValueError("请选择材料数据 Excel 文件。")
                original_name = clean_original_filename(file.filename, fallback_suffix=".xlsx")
                preview_id = uuid4().hex
                upload_path = user_upload_path(original_name, prefix=f"material-{preview_id}")
                file.save(upload_path)
                preview = get_material_service().preview_import(upload_path)
                if preview["new"] and not preview["conflicts"]:
                    session["bom_import"] = {
                        "preview_id": preview_id, "basename": upload_path.name,
                        "original_name": original_name, "digest": preview["digest"],
                    }
                else:
                    session.pop("bom_import", None)
                    preview_id = None
                return render_template(
                    "material_import_preview.html", preview=preview, original=original_name, preview_id=preview_id
                )
            get_material_service().import_data(
                upload_path,
                original_name=original_name, digest=digest,
                actor=actor_name(),
            )
        except MaterialImportBusyError as exc:
            flash(str(exc), "error")
            return redirect(url_for("material_items"))
        except ValueError as exc:
            flash(f"材料数据读取失败：{exc}", "error")
            return redirect(url_for("material_items"))
        except Exception:
            logger.exception("Material data import failed")
            flash("材料数据导入失败，请稍后重试。", "error")
            return redirect(url_for("material_items"))
        flash("材料数据已更新并导入数据库。", "success")
        return redirect(url_for("material_items"))

    @app.get("/materials/items/new")
    @permission_required("manage_material_items")
    def new_material_item():
        return render_template("material_item_form.html", item=None)

    @app.get("/materials/items/<int:item_id>/edit")
    @permission_required("manage_material_items")
    def edit_material_item(item_id: int):
        item = get_material_service().get_item(item_id)
        if not item:
            flash("材料明细不存在。", "error")
            return redirect(url_for("material_items"))
        return render_template("material_item_form.html", **material_edit_fields(item), resolve_bom=request.args.get("resolve") == "1")

    @app.post("/materials/items/save")
    @permission_required("manage_material_items")
    def save_material_item():
        data = {
            "id": request.form.get("id", ""), "revision": request.form.get("revision", ""),
            "copy_from": request.form.get("copy_from", ""),
            "model": request.form.get("model", ""),
            "code": request.form.get("code", ""),
            "category": request.form.get("category", ""),
            "car": request.form.get("car", ""),
            "part": request.form.get("part", ""),
            "spec_text": request.form.get("spec_text", ""),
            "pieces": request.form.get("pieces", ""),
            "thickness": request.form.get("thickness", ""),
            "width": request.form.get("width", ""),
            "length": request.form.get("length", ""),
            "active": request.form.get("active", "0"),
        }
        for field in ("original_sync_id", "net_weight", "resolve_bom"):
            if field in request.form:
                data[field] = request.form[field]
        copy_json = bool(data["copy_from"]) and wants_json_response()
        try:
            get_material_service().save_item(data, actor=actor_name())
        except EditConflict as exc:
            if wants_json_response():
                return jsonify(ok=False, error=str(exc)), 409
            return render_template("material_item_form.html", item=data, revision=data["revision"],
                                   resolve_bom=data.get("resolve_bom") == "1", edit_conflict=str(exc)), 409
        except ValueError as exc:
            if copy_json:
                return jsonify(ok=False, error=str(exc)), 422
            flash(f"保存失败：{exc}", "error")
            return redirect(url_for("material_items"))
        except Exception:
            logger.exception("Material item save failed")
            if copy_json:
                return jsonify(ok=False, error="保存失败，请稍后重试。"), 500
            flash("保存失败，请稍后重试。", "error")
            return redirect(url_for("material_items"))
        flash("材料明细已保存。", "success")
        if data["copy_from"]:
            target = url_for("legacy_material_items", q=data["code"], status="inactive" if data["active"] == "0" else "active")
            return jsonify(ok=True, url=target) if copy_json else redirect(target)
        return redirect(url_for("material_items", q=data["model"]))

    @app.post("/materials/items/<int:item_id>/deactivate")
    @permission_required("manage_material_items")
    def stop_material_item(item_id: int):
        try:
            get_material_service().deactivate_item(item_id, actor=actor_name(), expected_revision=request.form.get("revision", ""))
        except EditConflict:
            raise
        except ValueError as exc:
            flash(str(exc), "error")
            return redirect(url_for("material_items"))
        flash("材料明细已停用。", "success")
        return redirect(url_for("material_items"))

    @app.get("/material-drawings")
    @permission_required("view_material_drawings")
    def material_drawings():
        context = get_material_service().drawing_page(
            query=request.args.get("q", ""),
            category=request.args.get("category", ""),
            selected_name=request.args.get("selected", ""),
        )
        return render_template("material_drawings.html", **context)

    @app.post("/material-drawings/upload")
    @permission_required("manage_material_items")
    def upload_material_drawing():
        file = request.files.get("drawing")
        if not file or not file.filename:
            flash("请选择物料图纸 PDF 文件。", "error")
            return redirect(url_for("material_drawings"))
        try:
            get_material_service().upload_drawing(file, actor=actor_name())
        except MaterialImportBusyError as exc:
            flash(str(exc), "error")
            return redirect(url_for("material_drawings"))
        except ValueError as exc:
            flash(str(exc), "error")
            return redirect(url_for("material_drawings"))
        except Exception:
            logger.exception("Material drawing upload failed")
            flash("物料图纸上传失败，请稍后重试。", "error")
            return redirect(url_for("material_drawings"))
        flash("物料图纸已上传。", "success")
        return redirect(url_for("material_drawings"))

    @app.get("/material-drawings/preview/<path:name>")
    @permission_required("view_material_drawings")
    def preview_material_drawing(name: str):
        path = get_material_service().drawing_path(name)
        if path is None:
            abort(404)
        return send_file(path, as_attachment=False, mimetype="application/pdf", download_name=path.name)

    @app.get("/material-drawings/<path:name>")
    @permission_required("view_material_drawings")
    def download_material_drawing(name: str):
        path = get_material_service().drawing_path(name)
        if path is None:
            abort(404)
        return send_file(path, as_attachment=True, download_name=path.name)
