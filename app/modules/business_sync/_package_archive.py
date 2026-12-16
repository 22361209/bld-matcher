from __future__ import annotations

import hashlib
import json
import os
import tarfile
import tempfile
import uuid
from collections.abc import Callable
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path, PurePosixPath

from app.database import connect
from app.modules.costing.business_sync import export_costing, validate_costing
from app.modules.costing.transfer_codec import read_transfer, transfer_chunks
from app.modules.development.worksheet import LEGACY_MATERIALS
from app.modules.materials.plate_codes import normalize_package_plate_codes
from app.modules.exact_money import exact_real, fraction
from app.modules.products.domain import MAX_CATALOG_PRICE
from app.modules.products.option_transfer import export_option_rows, validate_option_rows
from app.modules.quotes.domain import QUOTE_MAX_PRICE
from app.platform.audit_store import log_event
from app.product_image_processing import PRODUCT_IMAGE_LARGE_MAX_BYTES, validate_synced_product_image

from ._date_changes import (
    DateRange, date_bounds, exported_deletions, product_key, scoped_rows, validate_date_export, validate_date_metadata,
)
from ._development import export_aggregates, validate_aggregate
from ._development_files import MEMBER_PREFIX, add_archive_files, validate_archive_files
from ._comparison import columns
from ._tube_weights import TUBE_WEIGHT_FIELDS, has_tube_weight_fields, normalize_synced_tube, prepare_tube_export
from ._media_transaction import CheckedManifest, media_relative_path, normalized_media_target
from ._product_media_snapshot import stage_product_media
from ._product_options import check_package_references
from ._product_drawings import display_name
from ._product_image_transfer import (
    PRODUCT_IMAGE_MEMBER_PREFIX,
    PRODUCT_IMAGE_SLOTS_FIELD,
    add_product_images,
    collect_product_image_exports,
    validate_product_image_manifest,
)
from ._quote_customers import quote_customer_ids, validate_quote_customer_ids
from ._quote_numbers import quote_batch_peers, validate_quote_batch_peers
from ._schema import (
    DATASETS, DATE_DATASETS, DATE_PACKAGE_VERSION,
    DATE_VERSIONS, DATED_PRODUCT_OPTIONS_VERSION, PRODUCT_OPTIONS_VERSION,
    STRUCTURED_COSTING_VERSION,
    BOM_PACKAGE_VERSION, BOM_REMOVAL_PACKAGE_VERSION, BOM_PARENT_PACKAGE_VERSION, BOM_PLATE_CODE_PACKAGE_VERSION, BOM_DATASETS,
    COMPLETED_WORKSHEET_VERSION,
    CUSTOM_WORKSHEET_MATERIAL_VERSION,
    HANDED_WORKSHEET_PACKAGE_VERSION,
    LOCAL_MEDIA_COLUMNS,
    MAX_MEDIA_FILE_SIZE,
    MAX_PACKAGE_MEMBER_COUNT,
    MAX_PACKAGE_METADATA_SIZE,
    MAX_PACKAGE_TOTAL_SIZE,
    MEDIA_DATASETS,
    MEDIA_DIRECTORIES,
    PACKAGE_TYPE,
    PRICE_CONDITIONS_VERSION,
    SUPPORTED_PACKAGE_VERSIONS,
    TUBE_WEIGHT_PACKAGE_VERSION,
    WEIGHT_PACKAGE_VERSION,
    WORKSHEET_PACKAGE_VERSION,
    WORKSHEET_ROW_NOTE_PACKAGE_VERSION,
)


Manifest = dict[str, object]
Payload = dict[str, list[dict[str, object]]]
PackageReader = Callable[[Path], tuple[Manifest, Payload]]
MediaAdder = Callable[[tarfile.TarFile, str], int]
COSTING_MEMBER = "costing.json"



