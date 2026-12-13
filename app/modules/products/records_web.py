from __future__ import annotations

import json
import logging
from datetime import datetime
from html import escape

from flask import Response, abort, flash, jsonify, redirect, render_template, request, url_for

from app.config import DATA_DIR
from app.drawings import validate_product_drawing_file
from app.locks import ImportLockError, import_lock
from app.platform.record_revision import EditConflict, record_revision
from app.modules.products.brand_normalization import (
    BrandNormalizationConflictError,
    BrandNormalizationPreviewChangedError,
)
from app.modules.products.factory import get_product_service
from app.modules.products.presentation import product_web_payload
from app.modules.products.service import ProductNotFoundError
from app.product_media import validate_product_image_file
from app.security import actor_name, can, permission_required, wants_json_response


logger = logging.getLogger(__name__)


def _pending_product_images() -> list[tuple[int, object]]:
    files = []
    for image_slot in range(1, 6):
        image_file = request.files.get(f"product_image_{image_slot}")
        if not image_file and image_slot == 1:
            image_file = request.files.get("product_image")
        if image_file and image_file.filename:
            validate_product_image_file(image_file)
            files.append((image_slot, image_file))
    return files


def _embedded_product_done_response(*, ok: bool, message: str, status: int = 200) -> Response:
    fallback = url_for("products")
    payload = json.dumps(
        {"type": "bld:product-mutated", "ok": ok, "message": message},
        ensure_ascii=False,
    ).replace("</", "<\\/")
    return Response(
        f"""<!doctype html>
<html lang="zh-CN">
  <head><meta charset="utf-8"><title>产品已保存</title></head>
  <body>
    <p>{escape(message)}</p>
    <script>
      if (window.parent && window.parent !== window) {{
        window.parent.postMessage({payload}, window.location.origin);
      }} else {{
        window.location.href = {fallback!r};
      }}
    </script>
  </body>
</html>""",
        status=status,
        mimetype="text/html",
    )


def _brand_normalization_error(message: str, status: int):
    if wants_json_response():
        return jsonify({"ok": False, "error": message}), status
    flash(message, "error")
    return redirect(url_for("products"))


