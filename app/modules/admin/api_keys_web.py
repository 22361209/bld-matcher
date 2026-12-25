from __future__ import annotations

from flask import flash, make_response, redirect, render_template, request, url_for

from app.platform.api_principal import API_SCOPE_LABELS, DEFAULT_API_SCOPES
from app.platform.record_revision import EditConflict
from app.security import actor_name, permission_required

from .factory import get_admin_service


def _api_key_page(page, *, generated_token: str = "", edit_id: int | None = None, scope_error: str = ""):
    editing = None
    selected = DEFAULT_API_SCOPES
    if edit_id is not None:
        editing = next((key for key in page.keys if key["id"] == edit_id and key["usable"]), None)
        if not editing:
            flash("API Key 不存在或已失效，无法修改权限。", "error")
            return redirect(url_for("internal_api_key"))
        if scope_error and editing["revision"] != request.form.get("revision"):
            raise EditConflict("API Key 权限已变更，请重新打开并核对。")
        selected = request.form.getlist("scopes") if scope_error else editing["scopes"]
    return render_template(
        "internal_api_key.html", status=page.status, keys=page.keys, generated_token=generated_token,
        scope_labels=API_SCOPE_LABELS, selected_scopes=selected, editing_key=editing, scope_error=scope_error,
    )


def register(app) -> None:
    @app.get("/internal-api-key")
    @permission_required("manage_users")
    def internal_api_key():
        return _api_key_page(get_admin_service().api_keys(), edit_id=request.args.get("edit_id", type=int))

    @app.post("/internal-api-key/generate")
    @permission_required("manage_users")
    def generate_internal_api_key_route():
        name = request.form.get("name", "OpenClaw")
        scopes = request.form.getlist("scopes") if request.form.get("scope_selection_present") == "1" else None
        expires_at = request.form.get("expires_at", "").strip()
        try:
            token, page = get_admin_service().create_api_key(
                actor=actor_name(),
                name=name,
                scopes=scopes,
                expires_at=expires_at,
            )
        except ValueError as exc:
            flash(str(exc), "error")
            return redirect(url_for("internal_api_key"))
        flash("Internal API Key 已生成。请立即复制；离开本页后无法再次查看完整 Key。", "success")
        response = make_response(_api_key_page(page, generated_token=token))
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.post("/internal-api-key/<int:key_id>/scopes")
    @permission_required("manage_users")
    def update_internal_api_key_scopes_route(key_id: int):
        service = get_admin_service()
        try:
            changed = service.update_api_key_scopes(
                key_id, request.form.getlist("scopes"),
                actor=actor_name(), expected_revision=request.form.get("revision", ""),
            )
        except EditConflict:
            raise
        except ValueError as exc:
            return _api_key_page(service.api_keys(), edit_id=key_id, scope_error=str(exc)), 422
        flash("权限已保存，原 Key 在下次请求时生效。" if changed else "API Key 权限未变更。", "success")
        return redirect(url_for("internal_api_key", _anchor="api-key-list"))

    @app.post("/internal-api-key/delete")
    @permission_required("manage_users")
    def delete_internal_api_key_route():
        key_id_text = request.form.get("key_id", "").strip()
        key_id = int(key_id_text) if key_id_text.isdigit() else None
        changed = get_admin_service().delete_api_key(actor=actor_name(), key_id=key_id)
        flash("Internal API Key 已删除。" if changed else "当前没有可删除的 Internal API Key。", "success")
        return redirect(url_for("internal_api_key"))