def _members(archive: tarfile.TarFile) -> dict[str, tarfile.TarInfo]:
    members = {}
    total = 0
    for member in archive:
        total += member.size
        limit = MAX_MEDIA_FILE_SIZE
        if member.name in {"manifest.json", "data.json"}:
            limit = MAX_PACKAGE_METADATA_SIZE
        elif member.name == COSTING_MEMBER:
            limit = MAX_PACKAGE_TOTAL_SIZE  # Costing reads one bounded revision at a time.
        if (len(members) >= MAX_PACKAGE_MEMBER_COUNT or member.name in members or not member.isfile()
                or not 0 <= member.size <= limit or total > MAX_PACKAGE_TOTAL_SIZE):
            raise ValueError("业务数据包格式或文件大小无效。")
        members[member.name] = member
    if not {"manifest.json", "data.json"}.issubset(members):
        raise ValueError("业务数据包格式或文件大小无效。")
    return members


def _json_member(archive: tarfile.TarFile, member: tarfile.TarInfo):
    stream = archive.extractfile(member)
    if stream is None:
        raise ValueError("业务数据包内容不完整。")
    with stream:
        text = stream.read().decode("utf-8")
    if member.name == "data.json":
        # Retain the original numeric token until the REAL round-trip check.
        return json.loads(text, parse_float=exact_real, parse_constant=exact_real)
    return json.loads(text)


_BLANK_INPUTS = ("thickness", "width", "length", "pieces")
_REAL_INPUTS = {
    "materials": _BLANK_INPUTS, "bom_parts": _BLANK_INPUTS,
    "bom_links": ("qty",), "bom_removed_links": ("qty",),
    "tubes": ("weight_kg", "weight_length_mm", "outer_diameter_mm", "inner_diameter_mm", "tolerance_mm", "consumption_mm"),
    "products": ("price_cny",), "quotes": ("tax_price", "net_price"),
}
_PRICE_LIMITS = {"products": MAX_CATALOG_PRICE, "quotes": QUOTE_MAX_PRICE}


def _normalize_real_inputs(key: str, row: dict) -> None:
    # Old packages can also carry numeric strings and integers. Bind a checked
    # float so that SQLite does not round text a second time via column affinity.
    for field in _REAL_INPUTS.get(key, ()):
        value = row.get(field)
        if value is None:
            continue
        if key in _PRICE_LIMITS:
            # A package carries stored prices, including older extra digits. Do
            # not settle them again or let nonnumeric text reach a REAL column.
            label = f"{DATASETS[key][2]} {field}"
            if isinstance(value, str) and "_" in value:
                raise ValueError(f"{label} 必须是数字。")
            price = exact_real(value, label)
            if not 0 <= fraction(price) <= fraction(_PRICE_LIMITS[key]):
                raise ValueError(f"{label} 超出允许的单价范围。")
            row[field] = price
            continue
        if isinstance(value, float):
            continue
        if isinstance(value, str):
            try:
                value = Decimal(value)
            except InvalidOperation:
                continue  # Preserve nonnumeric legacy descriptions for the domain validators.
        row[field] = exact_real(value, f"{DATASETS[key][2]} {field}")


