from __future__ import annotations

import logging
from datetime import datetime
from pathlib import Path
from typing import cast
from uuid import uuid4

from flask import abort, flash, redirect, render_template, request, send_file, url_for
from werkzeug.exceptions import HTTPException

from app.config import DATA_DIR
from app.helpers import user_file_label, user_output_dir, user_upload_dir, user_upload_path
from app.locks import ImportLockError, import_lock
from app.modules.costing.domain import CostingValidationError
from app.security import actor_name, can, permission_required

from .access import SyncPermissionError, current_access, permitted_datasets, require_package_access
from ._schema import DATE_DATASETS, DELETION_PERMISSIONS
from .infrastructure import DATASETS, PACKAGE_SUFFIX, BusinessSyncRepository
from .service import BusinessSyncService


logger = logging.getLogger(__name__)


def _service(*, write: bool = False) -> BusinessSyncService:
    from app.config import DB_PATH, DRAWING_DIR, MATERIAL_DRAWING_DIR, PRODUCT_IMAGE_DIR
    access = current_access()
    return BusinessSyncService(
        BusinessSyncRepository(
            DB_PATH,
            drawing_dir=DRAWING_DIR,
            image_dir=PRODUCT_IMAGE_DIR,
            material_drawing_dir=MATERIAL_DRAWING_DIR,
            development_file_dir=DATA_DIR / "development_files",
            access=access,
            allow_costing=access.allows("costing", write=write),
        )
    )


def _authorize_package(path: Path, *, write: bool = False) -> None:
    require_package_access(path, write=write)


def _selected() -> tuple[str, ...]:
    return tuple(key for key in DATASETS if key in request.form.getlist("dataset"))


def _uploaded_path() -> Path | None:
    raw_path = request.form.get("package_path", "")
    if not raw_path:
        return None
    path = Path(raw_path).expanduser().resolve()
    root = user_upload_dir(create=False).resolve()
    return path if root in path.parents and path.is_file() and path.name.endswith(PACKAGE_SUFFIX) else None


def _selected_actions(field: str, datasets: dict) -> dict[str, set[str]]:
    selected: dict[str, set[str]] = {}
    for value in request.form.getlist(field):
        key, separator, identity = value.partition(":")
        if separator and key in datasets and identity:
            selected.setdefault(key, set()).add(identity)
    return selected


def _customer_mappings() -> dict[str, str | None]:
    mappings: dict[str, str | None] = {}
    names = request.form.getlist("customer_mapping_name")
    targets = request.form.getlist("customer_mapping_target")
    for name, target in zip(names, targets):
        cleaned = name.strip()
        if cleaned:
            mappings[cleaned] = target.strip() or None
    return mappings


