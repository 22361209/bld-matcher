from __future__ import annotations

from datetime import datetime
from pathlib import Path

from flask import abort, flash, jsonify, redirect, render_template, request, send_file, url_for

from app.config import CATALOG_PATH, OUTPUT_DIR
from app.helpers import all_recent_outputs, download_name, user_output_dirs, user_recent_outputs
from app.matcher import ProductCatalog, catalog_summary
from app.modules.business_sync.access import SyncPermissionError, require_package_access
from app.modules.inquiry.factory import get_inquiry_service
from app.modules.products.factory import get_product_service
from app.platform.retention import MATERIAL_OUTPUT_PATTERN
from app.security import can, permission_required


QUICK_FILTER_LABELS = {
    "bld": "只看BLD号",
    "oe": "只看OE号",
    "brand": "只看品牌号",
}
QUICK_QUERY_MAX_CHARS = 5000


def _quick_filter(value: str) -> str:
    return value if value in QUICK_FILTER_LABELS else ""


def _quick_results(query: str, *, catalog: ProductCatalog | None) -> list[dict]:
    if not query or catalog is None:
        return []
    return get_inquiry_service().quick_search(query, catalog=catalog)


def _is_inquiry_result(path: Path) -> bool:
    name = path.name.lower()
    if name.startswith(".") or path.suffix.lower() not in {".xls", ".xlsx"}:
        return False
    return "catalog-export" not in name and "料单" not in path.name


def _can_read_workbook(path: Path) -> bool:
    if can("view_catalog_prices") or path.suffix.lower() not in {".xls", ".xlsx"}:
        return True
    resolved = path.resolve()
    for root in user_output_dirs():
        if root.resolve() / "unpriced" in resolved.parents:
            return True
        if resolved.parent == root.resolve() and path.name.startswith(root.name.partition("-")[2] + "-"):
            return bool(MATERIAL_OUTPUT_PATTERN.search(path.name) and can("generate_material_sheet"))
    return False


def _operation_user(path: Path) -> str:
    parts = path.relative_to(OUTPUT_DIR).parts
    parent = parts[0] if len(parts) > 1 else ""
    if not parent.startswith("u") or "-" not in parent:
        return "历史文件"
    return parent.split("-", 1)[1] or parent


def _history_rows(paths: list[Path], query: str) -> list[dict]:
    needle = query.strip().lower()
    rows = []
    for path in paths:
        if not _is_inquiry_result(path) or not _can_read_workbook(path):
            continue
        operator = _operation_user(path)
        if needle and needle not in path.name.lower() and needle not in operator.lower():
            continue
        stat = path.stat()
        rows.append(
            {
                "path": path,
                "name": path.name,
                "operator": operator,
                "kind": path.suffix.lower().lstrip(".").upper(),
                "updated_at": datetime.fromtimestamp(stat.st_mtime).strftime("%Y-%m-%d %H:%M"),
            }
        )
    return rows[:80]


def _load_history_rows(query: str) -> list[dict]:
    output_candidates = (
        all_recent_outputs(limit=500) if can("manage_users") else user_recent_outputs(limit=500)
    )
    return _history_rows(output_candidates, query)


def _history_payload(query: str) -> dict:
    rows = _load_history_rows(query)
    return {
        "count": len(rows),
        "rows": [
            {
                "name": row["name"],
                "kind": row["kind"],
                "operator": row["operator"],
                "updated_at": row["updated_at"],
                "download_url": url_for("download", name=download_name(row["path"])),
            }
            for row in rows
        ],
    }


def register(app) -> None:
    @app.get("/")
    @permission_required("generate_match")
    def index():
        history_query = request.args.get("history_q", "").strip()
        quick_oe = request.args.get("quick_oe", "").strip()
        quick_filter = _quick_filter(request.args.get("quick_filter", "").strip())
        product_service = get_product_service()
        catalog = product_service.catalog()
        stats = product_service.stats().as_dict()
        history_files = _load_history_rows(history_query) if history_query else []
        quick_results = (
            _quick_results(quick_oe, catalog=catalog) if can("generate_match") else []
        )
        return render_template(
            "index.html",
            catalog_summary=catalog_summary(catalog) if catalog else None,
            legacy_alias_conflicts=catalog.legacy_alias_conflicts if catalog and can("manage_aliases") else (),
            product_stats=stats,
            catalog_path=CATALOG_PATH if CATALOG_PATH.exists() else None,
            quick_oe=quick_oe,
            quick_filter=quick_filter,
            quick_filter_labels=QUICK_FILTER_LABELS,
            quick_results=quick_results,
            history_query=history_query,
            history_files=history_files,
            history_loaded=bool(history_query),
        )

    @app.get("/inquiry/quick-search")
    @permission_required("generate_match")
    def inquiry_quick_search():
        quick_oe = request.args.get("quick_oe", "").strip()
        if not quick_oe or len(quick_oe) > QUICK_QUERY_MAX_CHARS:
            return "查询号码长度无效。", 400
        quick_filter = _quick_filter(request.args.get("quick_filter", "").strip())
        catalog = get_product_service().catalog()
        return render_template(
            "_quick_inquiry_results.html",
            quick_oe=quick_oe,
            quick_filter=quick_filter,
            quick_filter_labels=QUICK_FILTER_LABELS,
            quick_results=_quick_results(quick_oe, catalog=catalog),
        )

    @app.get("/history-files")
    @permission_required("generate_match")
    def inquiry_history_files():
        query = request.args.get("history_q", "").strip()
        return jsonify(_history_payload(query))

    @app.get("/download/<path:name>")
    @permission_required("generate_match")
    def download(name: str):
        candidates = []
        if "/" not in name:
            if can("manage_users"):
                candidates.append(OUTPUT_DIR / name)
            candidates.extend(root / name for root in user_output_dirs())
        candidates.append(OUTPUT_DIR / name)
        path = next((candidate.resolve() for candidate in candidates if candidate.is_file()), None)
        if not path or OUTPUT_DIR.resolve() not in path.parents:
            flash("文件不存在。", "error")
            return redirect(url_for("index"))
        if not can("manage_users"):
            if not any(root.resolve() in path.parents for root in user_output_dirs()):
                flash("当前账号没有权限下载这个文件。", "error")
                return redirect(url_for("index"))
        if not _can_read_workbook(path):
            abort(403)
        if {"采购合同", "销售合同"}.intersection(path.relative_to(OUTPUT_DIR.resolve()).parts) and not can("view_contracts"):
            abort(403)
        filename = path.name.casefold()
        if filename.startswith("drawings-") and filename.endswith(".zip") and not can("view_product_drawings"):
            abort(403)
        if filename.startswith("business-data-") and filename.endswith(".tar.gz"):
            try:
                require_package_access(path)
            except SyncPermissionError as exc:
                abort(403, description=str(exc))
            except ValueError:
                abort(404)
        return send_file(path, as_attachment=True)