def _manifest_datasets(manifest: object) -> tuple[str, ...]:
    if not isinstance(manifest, dict) or manifest.get("package_type") != PACKAGE_TYPE:
        raise ValueError("不是受支持的业务数据包。")
    version = manifest.get("version")
    selected = manifest.get("datasets")
    if (not isinstance(selected, list) or not selected
            or any(not isinstance(key, str) or key not in DATASETS for key in selected)
            or len(set(selected)) != len(selected)):
        raise ValueError("业务数据包缺少可导入的数据集。")
    if type(version) is int and version < STRUCTURED_COSTING_VERSION and "costing" in selected:
        raise ValueError("旧成本数据须规范后重新导出。也可重新导出不含成本的业务包。")
    if type(version) is not int or version not in SUPPORTED_PACKAGE_VERSIONS:
        raise ValueError("业务数据包版本不受支持，请先升级系统后再导入。")
    with_options = version in (PRODUCT_OPTIONS_VERSION, DATED_PRODUCT_OPTIONS_VERSION)
    if with_options != ("product_options" in selected) or (with_options and "products" not in selected):
        raise ValueError("产品基础信息必须随产品目录使用新版数据包。")
    if version in DATE_VERSIONS:
        validate_date_export(tuple(key for key in selected if key != "product_options"))
    elif "date_changes" in manifest:
        raise ValueError("日期业务包需使用新版格式。")
    core_bom = ("bom_parts", "bom_links", "bom_source_aliases")
    has_bom = bool(set(BOM_DATASETS).intersection(selected))
    bom_versions = (BOM_PACKAGE_VERSION, BOM_REMOVAL_PACKAGE_VERSION, BOM_PARENT_PACKAGE_VERSION, BOM_PLATE_CODE_PACKAGE_VERSION)
    required_bom = core_bom if version == BOM_PACKAGE_VERSION else BOM_DATASETS
    # v16–19 always carry a BOM. Newer full cost packages can also include one.
    if ((has_bom or version in bom_versions) and (version not in (*bom_versions, STRUCTURED_COSTING_VERSION, PRODUCT_OPTIONS_VERSION)
            or not {"materials", *required_bom}.issubset(selected))):
        raise ValueError("BOM 物料及装配关系必须使用完整的新版数据包。")
    if "development" in selected and version < 5:
        raise ValueError("旧版业务数据包不支持开发资料。")
    if version == STRUCTURED_COSTING_VERSION and "costing" not in selected:
        raise ValueError("成本业务包缺少成本核算数据集。")
    if version == WEIGHT_PACKAGE_VERSION and "costing" not in selected and "materials" not in selected:
        raise ValueError("重量资料业务包缺少材料或成本数据集。")
    if version == PRICE_CONDITIONS_VERSION and not {"materials", "costing"}.intersection(selected):
        raise ValueError("新版调价资料包缺少材料或成本数据集。")
    if version == TUBE_WEIGHT_PACKAGE_VERSION and "tubes" not in selected:
        raise ValueError("管件计重业务包缺少管件资料数据集。")
    worksheet_versions = (HANDED_WORKSHEET_PACKAGE_VERSION, WORKSHEET_PACKAGE_VERSION,
                          CUSTOM_WORKSHEET_MATERIAL_VERSION, COMPLETED_WORKSHEET_VERSION, WORKSHEET_ROW_NOTE_PACKAGE_VERSION)
    if version in worksheet_versions and "development" not in selected:
        raise ValueError("开发表业务包缺少开发资料数据集。")
    return tuple(selected)


def package_contents(path: Path) -> tuple[tuple[str, ...], frozenset[str]]:
    """Read only the manifest for the preliminary permission check."""
    try:
        with tarfile.open(path, "r:gz") as archive:
            members = _members(archive)
            manifest = _json_member(archive, members["manifest.json"])
            datasets = _manifest_datasets(manifest)
            if ("costing" in datasets) != (COSTING_MEMBER in members):
                raise ValueError("业务数据包的成本核算内容与清单不符。")
            media = manifest.get("media")
            included = frozenset(
                key for key, directory in MEDIA_DIRECTORIES.items()
                if (isinstance(media, dict) and media.get(key)) or any(name.startswith(directory + "/") for name in members)
            )
            return datasets, included
    except (EOFError, OSError, tarfile.TarError, UnicodeError, json.JSONDecodeError, RecursionError) as exc:
        raise ValueError("业务数据包无法读取。") from exc


def package_datasets(path: Path) -> tuple[str, ...]:
    return package_contents(path)[0]


def add_media_directory(
    archive: tarfile.TarFile,
    key: str,
    media_dirs: dict[str, Path | None],
) -> int:
    source = media_dirs[key]
    if source is None or not source.is_dir():
        return 0
    source_root = source.resolve()
    count = 0
    normalized_targets: set[str] = set()
    paths = source.iterdir() if key == "material_drawings" else source.rglob("*")
    for path in sorted(paths):
        if path.is_symlink() or not path.is_file():
            continue
        try:
            relative = path.relative_to(source)
            resolved = path.resolve(strict=True)
            stat = path.stat()
        except (OSError, ValueError):
            continue
        if stat.st_nlink > 1:
            continue
        relative_parents = [source.joinpath(*relative.parts[:index]) for index in range(1, len(relative.parts))]
        if source_root not in resolved.parents or any(parent.is_symlink() for parent in relative_parents):
            continue
        if key == "material_drawings" and (len(relative.parts) != 1 or path.suffix != ".pdf"):
            continue
        normalized_target = normalized_media_target(relative)
        if normalized_target in normalized_targets:
            raise ValueError("业务数据媒体目录包含会指向同一目标的文件。")
        normalized_targets.add(normalized_target)
        arcname = PurePosixPath(MEDIA_DIRECTORIES[key], *relative.parts).as_posix()
        archive.add(path, arcname=arcname)
        count += 1
    return count


