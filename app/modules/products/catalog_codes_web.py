from __future__ import annotations

from flask import flash, jsonify, redirect, request, url_for

from app.modules.products.factory import get_product_service
from app.platform.record_revision import EditConflict
from app.security import actor_name, permission_required, wants_json_response


def register(app) -> None:
    @app.post("/products/catalog-code")
    @permission_required("manage_aliases")
    def append_catalog_code():
        kind = request.form.get("code_kind", "")
        try:
            appended = get_product_service().append_catalog_code(
                request.form.get("bld_no", ""),
                request.form.get("source_code", ""),
                kind,
                request.form.get("product_revision", ""),
                actor=actor_name(),
            )
        except ValueError as exc:
            if wants_json_response():
                return jsonify({"ok": False, "error": str(exc)}), 409 if isinstance(exc, EditConflict) else 400
            flash(str(exc), "error")
        else:
            label = "OE 号" if kind == "oe" else "品牌号"
            message = f"已加入产品目录的{label}，重新查询即可匹配。" if appended else f"该号码已在所选产品的{label}列表中。"
            if wants_json_response():
                return jsonify({"ok": True, "appended": appended, "message": message})
            flash(message, "success")
        return redirect(url_for("index"))
