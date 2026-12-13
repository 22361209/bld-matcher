from __future__ import annotations

import logging

from flask import abort, flash, jsonify, redirect, render_template, request, send_file, url_for

from app.helpers import (
    all_recent_outputs,
    product_image_thumb_url,
    product_image_url,
    user_file_label,
    user_output_dir,
    user_output_dirs,
    user_recent_outputs,
)
from app.security import actor_name, can, can_generate_contract_from_quote, permission_required, wants_json_response

from .factory import get_contract_service


logger = logging.getLogger(__name__)


def _render_contract_management(mode: str):
    output_reader = all_recent_outputs if can("manage_users") else user_recent_outputs
    context = get_contract_service().page_context(
        mode=mode,
        user_label=user_file_label(),
        output_reader=output_reader,
        history_type=request.args.get("contract_type", "all"),
        history_query=request.args.get("contract_q", ""),
        source_quote_no=request.args.get("source_quote_no", ""),
        quote_ids=request.args.getlist("quote_id"),
        language=request.args.get("language", ""),
    )
    return render_template("purchase_contracts.html", **context)


def register(app) -> None:
    @app.get("/contracts")
    @permission_required("view_contracts")
    def contracts():
        return _render_contract_management("purchase")

    @app.get("/purchase-contracts")
    @permission_required("view_contracts")
    def purchase_contracts():
        return _render_contract_management("purchase")

    @app.get("/contracts/sales")
    @permission_required("view_contracts")
    def sales_contracts():
        if request.args.get("source_quote_no") and not can_generate_contract_from_quote():
            abort(403)
        try:
            return _render_contract_management("sales")
        except ValueError as exc:
            flash(f"无法生成销售合同草稿：{exc}", "error")
            return redirect(url_for("quote_web.quotes") + "#quote-results")

    @app.get("/contracts/history/<path:name>/download")
    @permission_required("view_contracts")
    def download_contract_history(name: str):
        roots = None if can("manage_users") else user_output_dirs()
        path = get_contract_service().history_path(name, allowed_roots=roots)
        if path is None:
            abort(404)
        return send_file(path, as_attachment=True, download_name=path.name)

    @app.get("/contracts/documents/<int:document_id>/download")
    @permission_required("view_contracts")
    def download_contract_document(document_id: int):
        resolved = get_contract_service().document_path(document_id)
        if resolved is None:
            flash("销售合同文件不存在或无权访问。", "error")
            return redirect(url_for("quote_web.quotes") + "#quote-results")
        path, document = resolved
        return send_file(path, as_attachment=True, download_name=str(document["name"]))

    @app.get("/purchase-contracts/product-lookup")
    @permission_required("generate_contract")
    def purchase_contract_product_lookup():
        product = get_contract_service().lookup_product(request.args.get("bld", ""))
        if not product:
            return jsonify({"found": False})
        image_url = product_image_url(product)
        thumb_url = product_image_thumb_url(product)
        payload = {
            "found": True,
            "bld_no": product["bld_no"],
            "oe_no": product.get("oe_no_1") or "",
            "product_name": product.get("item") or "",
            "models": product.get("models") or "",
            "image_url": image_url,
            "thumb_url": thumb_url or image_url,
        }
        if can("view_catalog_prices"):
            payload["price_cny"] = product.get("price_cny")
        return jsonify(payload)

    @app.post("/purchase-contracts/generate")
    @permission_required("generate_contract")
    def generate_purchase_contract():
        try:
            output_path = get_contract_service().generate(
                "purchase",
                request.form,
                output_root=user_output_dir(),
                actor=actor_name(),
            )
        except ValueError as exc:
            flash(f"生成失败：{exc}", "error")
            return redirect(url_for("contracts"))
        except Exception:
            logger.exception("Purchase contract generation failed")
            flash("生成失败，请稍后重试。", "error")
            return redirect(url_for("contracts"))
        return send_file(output_path, as_attachment=True, download_name=output_path.name)

    @app.post("/sales-contracts/generate")
    @permission_required("generate_contract")
    def generate_sales_contract():
        if request.form.get("source_quote_no", "").strip() and not can_generate_contract_from_quote():
            abort(403)
        try:
            output_path = get_contract_service().generate(
                "sales",
                request.form,
                output_root=user_output_dir(),
                actor=actor_name(),
            )
        except ValueError as exc:
            if wants_json_response():
                return jsonify(ok=False, error=f"生成失败：{exc}"), 400
            flash(f"生成失败：{exc}", "error")
            return redirect(url_for("sales_contracts"))
        except Exception:
            logger.exception("Sales contract generation failed")
            if wants_json_response():
                return jsonify(ok=False, error="生成失败，请稍后重试。"), 500
            flash("生成失败，请稍后重试。", "error")
            return redirect(url_for("sales_contracts"))
        return send_file(output_path, as_attachment=True, download_name=output_path.name)