def read_package(package_path: Path) -> tuple[Manifest, Payload]:
    product_members: dict[str, tuple[int, str]] = {}
    try:
        with tarfile.open(package_path, "r:gz") as archive:
            members = _members(archive)
            manifest = _json_member(archive, members["manifest.json"])
            selected = _manifest_datasets(manifest)
            version = manifest["version"]
            payload = _json_member(archive, members["data.json"])
            if not isinstance(payload, dict) or set(payload) != set(selected) - {"costing"}:
                raise ValueError("业务数据包缺少可导入的数据集。")
            if ("costing" in selected) != (COSTING_MEMBER in members):
                raise ValueError("业务数据包的成本核算内容与清单不符。")
            materials = payload.get("materials", [])
            if isinstance(materials, list) and version < WEIGHT_PACKAGE_VERSION and any(
                isinstance(row, dict) and "net_weight" in row for row in materials
            ):
                raise ValueError("含材料净重的业务包需使用新版格式。")
            has_grades = isinstance(materials, list) and any(isinstance(row, dict) and "material_grade" in row for row in materials)
            if has_grades and version < PRICE_CONDITIONS_VERSION:
                raise ValueError("含材料牌号的业务包需使用新版格式。")
            if "costing" in selected:
                stream = archive.extractfile(members[COSTING_MEMBER])
                if stream is None:
                    raise ValueError("业务数据包缺少成本资料。")
                with stream:
                    payload["costing"] = [validate_costing(read_transfer(stream))]
            if version == PRICE_CONDITIONS_VERSION and not has_grades:
                raise ValueError("业务包版本与材料牌号或报价归类不一致。")
            if version >= 4:
                for member in members.values():
                    if not member.name.startswith(PRODUCT_IMAGE_MEMBER_PREFIX):
                        continue
                    relative = member.name[len(PRODUCT_IMAGE_MEMBER_PREFIX) :]
                    if member.size > PRODUCT_IMAGE_LARGE_MAX_BYTES:
                        raise ValueError("业务数据包产品大图必须严格小于等于 500 KB。")
                    image_file = archive.extractfile(member)
                    if image_file is None:
                        raise ValueError("业务数据包产品图片无法读取。")
                    image_payload = image_file.read()
                    validate_synced_product_image(image_payload)
                    product_members[relative] = (member.size, hashlib.sha256(image_payload).hexdigest())
    except (EOFError, OSError, tarfile.TarError, UnicodeError, json.JSONDecodeError, RecursionError) as exc:
        raise ValueError("业务数据包无法读取。") from exc
    if any(not isinstance(payload[key], list) for key in selected):
        raise ValueError("业务数据包缺少可导入的数据集。")
    normalize_package_plate_codes(payload)
    media = manifest.get("media", {})
    if not isinstance(media, dict):
        raise ValueError("业务数据包媒体信息无效。")
    known_media_fields = set(MEDIA_DIRECTORIES) | {"files", PRODUCT_IMAGE_SLOTS_FIELD}
    if any(key not in known_media_fields for key in media):
        raise ValueError("业务数据包媒体信息无效。")
    if any(key in media and type(media[key]) is not bool for key in MEDIA_DIRECTORIES):
        raise ValueError("业务数据包媒体信息无效。")
    enabled_media = {key for key in MEDIA_DIRECTORIES if media.get(key) is True}
    if "material_drawings" in enabled_media and version < 3:
        raise ValueError("该版本业务数据包不支持物料图纸。")
    if any(MEDIA_DATASETS[key] not in selected for key in enabled_media):
        raise ValueError("业务数据包媒体与数据集不匹配。")
    declared_files = media.get("files", {})
    if not isinstance(declared_files, dict) or any(key not in MEDIA_DIRECTORIES for key in declared_files):
        raise ValueError("业务数据包媒体文件计数无效。")
    actual_files = {key: 0 for key in MEDIA_DIRECTORIES}
    checked = CheckedManifest(manifest)
    normalized_targets = {key: set() for key in MEDIA_DIRECTORIES}
    for member in members.values():
        if member.name in {"manifest.json", "data.json", COSTING_MEMBER}:
            continue
        if "development" in selected and member.name.startswith(MEMBER_PREFIX):
            continue
        media_key = next(
            (key for key, directory in MEDIA_DIRECTORIES.items() if member.name.startswith(f"{directory}/")),
            None,
        )
        if media_key is None or media_key not in enabled_media:
            raise ValueError("业务数据包包含未声明的文件。")
        relative = media_relative_path(member.name, media_key)
        normalized_target = normalized_media_target(relative)
        if normalized_target in normalized_targets[media_key]:
            raise ValueError("业务数据包包含会指向同一目标的媒体文件。")
        normalized_targets[media_key].add(normalized_target)
        checked.media_paths[media_key].append(relative)
        actual_files[media_key] += 1
    for key, actual_count in actual_files.items():
        declared_count = declared_files.get(key, 0)
        if type(declared_count) is not int or declared_count < 0 or declared_count != actual_count:
            raise ValueError("业务数据包媒体文件计数与实际内容不一致。")
    typed_payload: Payload = {}
    for key in selected:
        if key == "product_options":
            if not payload[key]:
                raise ValueError("产品基础信息不能为空。")
            validate_option_rows(payload[key])
            typed_payload[key] = payload[key]
            continue
        if key == "costing":
            typed_payload[key] = payload[key]
            continue
        identity = DATASETS[key][1]
        seen: set[str] = set()
        duplicates: list[str] = []
        rows = payload[key]
        for row in rows:
            if not isinstance(row, dict) or not str(row.get(identity) or "").strip():
                raise ValueError(f"{DATASETS[key][2]}包含无效编号。")
            _normalize_real_inputs(key, row)
            # A date subset must never activate the full-package "disable local-only" option.
            if version not in DATE_VERSIONS and key in DATE_DATASETS and ("change_at" in row or "change_kind" in row):
                raise ValueError("日期变更明细不能按完整数据包导入，请重新导出。")
            if key == "quotes" and (not isinstance(row[identity], str) or row[identity] != row[identity].strip()):
                raise ValueError("报价记录包含无效同步标识。")
            if version == 1 and key == "quotes":
                # The earliest writer predates device-local customer links.
                row.setdefault("customer_id", "")
            if version == 1 and key == "customers":
                row.setdefault("owner_username", "")
            value = str(row[identity])
            if key == "products":
                value = product_key(value)
            if value in seen:
                duplicates.append(value)
            seen.add(value)
        if duplicates:
            raise ValueError(f"{DATASETS[key][2]}包含重复编号：{'、'.join(duplicates[:10])}")
        typed_payload[key] = rows
    if "product_options" in typed_payload:
        check_package_references(typed_payload["products"], typed_payload["product_options"])
    if version in DATE_VERSIONS:
        date_selection = tuple(key for key in selected if key != "product_options")
        validate_date_metadata(manifest.get("date_changes"), date_selection, typed_payload)
        if enabled_media - {"product_images"}:
            raise ValueError("日期业务包只能附带所选产品的图片。")
    if "quote_customer_ids" in manifest:
        if version not in DATE_VERSIONS:
            raise ValueError("报价客户标识仅适用于日期包。")
        validate_quote_customer_ids(manifest["quote_customer_ids"], typed_payload)
    if "quote_batch_peers" in manifest:
        if version not in DATE_VERSIONS or "quotes" not in selected:
            raise ValueError("只有含报价的日期业务包可以携带报价批次信息。")
        validate_quote_batch_peers(manifest["quote_batch_peers"], typed_payload["quotes"],
                                   manifest["date_changes"]["deletions"])
    tube_rows = typed_payload.get("tubes", [])
    has_tube_weights = has_tube_weight_fields(tube_rows)
    if has_tube_weights and version < TUBE_WEIGHT_PACKAGE_VERSION:
        raise ValueError("含管件计重字段的业务包需使用新版格式。")
    if has_tube_weights or version == TUBE_WEIGHT_PACKAGE_VERSION:
        if not tube_rows or any(any(field not in row for field in TUBE_WEIGHT_FIELDS) for row in tube_rows):
            raise ValueError("管件计重业务包缺少完整计重字段，请重新导出。")
        for row in tube_rows:
            normalize_synced_tube(row, None)
    development = typed_payload.get("development", [])
    for aggregate in development:
        validate_aggregate(aggregate)
    expected_version = _worksheet_package_version(development)
    if has_grades:
        expected_version = max(expected_version, PRICE_CONDITIONS_VERSION)
    if has_tube_weights:
        expected_version = max(expected_version, TUBE_WEIGHT_PACKAGE_VERSION)
    bom_parts = typed_payload.get("bom_parts", [])
    if {"bom_parts", "bom_links", "bom_source_aliases"}.issubset(selected):
        if any("model" in row for row in bom_parts):
            expected_version = BOM_PLATE_CODE_PACKAGE_VERSION if version >= BOM_PLATE_CODE_PACKAGE_VERSION else BOM_PARENT_PACKAGE_VERSION
        else:
            expected_version = BOM_REMOVAL_PACKAGE_VERSION if set(BOM_DATASETS).issubset(selected) else BOM_PACKAGE_VERSION
    if version >= BOM_PARENT_PACKAGE_VERSION and any("model" not in row for row in bom_parts):
        raise ValueError("BOM 母件型号与业务包版本不一致，请重新导出。")
    if typed_payload.get("costing"):
        expected_version = STRUCTURED_COSTING_VERSION
    if "product_options" in typed_payload:
        expected_version = PRODUCT_OPTIONS_VERSION
    if (version not in DATE_VERSIONS and (expected_version or version >= HANDED_WORKSHEET_PACKAGE_VERSION)
            and version != expected_version):
        if {BOM_PARENT_PACKAGE_VERSION, BOM_PLATE_CODE_PACKAGE_VERSION}.intersection((expected_version, version)):
            raise ValueError("BOM 母件型号与业务包版本不一致，请重新导出。")
        if WORKSHEET_ROW_NOTE_PACKAGE_VERSION in (expected_version, version):
            raise ValueError("开发表零件备注与业务包版本不一致，请重新导出。")
        if COMPLETED_WORKSHEET_VERSION in (expected_version, version):
            raise ValueError("已完成开发表与业务包版本不一致，请重新导出。")
        if expected_version == CUSTOM_WORKSHEET_MATERIAL_VERSION or version == CUSTOM_WORKSHEET_MATERIAL_VERSION:
            raise ValueError("开发表自定义材质与业务包版本不一致，请重新导出。")
        raise ValueError("开发表与业务包版本不一致，请重新导出。")
    if version < BOM_PARENT_PACKAGE_VERSION:
        for row in bom_parts:
            row.setdefault("model", None)
    if "development" in typed_payload:
        with tarfile.open(package_path, "r:gz") as archive:
            validate_archive_files(archive, typed_payload["development"])
    validate_product_image_manifest(version, media, typed_payload, product_members)
    return checked, typed_payload