def register(app) -> None:
    @app.get("/business-data-sync")
    @permission_required("sync_product_data")
    def business_data_sync():
        return render_template("business_data_sync.html", datasets=permitted_datasets(), date_datasets=DATE_DATASETS, preview=None)

    @app.post("/business-data-sync/export")
    @permission_required("sync_product_data")
    def export_business_data_sync():
        selected = _selected()
        if not selected:
            flash("请至少选择一类业务数据。", "error")
            return redirect(url_for("business_data_sync"))
        export_id = f"{datetime.now().strftime('%Y%m%d-%H%M%S-%f')}-{uuid4().hex[:8]}"
        path = user_output_dir() / f"business-data-{user_file_label()}-{export_id}{PACKAGE_SUFFIX}"
        date_range = None
        if request.form.get("export_mode") == "date":
            date_range = (request.form.get("date_start", ""), request.form.get("date_end", ""))
        try:
            return send_file(
                _service().export(
                    output_path=path,
                    selected=selected,
                    date_range=date_range,
                    include_drawings=request.form.get("include_drawings") == "1",
                    include_images=request.form.get("include_images") == "1",
                    include_material_drawings=request.form.get("include_material_drawings") == "1",
                    actor=actor_name(),
                ),
                as_attachment=True,
            )
        except CostingValidationError as exc:
            flash(exc.message, "error")
            return redirect(url_for("business_data_sync"))
        except SyncPermissionError as exc:
            abort(403, description=str(exc))
        except ValueError as exc:
            flash(str(exc), "error")
            return redirect(url_for("business_data_sync"))
        except Exception:
            logger.exception("Business data package export failed")
            flash("业务数据包导出失败。", "error")
            return redirect(url_for("business_data_sync"))

    @app.post("/business-data-sync/preview")
    @permission_required("sync_product_data")
    def preview_business_data_sync():
        file = request.files.get("package")
        if not file or not file.filename or not file.filename.endswith(PACKAGE_SUFFIX):
            flash("请选择 .tar.gz 业务数据包。", "error")
            return redirect(url_for("business_data_sync"))
        path = user_upload_path(file.filename, prefix="business-data")
        file.save(path)
        try:
            _authorize_package(path)
            preview = _service().preview(path, permitted_deletions=current_access().deletions())
        except HTTPException:
            raise
        except SyncPermissionError as exc:
            abort(403, description=str(exc))
        except ValueError as exc:
            flash(str(exc), "error")
            return redirect(url_for("business_data_sync"))
        except Exception:
            logger.exception("Business data package preview failed")
            flash("业务数据包读取失败，请检查文件后重试。", "error")
            return redirect(url_for("business_data_sync"))
        writable = permitted_datasets(write=True)
        denied = [DATASETS[key][2] for key in cast(dict, preview["summary"]) if key not in writable]
        denied.extend(cast(list[str], preview["required_actions"]))
        if preview["required_customer_mappings"] and not preview["customer_options"] and not can("add_customers"):
            denied.append("新增客户或映射到已有客户")
        return render_template(
            "business_data_sync.html", datasets=permitted_datasets(), date_datasets=DATE_DATASETS, preview={**preview, "package_path": str(path)},
            import_denied_labels=denied,
        )

    @app.post("/business-data-sync/apply")
    @permission_required("sync_product_data")
    def apply_business_data_sync():
        path = _uploaded_path()
        if path is None:
            flash("数据包路径无效，请重新上传预览。", "error")
            return redirect(url_for("business_data_sync"))
        try:
            _authorize_package(path, write=True)
            actor = actor_name()
            with import_lock(actor, "业务数据包导入"):
                result = _service(write=True).apply(
                    path,
                    backup_path=DATA_DIR / "local-backups" / f"before-business-sync-{datetime.now().strftime('%Y%m%d-%H%M%S-%f')}.sqlite3",
                    actor=actor,
                    expected_token=request.form.get("preview_token", ""),
                    selected_conflicts=_selected_actions("use_package", DATASETS),
                    selected_deletions=_selected_actions("use_deletion", DELETION_PERMISSIONS),
                    permitted_deletions=current_access().deletions(),
                    customer_mappings=_customer_mappings(),
                    include_drawings=request.form.get("include_drawings") == "1",
                    include_images=request.form.get("include_images") == "1",
                    include_material_drawings=request.form.get("include_material_drawings") == "1",
                    deactivate_local_only=request.form.get("deactivate_local_only") == "1",
                )
        except ImportLockError as exc:
            flash(str(exc), "error")
            return redirect(url_for("business_data_sync"))
        except HTTPException:
            raise
        except SyncPermissionError as exc:
            abort(403, description=str(exc))
        except ValueError as exc:
            flash(str(exc), "error")
            return redirect(url_for("business_data_sync"))
        except Exception:
            logger.exception("Business data package apply failed")
            flash("业务数据包导入失败，已保留导入前备份。", "error")
            return redirect(url_for("business_data_sync"))
        flash(
            "业务数据导入完成："
            + "；".join(
                f"{DATASETS[key][2]}新增 {value['new']}、更新 {value['updated']}、冲突 {value['conflict']}"
                + (f"、忽略禁用 {value['ignored_inactive']}" if value["ignored_inactive"] else "")
                + (f"、删除 {value['deleted']}" if value.get("deleted") else "")
                for key, value in result.items()
            ),
            "success",
        )
        return redirect(url_for("business_data_sync"))
