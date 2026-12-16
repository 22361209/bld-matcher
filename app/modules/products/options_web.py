from __future__ import annotations

import json
import logging

from flask import flash, jsonify, redirect, render_template, request, url_for

from app.helpers import PRODUCT_IMAGE_SLOT_FIELDS, product_image_urls
from app.modules.products.domain import (
    PRODUCT_OPTION_KINDS,
    ProductFilterValidationError,
    build_product_filters,
)
from app.modules.products.factory import get_product_service
from app.modules.products.catalog_language import ITEM_TRANSLATIONS
from app.platform.record_revision import EditConflict, record_revision
from app.security import actor_name, can, permission_required


logger = logging.getLogger(__name__)


def register(app) -> None:
    @app.get("/products/options")
    @permission_required("view_products")
    def product_options():
        data = get_product_service().option_data()
        rows = [r for r in data["rows"] if r["active"] and not r["merged_into"]]
        payload = {
            "brands": [r["value"] for r in rows if r["kind"] == "brand"],
            "items": [r["value"] for r in rows if r["kind"] == "item"],
            "item_translations": {**ITEM_TRANSLATIONS, **{r["value"]: r["zh"] for r in rows if r["kind"] == "item"}},
            "statuses": [r["zh"] or r["en"] for r in rows if r["kind"] == "product_status"],
        }
        if request.args.get("bilingual") == "1":
            payload["option_data"] = data
        response = jsonify(payload)
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.get("/products/lookup")
    @permission_required("view_products")
    def product_lookup():
        active_only = request.args.get("active_only") == "1"
        try:
            filters = build_product_filters(
                {
                    "q": request.args.get("q", ""),
                    "status": "active" if active_only else "all",
                }
            )
        except ProductFilterValidationError as exc:
            return jsonify({"ok": False, "error": f"筛选条件无效：{exc}"}), 400
        page = get_product_service().search(filters, limit=20, offset=0)
        include_details = request.args.get("details") == "1"
        include_media = request.args.get("media") == "1"
        rows = []
        for record in page.records:
            row = {
                "id": record.id,
                "bld_no": record.bld_no,
                "item": getattr(record, "display_item", None) or record.item,
                "series": getattr(record, "display_series", None) or record.series,
            }
            if request.args.get("add_code") == "1" and can("manage_aliases"):
                row["revision"] = record_revision(record.web_payload())
            if include_details:
                row.update(
                    {
                        "product_status": getattr(record, "display_status_zh", None) or record.product_status,
                        "active": record.active,
                    }
                )
                if can("view_catalog_prices"):
                    row["price_cny"] = record.price_cny
            if include_media:
                image_payload = {"bld_no": record.bld_no}
                image_payload.update(
                    {
                        field: getattr(record, field, "") or ""
                        for field in PRODUCT_IMAGE_SLOT_FIELDS
                    }
                )
                row["image_gallery"] = product_image_urls(image_payload, allow_thumb_only=True)
            rows.append(row)
        response = jsonify(rows)
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.get("/product-options")
    @permission_required("manage_product_options")
    def product_option_values():
        view = request.args.get("view", "").strip()
        if view not in PRODUCT_OPTION_KINDS:
            view = "item"
        data = get_product_service().option_data(managing=True)
        return render_template("product_options.html", active_view=view, option_data=data)

    @app.post("/product-options/batch")
    @permission_required("manage_product_options")
    def save_product_options_batch():
        try:
            result = get_product_service().save_bilingual_options(
                request.form.get("view", ""), request.form.get("revision", ""),
                json.loads(request.form.get("rows", "")), json.loads(request.form.get("deleted_ids", "[]")),
                actor=actor_name(),
            )
        except EditConflict as exc:
            return jsonify(ok=False, error=str(exc)), 409
        except (json.JSONDecodeError, RecursionError):
            return jsonify(ok=False, error="基础信息格式无效。"), 400
        except ValueError as exc:
            return jsonify(ok=False, error=str(exc)), 400
        except Exception:
            logger.exception("Bilingual product option save failed", extra={"error_code": "options.save_failed"})
            return jsonify(ok=False, error="保存失败，本次修改已回滚。"), 500
        return jsonify(ok=True, option_data=result)

    @app.post("/product-options/quick")
    @permission_required("manage_product_options")
    def quick_product_option():
        try:
            result, oid = get_product_service().quick_option(
                request.form.get("kind", ""), request.form.get("revision", ""),
                request.form.get("en", ""), request.form.get("zh", ""), actor=actor_name(),
            )
        except EditConflict as exc:
            return jsonify(ok=False, error=str(exc)), 409
        except ValueError as exc:
            return jsonify(ok=False, error=str(exc)), 400
        except Exception:
            logger.exception("Bilingual product option create failed", extra={"error_code": "options.create_failed"})
            return jsonify(ok=False, error="新增失败，本次修改已回滚。"), 500
        return jsonify(ok=True, option_data=result, created_id=oid)

    @app.post("/product-options/save")
    @permission_required("manage_product_options")
    def save_product_option_value_route():
        kind = request.form.get("kind", "").strip()
        value = request.form.get("value", "")
        option_id_text = request.form.get("id", "").strip()
        option_id = int(option_id_text) if option_id_text.isdigit() else None
        try:
            get_product_service().save_option_value(kind, value, option_id=option_id, actor=actor_name())
        except ValueError as exc:
            flash(f"候选值保存失败：{exc}", "error")
            return redirect(url_for("product_option_values", view=kind))
        except Exception:
            logger.exception("Product option value save failed")
            flash("候选值保存失败，请稍后重试。", "error")
            return redirect(url_for("product_option_values", view=kind))
        flash("候选值已保存。", "success")
        return redirect(url_for("product_option_values", view=kind))

    @app.post("/product-options/delete")
    @permission_required("manage_product_options")
    def delete_product_option_value_route():
        option_id_text = request.form.get("id", "").strip()
        option_id = int(option_id_text) if option_id_text.isdigit() else None
        view = request.form.get("view", "").strip()
        try:
            if option_id is None:
                raise ValueError("缺少候选值编号。")
            get_product_service().delete_option_value(option_id, actor=actor_name())
        except ValueError as exc:
            flash(f"候选值删除失败：{exc}", "error")
            return redirect(url_for("product_option_values", view=view))
        except Exception:
            logger.exception("Product option value delete failed")
            flash("候选值删除失败，请稍后重试。", "error")
            return redirect(url_for("product_option_values", view=view))
        flash("候选值已删除，仅影响未来可选；已有产品数据保持不变。", "success")
        return redirect(url_for("product_option_values", view=view))

    @app.post("/product-options/move")
    @permission_required("manage_product_options")
    def move_product_option_value_route():
        option_id_text = request.form.get("id", "").strip()
        option_id = int(option_id_text) if option_id_text.isdigit() else None
        direction = request.form.get("direction", "").strip()
        view = request.form.get("view", "").strip()
        try:
            if option_id is None:
                raise ValueError("缺少候选值编号。")
            view = get_product_service().move_option_value(option_id, direction, actor=actor_name())
        except ValueError as exc:
            flash(f"候选值排序失败：{exc}", "error")
            return redirect(url_for("product_option_values", view=view))
        except Exception:
            logger.exception("Product option value move failed")
            flash("候选值排序失败，请稍后重试。", "error")
            return redirect(url_for("product_option_values", view=view))
        return redirect(url_for("product_option_values", view=view))