def register(app) -> None:
    @app.post("/products/brands/normalize")
    @permission_required("import_catalog")
    def normalize_product_brands():
        if request.form.get("confirmation") != "normalize-product-brands-v1":
            return _brand_normalization_error("缺少品牌清洗确认标记，未修改任何数据。", 400)
        expected_digest = request.form.get("snapshot_digest", "").strip()
        backup_path = (
            DATA_DIR
            / "local-backups"
            / f"before-product-brand-normalization-{datetime.now().strftime('%Y%m%d-%H%M%S-%f')}.sqlite3"
        )
        try:
            actor = actor_name()
            with import_lock(actor, "产品品牌清洗"):
                result = get_product_service().normalize_brands(
                    backup_path=backup_path,
                    expected_digest=expected_digest,
                    actor=actor,
                )
        except ImportLockError as exc:
            return _brand_normalization_error(str(exc), 409)
        except BrandNormalizationPreviewChangedError as exc:
            return _brand_normalization_error(str(exc), 409)
        except BrandNormalizationConflictError as exc:
            return _brand_normalization_error(str(exc), 409)
        except ValueError as exc:
            return _brand_normalization_error(str(exc), 400)
        except Exception:
            logger.exception(
                "Product brand normalization failed",
                extra={"error_code": "product.brand_normalization_failed"},
            )
            return _brand_normalization_error(
                "品牌清洗失败，数据未修改，请稍后重试。",
                500,
            )
        if wants_json_response():
            return jsonify(
                {
                    "ok": True,
                    "changed_count": result.changed_count,
                    "backup": f"local-backups/{result.backup_path.name}",
                }
            )
        flash(f"产品品牌清洗完成，共规范 {result.changed_count} 条。", "success")
        return redirect(url_for("products"))

    @app.get("/products/new")
    @permission_required("view_products")
    @permission_required("edit_products")
    def new_product():
        return render_template("product_form.html", product=None)

    @app.get("/products/<int:product_id>/edit")
    @permission_required("view_products")
    @permission_required("edit_products")
    def edit_product(product_id: int):
        try:
            record = get_product_service().get(product_id)
            product = product_web_payload(
                record,
                include_price=can("view_catalog_prices"), include_drawing=can("view_product_drawings"),
            )
        except ProductNotFoundError:
            flash("产品不存在。", "error")
            return redirect(url_for("products"))
        return render_template("product_form.html", product=product, revision=record_revision(record.web_payload()),
                               embedded=request.args.get("embedded") == "1")

    @app.post("/products/save")
    @permission_required("edit_products")
    def save_product():
        embedded = request.form.get("embedded") == "1"
        if request.form.get("price_cny", "").strip() and not can("edit_catalog_prices"):
            abort(403)
        drawing_file = request.files.get("drawing")
        if drawing_file and drawing_file.filename and not can("view_product_drawings"):
            abort(403)
        try:
            image_files = _pending_product_images()
            if drawing_file and drawing_file.filename:
                validate_product_drawing_file(drawing_file)
            data = {
                "bld_no": request.form.get("bld_no", ""),
                "series": request.form.get("series", ""),
                "item": request.form.get("item", ""),
                "oe_no_1": request.form.get("oe_no_1", ""),
                "oe_no_2": request.form.get("oe_no_2", ""),
                "models": request.form.get("models", ""),
                "price_cny": request.form.get("price_cny", ""),
                "product_status": request.form.get("product_status", ""),
                "image_path": request.form.get("image_path", ""),
                "active": request.form.get("active", "0"),
            }
            for field in ("item_zh", "models_zh", "catalog_visible_en", "catalog_visible_zh"):
                if field in request.form:
                    data[field] = request.form.getlist(field)[-1]
            copy_source_product_id = request.form.get("copy_source_product_id", "").strip()
            if copy_source_product_id:
                try:
                    source_product_id = int(copy_source_product_id)
                except ValueError as exc:
                    raise ValueError("复制来源无效，请重新选择产品。") from exc
                get_product_service().copy_as_new(
                    data=data,
                    source_product_id=source_product_id,
                    expected_source_revision=request.form.get("copy_source_revision", ""),
                    copy_drawing=can("view_product_drawings"),
                    actor=actor_name(),
                    image_files=image_files,
                    drawing_file=drawing_file if drawing_file and drawing_file.filename else None,
                )
            else:
                get_product_service().save(
                    data,
                    actor=actor_name(),
                    image_files=image_files,
                    drawing_file=drawing_file if drawing_file and drawing_file.filename else None,
                    preserve_blank_price="price_cny" not in request.form or not can("edit_catalog_prices"),
                    expected_revision=request.form.get("revision", ""),
                )
        except EditConflict as exc:
            if wants_json_response():
                raise
            fields = ("bld_no", "series", "item", "item_zh", "oe_no_1", "oe_no_2", "models", "models_zh", "product_status")
            draft: dict[str, object] = {field: request.form.get(field, "") for field in fields}
            if can("edit_catalog_prices"):
                draft["price_cny"] = request.form.get("price_cny", "")
            for field in ("active", "catalog_visible_en", "catalog_visible_zh"):
                draft[field] = request.form.getlist(field)[-1:] == ["1"]
            current = get_product_service().find_by_bld(str(draft["bld_no"]), active_only=False) if can("view_products") else None
            return render_template(
                "product_form.html", product=draft, embedded=embedded, revision=request.form.get("revision", ""),
                edit_conflict=str(exc), latest_id=current.id if current else None, pending_files=any(request.files.values()),
            ), 409
        except ProductNotFoundError:
            message = "复制来源已不存在，请刷新目录后重试。"
            if wants_json_response():
                return jsonify({"ok": False, "error": message}), 404
            if embedded:
                return _embedded_product_done_response(ok=False, message=message, status=404)
            flash(message, "error")
            return redirect(url_for("products"))
        except ValueError as exc:
            message = f"保存失败：{exc}"
            if wants_json_response():
                return jsonify({"ok": False, "error": message}), 400
            if embedded:
                return _embedded_product_done_response(ok=False, message=message, status=400)
            flash(message, "error")
            return redirect(url_for("products"))
        except Exception:
            logger.exception("Product save failed")
            message = "保存失败，请稍后重试。"
            if wants_json_response():
                return jsonify({"ok": False, "error": message}), 500
            if embedded:
                return _embedded_product_done_response(ok=False, message=message, status=500)
            flash(message, "error")
            return redirect(url_for("products"))
        message = "产品已保存。"
        redirect_url = url_for("products", bld=data["bld_no"]) + "#products-results"
        if wants_json_response():
            return jsonify({"ok": True, "message": message, "redirect_url": redirect_url})
        if embedded:
            return _embedded_product_done_response(ok=True, message=message)
        flash(message, "success")
        return redirect(url_for("products", q=data["bld_no"]))

    @app.post("/products/<int:product_id>/deactivate")
    @permission_required("edit_products")
    def stop_product(product_id: int):
        try:
            get_product_service().deactivate(product_id, actor=actor_name(), expected_revision=request.form.get("revision", ""))
        except ProductNotFoundError:
            flash("产品不存在。", "error")
            return redirect(url_for("products"))
        flash("产品已停用，历史资料仍保留。", "success")
        return redirect(url_for("products"))

    @app.get("/products/<bld:bld_no>/rename", merge_slashes=False)
    @permission_required("view_products")
    @permission_required("rename_products")
    def rename_product_form(bld_no: str):
        product = get_product_service().find_by_bld(bld_no, active_only=False)
        if product is None:
            flash("产品不存在。", "error")
            return redirect(url_for("products"))
        return render_template("product_rename.html", product=product, revision=record_revision(product.web_payload()))

    @app.post("/products/<bld:bld_no>/rename", merge_slashes=False)
    @permission_required("view_products")
    @permission_required("rename_products")
    def rename_product(bld_no: str):
        new_bld_no = request.form.get("new_bld_no", "").strip()
        backup_path = (
            DATA_DIR
            / "local-backups"
            / f"before-bld-rename-{datetime.now().strftime('%Y%m%d-%H%M%S-%f')}.sqlite3"
        )
        try:
            get_product_service().rename_bld_no(
                bld_no, new_bld_no, expected_revision=request.form.get("revision", ""),
                actor=actor_name(),
                backup_path=backup_path,
            )
        except ValueError as exc:
            message = f"型号迁移失败：{exc}"
            if wants_json_response():
                return jsonify({"ok": False, "error": message}), 409 if isinstance(exc, EditConflict) else 400
            flash(message, "error")
            return redirect(url_for("rename_product_form", bld_no=bld_no))
        except Exception:
            logger.exception("Product BLD NO. rename failed")
            message = "型号迁移失败，请稍后重试。"
            if wants_json_response():
                return jsonify({"ok": False, "error": message}), 500
            flash(message, "error")
            return redirect(url_for("rename_product_form", bld_no=bld_no))
        message = f"产品 {bld_no} 已成功迁移为 {new_bld_no}。"
        if wants_json_response():
            return jsonify({"ok": True, "message": message, "redirect_url": url_for("products", bld=new_bld_no)})
        flash(message, "success")
        return redirect(url_for("products", bld=new_bld_no))

    @app.post("/products/<int:product_id>/delete")
    @permission_required("edit_products")
    def remove_product(product_id: int):
        embedded = request.form.get("embedded") == "1"
        product_record = get_product_service().delete(product_id, actor=actor_name(), expected_revision=request.form.get("revision", ""))
        product = product_record.web_payload() if product_record else None
        if not product:
            message = "产品不存在或已经删除。"
            if wants_json_response():
                return jsonify({"ok": False, "error": message}), 404
            if embedded:
                return _embedded_product_done_response(ok=False, message=message, status=404)
            flash(message, "error")
            return redirect(url_for("products"))
        message = f"产品 {product['bld_no']} 已删除。"
        if wants_json_response():
            return jsonify({"ok": True, "message": message})
        if embedded:
            return _embedded_product_done_response(ok=True, message=message)
        flash(message, "success")
        return redirect(url_for("products"))
