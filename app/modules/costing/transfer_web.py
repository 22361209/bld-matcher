"""Authenticated operational pages for adopting a reviewed ledger."""
from __future__ import annotations

from flask import Blueprint, Response, current_app, flash, jsonify, redirect, render_template, request, url_for

from app.security import actor_name, permission_required, wants_json_response

from . import local_cutover
from .transfer_codec import transfer_chunks
from .transfer_preview_service import CostingTransferPreviewService
from .transfer_service import CostingTransferService
from .trial_security import permission_required as trial_permission_required
from .web_support import import_owner, register_error_handlers, service, template_context


def _preview_service() -> CostingTransferPreviewService:
    return current_app.extensions["costing_transfer_previews"]


def register_transfer_routes(app, *, trial: bool = False) -> None:
    blueprint = Blueprint("costing_transfer", __name__, url_prefix="/costs/transfer")
    protect = trial_permission_required("view_cost_details") if trial else permission_required("manage_users")

    @blueprint.get("/export")
    @protect
    def export():
        snapshot = CostingTransferService(service().db_path).export_snapshot()
        response = Response(transfer_chunks(snapshot), mimetype="application/json")
        response.headers["Content-Disposition"] = 'attachment; filename="costing-trial-transfer.json"'
        response.headers["Cache-Control"] = "no-store"
        return response

    if not trial:
        @app.before_request
        def protect_pending_ledger():
            section = request.path.split("/", 2)[1]
            if (section in {"costs", "business-data-sync"}
                    and request.endpoint not in {"costing_transfer.page", "costing_transfer.preview", "costing_transfer.apply"}
                    and local_cutover.pending(service().db_path)):
                return Response("本机正在切换成本账本，请完成接入后再刷新。", status=503, content_type="text/plain; charset=utf-8")
            return None

        @blueprint.get("")
        @permission_required("manage_users")
        @permission_required("manage_costs")
        def page():
            return render_template("costing_transfer.html", preview=None, preview_token="",
                                   cutover=local_cutover.report(service().db_path), **template_context())

        @blueprint.post("/preview")
        @permission_required("manage_users")
        @permission_required("manage_costs")
        def preview():
            result, token = _preview_service().preview(request.files.get("file"), owner=import_owner(),
                                                       replace_local=request.form.get("replace_local") == "1")
            if wants_json_response():
                return jsonify(ok=True, preview=result, preview_token=token)
            return render_template("costing_transfer.html", preview=result, preview_token=token, **template_context())

        @blueprint.post("/apply")
        @permission_required("manage_users")
        @permission_required("manage_costs")
        def apply():
            raw = request.get_json(silent=True) if request.is_json else request.form
            token = raw.get("preview_token", "") if raw else ""
            result = _preview_service().apply(token, owner=import_owner(), actor=actor_name(),
                                              replace_local=bool(raw and raw.get("replace_local") == "1"))
            if wants_json_response() or request.is_json:
                return jsonify(ok=True, **result)
            if result.get("replacing"):
                flash("本机成本账本已切换，原成本单及其修订已由本次首版替换。", "success")
                return redirect(url_for("costing_transfer.page"))
            flash(f"已接入规范成本资料，共 {result['records']} 个型号，原修改历史已保留。", "success")
            return redirect(url_for("costing.index"))

    register_error_handlers(blueprint)
    app.register_blueprint(blueprint)