def _worksheet_package_version(development) -> int:
    sheets = [row["worksheet"] for row in development if "worksheet" in row]
    if any(row.get("note") for sheet in sheets for row in sheet["rows"]):
        return WORKSHEET_ROW_NOTE_PACKAGE_VERSION
    if any(sheet.get("completed") for sheet in sheets):
        return COMPLETED_WORKSHEET_VERSION
    if any(row["material"] and row["material"] not in LEGACY_MATERIALS for sheet in sheets for row in sheet["rows"]):
        return CUSTOM_WORKSHEET_MATERIAL_VERSION
    if any("core_code" in sheet for sheet in sheets):
        return WORKSHEET_PACKAGE_VERSION
    return HANDED_WORKSHEET_PACKAGE_VERSION if sheets else 0


def export_package(
    database_path: Path,
    *,
    output_path: Path,
    selected: tuple[str, ...],
    actor: str,
    include_drawings: bool,
    include_images: bool,
    include_material_drawings: bool,
    product_image_dir: Path | None,
    product_drawing_dir: Path | None = None,
    development_file_dir: Path | None = None,
    add_media_directory_fn: MediaAdder,
    read_package_fn: PackageReader,
    date_range: DateRange | None = None,
) -> Path:
    if "product_options" in selected:
        raise ValueError("产品基础信息随产品目录自动导出，不能单独选择。")
    bounds = date_bounds(date_range) if date_range is not None else None
    if bounds is not None:
        validate_date_export(selected)
        if include_drawings or include_material_drawings:
            raise ValueError("按日期导出可附带所选产品的图片。图纸请通过完整导出打包。")
    payload: Payload = {}
    product_rows: list[dict[str, object]] = []
    customer_ids: dict[str, str] = {}
    costing = None
    has_tube_weights = False
    with connect(database_path) as connection:
        # Related datasets (for example customer names and their quotes) must
        # reflect the same point in time even on a full export without BOM.
        connection.execute("BEGIN")
        if set(BOM_DATASETS).intersection(selected) or ("materials" in selected and connection.execute("SELECT 1 FROM bom_parts LIMIT 1").fetchone()):
            selected = tuple(dict.fromkeys((*selected, "materials", *BOM_DATASETS)))
        for key in selected:
            if key == "costing":
                costing = export_costing(connection)
                continue
            if key == "development":
                payload[key] = export_aggregates(connection)
                continue
            table, _identity, _label = DATASETS[key]
            record_columns = columns(connection, table)
            if bounds is not None:
                rows = scoped_rows(connection, key, record_columns, bounds)
            else:
                where_clause = " WHERE active = 1" if key == "products" else ""
                rows = [dict(row) for row in connection.execute(
                    f"SELECT {', '.join(record_columns)} FROM {table}{where_clause}"
                )]
            if key == "products":
                product_rows = [dict(row) for row in rows if row["active"] == 1]
            if key == "quotes" and bounds is not None and "customers" in selected:
                customer_ids = quote_customer_ids(connection, rows)
            for row in rows:
                for column in LOCAL_MEDIA_COLUMNS.get(key, set()):
                    row[column] = ""
            if key == "tubes":
                has_tube_weights = prepare_tube_export(rows)
            payload[key] = rows
        peers = quote_batch_peers(connection, payload.get("quotes", [])) if bounds is not None else {}
        deletions = exported_deletions(connection, selected, bounds) if bounds is not None else []
        # Translations can change without a corresponding product edit. Include
        # the complete dictionary, including merge targets, in both modes.
        if "products" in selected and (options := export_option_rows(connection)):
            selected = (*selected, "product_options")
            payload["product_options"] = options
    includes = {
        "drawings": bool("products" in selected and include_drawings),
        "product_images": bool("products" in selected and include_images),
        "material_drawings": bool("materials" in selected and include_material_drawings),
    }
    version = 5
    if costing is not None:
        version = STRUCTURED_COSTING_VERSION
    if any("net_weight" in row for row in payload.get("materials", [])):
        version = max(version, WEIGHT_PACKAGE_VERSION)
    if any("material_grade" in row for row in payload.get("materials", [])):
        version = max(version, PRICE_CONDITIONS_VERSION)
    version = max(version, _worksheet_package_version(payload.get("development", [])))
    if has_tube_weights:
        version = max(version, TUBE_WEIGHT_PACKAGE_VERSION)
    if set(BOM_DATASETS).intersection(selected):
        version = max(version, BOM_PLATE_CODE_PACKAGE_VERSION)
    if "product_options" in payload:
        version = PRODUCT_OPTIONS_VERSION
    manifest: Manifest = {
        "package_type": PACKAGE_TYPE,
        "version": version,
        "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "datasets": list(selected),
        "media": {
            **includes,
            "files": {key: 0 for key in MEDIA_DIRECTORIES},
            PRODUCT_IMAGE_SLOTS_FIELD: [],
        },
    }
    if date_range is not None:
        # An empty mapping confirms the sender checked for omitted batch members.
        # Earlier v20 writers have no such field, so a split remains possible.
        if "quotes" in selected:
            manifest["quote_batch_peers"] = peers
            if "customers" in selected:
                manifest["quote_customer_ids"] = customer_ids
        manifest["version"] = DATED_PRODUCT_OPTIONS_VERSION if "product_options" in payload else DATE_PACKAGE_VERSION
        manifest["date_changes"] = {"start": date_range[0], "end": date_range[1], "deletions": deletions}
    output_path.parent.mkdir(parents=True, exist_ok=True)
    temporary = output_path.with_name(f".{output_path.name}.{uuid.uuid4().hex}.tmp")
    published_identity: tuple[int, int, int, int] | None = None
    try:
        with tempfile.TemporaryDirectory(prefix="bld-business-sync-") as directory:
            root = Path(directory)
            identities, omitted = stage_product_media(
                database_path, product_rows, root,
                image_dir=product_image_dir if includes["product_images"] else None,
                drawing_dir=product_drawing_dir if includes["drawings"] else None,
            )
            if includes["drawings"]:
                manifest["product_drawing_owners"] = identities
                names = {row["bld_no"]: display_name(row.get("drawing_original_name")) for row in product_rows}
                manifest["product_drawing_names"] = {path: names[code] for path, code in identities.items() if names[code]}
            staged_images = root / "product_images" if product_image_dir is not None else None
            product_image_entries, product_image_sources = (
                collect_product_image_exports(product_rows, staged_images) if includes["product_images"] else ([], {})
            )
            (root / "data.json").write_text(json.dumps(payload, ensure_ascii=False, default=str), encoding="utf-8")
            with tarfile.open(temporary, "w:gz") as archive:
                archive.add(root / "data.json", arcname="data.json")
                if costing is not None:
                    with (root / COSTING_MEMBER).open("wb") as output:
                        output.writelines(transfer_chunks(costing))
                    archive.add(root / COSTING_MEMBER, arcname=COSTING_MEMBER)
                    del costing
                add_archive_files(archive, development_file_dir, payload.get("development", []))
                media = manifest["media"]
                if not isinstance(media, dict):
                    raise RuntimeError("Business package manifest is invalid.")
                media[PRODUCT_IMAGE_SLOTS_FIELD] = product_image_entries
                files = media["files"]
                if not isinstance(files, dict):
                    raise RuntimeError("Business package media manifest is invalid.")
                for key, include in includes.items():
                    if not include:
                        continue
                    if key == "product_images":
                        files[key] = add_product_images(archive, product_image_sources)
                    elif key == "drawings":
                        files[key] = add_media_directory(archive, key, {key: root / key})
                    else:
                        files[key] = add_media_directory_fn(archive, key)
                (root / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
                archive.add(root / "manifest.json", arcname="manifest.json")
        read_package_fn(temporary)
        os.replace(temporary, output_path)
        stat = output_path.stat()
        published_identity = (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns)
    finally:
        temporary.unlink(missing_ok=True)
    try:
        media = manifest["media"]
        if not isinstance(media, dict) or not isinstance(media.get("files"), dict):
            raise RuntimeError("Business package media manifest is invalid.")
        files = media["files"]
        media_labels = {
            "drawings": "产品图纸",
            "product_images": "产品图片",
            "material_drawings": "物料图纸",
        }
        included_media = [
            f"{media_labels[key]} {files[key]} 个"
            for key, include in includes.items()
            if include
        ]
        detail = (
            f"包含：{'、'.join(DATASETS[key][2] for key in selected)}；"
            f"媒体：{'、'.join(included_media) if included_media else '无'}"
        )
        if omitted:
            detail += f"；未归属启用产品的旧图纸 {omitted} 个未打包"
        if date_range is not None:
            detail += f"；日期：{date_range[0]} 至 {date_range[1]}；删除 {len(deletions)} 条"
        with connect(database_path) as connection:
            log_event(
                connection,
                "导出业务数据包",
                "business_sync",
                output_path.name,
                detail,
                actor=actor,
            )
            connection.commit()
    except Exception:
        try:
            current = output_path.stat()
            current_identity = (current.st_dev, current.st_ino, current.st_size, current.st_mtime_ns)
            if published_identity is not None and current_identity == published_identity:
                output_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return output_path
