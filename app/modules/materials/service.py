from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import datetime
from pathlib import Path

from .bom_common import TUBE_KINDS
from .domain import MaterialImportResult, MaterialPage, normalize_column_filters, normalize_status
from .infrastructure import MaterialFileAdapter


class MaterialService:
    def __init__(
        self,
        unit_of_work_factory,
        bootstrap: Callable[[], None],
        files: MaterialFileAdapter,
    ) -> None:
        self.unit_of_work_factory = unit_of_work_factory
        self.bootstrap = bootstrap
        self.files = files

    def bom_page(self, *args):
        self.bootstrap()
        with self.unit_of_work_factory() as work:
            return work.repository.bom_page(*args)

    def change_bom(self, data, actor):
        self.bootstrap()
        action = data.get("action")
        if (action == "attach" and data.get("tube_kind")) or (action in ("create", "copy") and data.get("kind") in TUBE_KINDS):
            from app.modules.tubes.factory import get_tube_service
            tube = get_tube_service().bom_detail(data.get("code", ""))
            data = dict(data, tube_code=tube["code"] if tube else "")
        elif action == "assembly_save" and hasattr(data, "getlist"):
            from app.modules.tubes.factory import get_tube_service
            tubes = get_tube_service()
            codes = data.getlist("child_code")
            kinds = data.getlist("new_kind")
            resolved = []
            for index, code in enumerate(codes):
                kind = kinds[index] if index < len(kinds) else ""
                tube = tubes.bom_detail(code) if kind in TUBE_KINDS else None
                resolved.append(tube["code"] if tube else "")
            data = data.copy()
            data.setlist("new_tube_code", resolved)
        with self.unit_of_work_factory() as work:
            work.repository.change_bom(data, actor)
            work.commit()

    def stats(self) -> dict[str, int]:
        self.bootstrap()
        with self.unit_of_work_factory() as unit_of_work:
            return unit_of_work.repository.stats()

    def list_items(
        self,
        *,
        query: str,
        status: str,
        limit: int,
        offset: int,
        column_filters: Mapping[str, object] | None = None,
    ) -> MaterialPage:
        self.bootstrap()
        normalized_status = normalize_status(status)
        safe_limit = max(1, min(500, int(limit)))
        safe_offset = max(0, int(offset))
        normalized_column_filters = normalize_column_filters(column_filters)
        with self.unit_of_work_factory() as unit_of_work:
            total = unit_of_work.repository.count(
                query=query, status=normalized_status, column_filters=normalized_column_filters
            )
            records = unit_of_work.repository.list(
                query=query,
                status=normalized_status,
                limit=safe_limit,
                offset=safe_offset,
                column_filters=normalized_column_filters,
            )
            stats = unit_of_work.repository.stats()
        return MaterialPage(records=records, total=total, limit=safe_limit, offset=safe_offset, stats=stats)

    def costing_candidates(self, code: str) -> list[dict[str, str | None]]:
        if not code.strip():
            return []
        self.bootstrap()
        with self.unit_of_work_factory() as unit_of_work:
            return unit_of_work.repository.costing_candidates(code.strip())

    def filter_options(
        self,
        *,
        query: str,
        status: str,
        column_filters: Mapping[str, object] | None = None,
    ) -> dict[str, list[dict[str, object]]]:
        normalized_status = normalize_status(status)
        normalized_column_filters = normalize_column_filters(column_filters)
        with self.unit_of_work_factory() as unit_of_work:
            return unit_of_work.repository.filter_options(
                query=query,
                status=normalized_status,
                column_filters=normalized_column_filters,
            )

    def get_item(self, item_id: int) -> dict[str, object] | None:
        self.bootstrap()
        with self.unit_of_work_factory() as unit_of_work:
            return unit_of_work.repository.get(item_id)

    def save_item(self, data: Mapping[str, object], *, actor: str) -> int:
        with self.unit_of_work_factory() as unit_of_work:
            item_id = unit_of_work.repository.save(data, actor=actor)
            unit_of_work.commit()
        return item_id

    def deactivate_item(self, item_id: int, *, actor: str, expected_revision: str | None = None) -> None:
        with self.unit_of_work_factory() as unit_of_work:
            unit_of_work.repository.deactivate(item_id, actor=actor, expected_revision=expected_revision)
            unit_of_work.commit()

    def create_template(self) -> Path:
        return self.files.create_template()

    def generate_sheet(
        self,
        plan_path: Path,
        output_dir: Path,
        *,
        filename_prefix: str,
        actor: str,
    ) -> tuple[Path, dict]:
        self.bootstrap()
        output_path: Path | None = None
        try:
            with self.unit_of_work_factory() as unit_of_work:
                rows = unit_of_work.repository.sheet_rows()
                if not rows:
                    raise ValueError("还没有可用的材料明细，请先上传或新增材料数据。")
                output_path, summary = self.files.generate_sheet(
                    rows,
                    plan_path,
                    output_dir,
                    filename_prefix=filename_prefix,
                )
                missing_text = f"，未匹配 {len(summary['missing'])} 个型号" if summary["missing"] else ""
                unit_of_work.repository.audit(
                    "生成生产料单",
                    "material_sheet",
                    output_path.name,
                    f"生产计划 {summary['plan_count']} 行，料单明细 {summary['detail_count']} 行，规格 {summary['spec_count']} 个{missing_text}",
                    actor=actor,
                )
                unit_of_work.commit()
            return output_path, summary
        except Exception:
            if output_path is not None:
                output_path.unlink(missing_ok=True)
            raise

    def preview_import(self, path):
        self.bootstrap()
        with self.unit_of_work_factory() as work:
            return work.repository.preview_import(path)

    def import_data(self, upload_path: Path, *, original_name: str, actor: str, digest: str = "") -> MaterialImportResult:
        with self.files.import_guard(actor):
            receipt = self.files.install_source(upload_path)
            try:
                with self.unit_of_work_factory() as unit_of_work:
                    imported = unit_of_work.repository.import_data(receipt.target, actor=actor, digest=digest)
                    unit_of_work.repository.audit(
                        "更新材料数据文件",
                        "material_data",
                        original_name,
                        f"型号 {receipt.stats['model_count']} 个，明细 {receipt.stats['detail_count']} 行；规格尺寸重算 {receipt.normalized} 行；导入数据库 {imported} 行",
                        actor=actor,
                    )
                    unit_of_work.commit()
            except Exception:
                self.files.rollback_source(receipt)
                raise
        return MaterialImportResult(imported=imported, normalized=receipt.normalized, stats=receipt.stats)

    def history_rows(self, paths: list[Path], query: str) -> list[dict[str, object]]:
        needle = query.strip().lower()
        rows = []
        for path in paths:
            parent = path.parent.name
            operator = parent.split("-", 1)[1] if parent.startswith("u") and "-" in parent else "历史文件"
            stat = path.stat()
            updated_at = datetime.fromtimestamp(stat.st_mtime).strftime("%Y-%m-%d %H:%M")
            haystack = " ".join([path.name, path.suffix.lower().lstrip(".").upper(), operator, updated_at]).lower()
            if needle and needle not in haystack:
                continue
            rows.append(
                {
                    "path": path,
                    "name": path.name,
                    "kind": path.suffix.lower().lstrip(".").upper(),
                    "operator": operator,
                    "updated_at": updated_at,
                }
            )
        return rows

    def drawing_page(self, *, query: str, category: str, selected_name: str) -> dict[str, object]:
        drawings, categories, total = self.files.filter_drawings(query=query, category=category)
        normalized_category = category if category in categories else ""
        selected = next((drawing for drawing in drawings if drawing["name"] == Path(selected_name).name), None)
        if selected is None and drawings:
            selected = drawings[0]
        return {
            "drawings": drawings,
            "selected_drawing": selected,
            "total_drawings": total,
            "categories": categories,
            "category": normalized_category,
            "query": query,
        }

    def upload_drawing(self, file, *, actor: str) -> Path:
        with self.files.import_guard(actor, "物料图纸上传"):
            destination = self.files.save_drawing(file)
            try:
                with self.unit_of_work_factory() as unit_of_work:
                    unit_of_work.repository.audit(
                        "上传物料图纸",
                        "material_drawing",
                        destination.name,
                        f"上传物料图纸 {destination.name}",
                        actor=actor,
                    )
                    unit_of_work.commit()
            except Exception:
                destination.unlink(missing_ok=True)
                raise
        return destination

    def drawing_path(self, name: str) -> Path | None:
        return self.files.resolve_drawing(name)

    def source_stats(self) -> dict[str, object]:
        return self.files.source_stats()

    def source_path(self) -> Path | None:
        return self.files.source_path()
