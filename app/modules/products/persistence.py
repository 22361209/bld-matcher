from __future__ import annotations

import sqlite3
import threading
from collections import defaultdict
from collections.abc import Sequence
from pathlib import Path

from app.database import connect
from app.drawings import DRAWING_PDF_DIR, _relative_to_data, drawing_storage_name
from app.matcher import PSA_352X_BRANDS, ProductCatalog, compact_text, normalize_code, psa_352x_key, split_codes
from app.modules.customer_products.catalog_rename import check_catalog_rename, rename_catalog_references
from app.platform.audit_store import log_event
from app.platform.record_revision import revision_time
from app.product_media import PRODUCT_IMAGE_DATA_PREFIX, image_slot_field, product_image_storage_name

from .packaging import PACKAGING_FIELDS, PACKAGING_LABELS, packaging_values
from .brand_normalization import canonicalize_brands
from .catalog_language import CATALOG_IMPORT_HEADERS, catalog_values
from .domain import ProductFilters, validated_price_value
from .option_labels import load_option_labels
from .option_values import register_product_option_values

_BOOTSTRAP_LOCK = threading.Lock()
_BOOTSTRAPPED_SOURCES: set[tuple[Path, Path, int | None]] = set()


def clean_multiline(value: object) -> str:
    text = "" if value is None else str(value)
    lines = [compact_text(line) for line in text.replace("\r", "\n").split("\n")]
    return "\n".join(line for line in lines if line)


def clean_oe_list(value: object) -> str:
    return "\n".join(split_codes(value))


def merge_unique_lines(values: list[object], *, oe: bool = False) -> str:
    seen: list[str] = []
    for value in values:
        text = clean_oe_list(value) if oe else clean_multiline(value)
        for line in text.split("\n"):
            if line and line not in seen:
                seen.append(line)
    return "\n".join(seen)


def _parse_price(value: object, previous: float | None) -> float | None:
    text = compact_text(value)
    if not text:
        return None
    return validated_price_value(text, previous=previous)


def _field_changes(before: sqlite3.Row | None, after: dict[str, object]) -> list[str]:
    labels = {
        "series": "品牌",
        "item": "产品名称",
        "oe_no_1": "OE 号",
        "oe_no_2": "品牌号码",
        "models": "车型",
        "item_zh": "中文名称",
        "models_zh": "中文车型",
        "catalog_visible_en": "英文目录可见",
        "catalog_visible_zh": "中文目录可见",
        "price_cny": "含税单价",
        "product_status": "产品状态",
        "image_path": "产品图片",
        "active": "状态",
        **PACKAGING_LABELS,
    }
    if before is None:
        return ["新增产品"]
    changes = []
    for field, label in labels.items():
        old = str(before[field] or "")
        new = str(after[field] or "")
        if old != new:
            changes.append(f"{label}: {old or '(空)'} -> {new or '(空)'}")
    return changes


def upsert_product(
    connection: sqlite3.Connection,
    data: dict,
    source: str = "manual",
    audit: bool = True,
    actor: str = "",
    *,
    commit: bool = True,
    preserve_blank_price: bool = True,
) -> None:
    bld_no = compact_text(data.get("bld_no") or data.get("BLD NO."))
    if not bld_no:
        raise ValueError("BLD NO. 不能为空。")
    before = connection.execute("SELECT * FROM products WHERE bld_no = ?", (bld_no,)).fetchone()
    timestamp = revision_time(before["updated_at"] if before else "")
    values = {
        "bld_no": bld_no,
        "series": canonicalize_brands(data.get("series") or data.get("SERIES")),
        "item": clean_multiline(data.get("item") or data.get("ITEM")),
        "oe_no_1": clean_oe_list(data.get("oe_no_1") or data.get("OE NO.1")),
        "oe_no_2": clean_oe_list(data.get("oe_no_2") or data.get("OE NO.2")),
        "models": clean_multiline(data.get("models") or data.get("Models")),
        "price_cny": _parse_price(data.get("price_cny"), before["price_cny"] if before else None),
        "product_status": clean_multiline(data.get("product_status") or data.get("产品状态")),
        "image_path": compact_text(data.get("image_path")),
        "active": 1 if str(data.get("active", "1")) != "0" else 0,
        "source": source,
        "created_at": timestamp,
        "updated_at": timestamp,
    }
    values.update(catalog_values(data, dict(before) if before else {}))
    inserted_packaging = ", ".join(PACKAGING_FIELDS)
    packaging_params = ", ".join(f":{field}" for field in PACKAGING_FIELDS)
    packaging_assignments = ", ".join(f"{field}=excluded.{field}" for field in PACKAGING_FIELDS)
    values.update(packaging_values(data, dict(before) if before else {}))
    price_assignment = (
        "price_cny=COALESCE(excluded.price_cny, products.price_cny)"
        if preserve_blank_price
        else "price_cny=excluded.price_cny"
    )
    connection.execute(
        f"""
        INSERT INTO products
          (bld_no, series, item, oe_no_1, oe_no_2, models, price_cny, product_status,
           image_path, active, source, created_at, updated_at,
           item_zh, models_zh, catalog_visible_en, catalog_visible_zh, {inserted_packaging})
        VALUES
          (:bld_no, :series, :item, :oe_no_1, :oe_no_2, :models, :price_cny,
           :product_status, :image_path, :active, :source, :created_at, :updated_at,
           :item_zh, :models_zh, :catalog_visible_en, :catalog_visible_zh, {packaging_params})
        ON CONFLICT(bld_no) DO UPDATE SET
          series=excluded.series, item=excluded.item, oe_no_1=excluded.oe_no_1,
          oe_no_2=excluded.oe_no_2, models=excluded.models, {price_assignment},
          product_status=excluded.product_status, {packaging_assignments},
          item_zh=excluded.item_zh, models_zh=excluded.models_zh,
          catalog_visible_en=excluded.catalog_visible_en, catalog_visible_zh=excluded.catalog_visible_zh,
          image_path=CASE WHEN excluded.image_path != '' THEN excluded.image_path ELSE products.image_path END,
          active=excluded.active, source=excluded.source, updated_at=excluded.updated_at
        """,
        values,
    )
    after = connection.execute("SELECT * FROM products WHERE bld_no = ?", (bld_no,)).fetchone()
    register_product_option_values(
        connection,
        series=values["series"],
        item=values["item"],
        product_status=values["product_status"],
    )
    if audit and after:
        changes = _field_changes(before, dict(after))
        if changes:
            log_event(
                connection,
                "新增产品" if before is None else "编辑产品",
                "product",
                bld_no,
                "\n".join(changes[:20]),
                actor=actor,
            )
    if commit:
        connection.commit()


def validate_bld_rename(connection: sqlite3.Connection, old_bld_no: str, new_bld_no: str) -> tuple[sqlite3.Row, str]:
    old = compact_text(old_bld_no)
    new = compact_text(new_bld_no)
    if not old or not new:
        raise ValueError("BLD NO. 不能为空。")
    if old == new:
        raise ValueError("新旧 BLD NO. 相同，无需迁移。")

    matches = connection.execute(
        "SELECT * FROM products WHERE bld_no = ? COLLATE NOCASE LIMIT 2", (old,)
    ).fetchall()
    if not matches:
        raise ValueError(f"产品 {old} 不存在。")
    if len(matches) > 1:
        raise ValueError(f"产品 {old} 存在仅大小写不同的重复型号，请先核对产品目录。")
    if connection.execute(
        "SELECT 1 FROM products WHERE bld_no = ? COLLATE NOCASE", (new,)
    ).fetchone():
        raise ValueError(f"BLD NO. {new} 已存在。")
    check_catalog_rename(connection, old, new)
    return matches[0], new


def rename_bld_no(
    connection: sqlite3.Connection,
    old_bld_no: str,
    new_bld_no: str,
    actor: str,
    *,
    commit: bool = True,
) -> dict[str, int]:
    """Rename a product's BLD NO. and cascade the change to related tables.

    The caller is responsible for renaming any associated media files and for
    creating a database backup before invoking this function.
    """
    old_row, new = validate_bld_rename(connection, old_bld_no, new_bld_no)
    timestamp = revision_time(old_row["updated_at"])
    old = old_row["bld_no"]
    # Invalidate any open edit/delete form or contract selection bound to the old product.
    counts = {"quote_records": connection.execute(
        """UPDATE quote_records SET bld_no=?, product_model=?, updated_at=?, version=version+1
           WHERE COALESCE(NULLIF(bld_no, ''), product_model) = ? COLLATE NOCASE""",
        (new, new, timestamp, old),
    ).rowcount}
    counts["customer_products"] = rename_catalog_references(connection, old, new, actor=actor, timestamp=timestamp)
    counts["customer_price_records"] = connection.execute(
        "UPDATE customer_price_records SET bld_no = ?, updated_at = ? WHERE bld_no = ? COLLATE NOCASE",
        (new, timestamp, old),
    ).rowcount

    # Rename the product itself. SQLite does not allow updating the UNIQUE
    # column in a single statement that conflicts with itself, so we do it
    # after verifying the target does not exist.
    cursor = connection.execute(
        "UPDATE products SET bld_no = ?, updated_at = ? WHERE id = ?",
        (new, timestamp, old_row["id"]),
    )
    counts["products"] = cursor.rowcount

    # Update image path references to match the new filenames.
    for slot in range(1, 6):
        field = image_slot_field(slot)
        reference = str(old_row[field] or "") if field in old_row.keys() else ""
        if reference.startswith(PRODUCT_IMAGE_DATA_PREFIX):
            old_filename = reference[len(PRODUCT_IMAGE_DATA_PREFIX) :]
            new_filename = product_image_storage_name(new, Path(old_filename).suffix, slot)
            new_reference = f"{PRODUCT_IMAGE_DATA_PREFIX}{new_filename}"
            connection.execute(
                f"UPDATE products SET {field} = ?, updated_at = ? WHERE id = ?",
                (new_reference, timestamp, old_row["id"]),
            )

    # Update drawing path reference to match the new filename.
    drawing_path = str(old_row["drawing_path"] or "") if "drawing_path" in old_row.keys() else ""
    if drawing_path:
        new_drawing_path = _relative_to_data(DRAWING_PDF_DIR / drawing_storage_name(new))
        connection.execute(
            "UPDATE products SET drawing_path = ?, updated_at = ? WHERE id = ?",
            (new_drawing_path, timestamp, old_row["id"]),
        )

    detail = (
        f"{old} -> {new}"
        + f"；产品 {counts.get('products', 0)} 条"
        + f"，客户价格 {counts.get('customer_price_records', 0)} 条"
        + f"，客户商品 {counts['customer_products']} 条"
        + f"，报价 {counts.get('quote_records', 0)} 条"
    )
    log_event(connection, "产品型号迁移", "product", new, detail, actor=actor)

    if commit:
        connection.commit()
    return counts


def import_catalog(
    connection: sqlite3.Connection,
    catalog_path: Path,
    replace: bool = False,
    actor: str = "",
    *,
    commit: bool = True,
) -> int:
    catalog = ProductCatalog.from_excel(catalog_path)
    if replace:
        connection.execute("DELETE FROM products")
    grouped: dict[str, list[dict]] = defaultdict(list)
    for row in catalog.rows:
        bld_no = compact_text(row.get("BLD NO."))
        if bld_no:
            grouped[bld_no].append(row)
    for bld_no, rows in grouped.items():
        upsert_product(
            connection,
            {
                "BLD NO.": bld_no,
                "SERIES": merge_unique_lines([row.get("SERIES") for row in rows]),
                "ITEM": merge_unique_lines([row.get("ITEM") for row in rows]),
                "OE NO.1": merge_unique_lines([row.get("OE NO.1") for row in rows], oe=True),
                "OE NO.2": merge_unique_lines([row.get("OE NO.2") for row in rows], oe=True),
                "Models": merge_unique_lines([row.get("Models") for row in rows]),
                "price_cny": None,
                "product_status": "",
                "image_path": "",
                **{field: rows[0].get(header) for field, header in CATALOG_IMPORT_HEADERS.items()
                   if header in rows[0] and rows[0].get(header) is not None},
            },
            source=catalog_path.name,
            audit=False,
            commit=False,
        )
    log_event(
        connection,
        "导入目录",
        "catalog",
        catalog_path.name,
        f"汇总导入 {len(grouped)} 个唯一 BLD 号",
        actor=actor,
    )
    if commit:
        connection.commit()
    return len(grouped)


def bootstrap_from_excel(database_path: Path, catalog_path: Path) -> None:
    source_mtime = catalog_path.stat().st_mtime_ns if catalog_path.exists() else None
    key = (database_path.resolve(), catalog_path.resolve(), source_mtime)
    with _BOOTSTRAP_LOCK:
        if key in _BOOTSTRAPPED_SOURCES:
            return
        with connect(database_path) as connection:
            # AUTOINCREMENT keeps this marker across process restarts and DELETEs.
            # Recheck under the writer lock so another worker cannot seed twice.
            initialized = "SELECT 1 FROM sqlite_sequence WHERE name='products' AND seq > 0"
            if catalog_path.is_file() and not connection.execute(initialized).fetchone():
                connection.execute("BEGIN IMMEDIATE")
                if (not connection.execute(initialized).fetchone()
                        and not connection.execute("SELECT 1 FROM products LIMIT 1").fetchone()):
                    import_catalog(connection, catalog_path, commit=False)
        _BOOTSTRAPPED_SOURCES.add(key)


def _normalized_code_sql(column: str) -> str:
    expression = f"UPPER({column})"
    for item in ("-", " ", ".", "/", "_"):
        expression = f"REPLACE({expression}, '{item}', '')"
    for char_code, replacement in ((9, ""), (10, "|"), (13, "|")):
        expression = f"REPLACE({expression}, CHAR({char_code}), '{replacement}')"
    return expression


def _psa_product_clause() -> tuple[str, list[str]]:
    checks: list[str] = []
    params: list[str] = []
    for brand in PSA_352X_BRANDS:
        checks.extend(("UPPER(series) LIKE ?", "UPPER(models) LIKE ?"))
        params.extend((f"%{brand}%", f"%{brand}%"))
    return "(" + " OR ".join(checks) + ")", params


def _product_status_key_sql(column: str) -> str:
    return f"PRODUCT_STATUS_KEY(COALESCE({column}, ''))"


def _append_column_filters(
    clauses: list[str],
    params: list[object],
    *,
    brands: Sequence[str],
    items: Sequence[str],
    product_statuses: Sequence[str],
    brand_blank: bool,
    item_blank: bool,
    product_status_blank: bool,
    language: str,
) -> None:
    if brands or brand_blank:
        brand_checks: list[str] = []
        normalized_series = "PRODUCT_BRAND_KEYS(series)"
        for brand in brands:
            brand_checks.append(
                f"INSTR(CHAR(10) || UPPER({normalized_series}) || CHAR(10), "
                "CHAR(10) || UPPER(?) || CHAR(10)) > 0"
            )
            params.append(brand)
        if brand_blank:
            brand_checks.append(f"{normalized_series} = ''")
        clauses.append("(" + " OR ".join(brand_checks) + ")")

    if items or item_blank:
        lang = "zh" if language == "zh" else "en"
        item_value = f"TRIM(PRODUCT_ITEM_LABEL(item, item_zh, '{lang}'))"
        item_checks: list[str] = []
        for item in items:
            item_checks.append(f"{item_value} COLLATE NOCASE = ?")
            params.append(item)
        if item_blank:
            item_checks.append(f"{item_value} = ''")
        clauses.append("(" + " OR ".join(item_checks) + ")")

    if product_statuses or product_status_blank:
        status_checks: list[str] = []
        normalized_status = _product_status_key_sql("product_status")
        for product_status in product_statuses:
            status_checks.append(f"{normalized_status} COLLATE NOCASE = ?")
            params.append(product_status)
        if product_status_blank:
            status_checks.append(f"{normalized_status} = ''")
        clauses.append("(" + " OR ".join(status_checks) + ")")


def _product_filter_clauses(
    query: str = "",
    include_inactive: bool = False,
    only_inactive: bool = False,
    bld_query: str = "",
    oe_query: str = "",
    series_query: str = "",
    model_query: str = "",
    brands: Sequence[str] = (),
    items: Sequence[str] = (),
    product_statuses: Sequence[str] = (),
    brand_blank: bool = False,
    item_blank: bool = False,
    product_status_blank: bool = False,
    language: str = "en",
    visibility: str = "all",
) -> tuple[list[str], list[object]]:
    params: list[object] = []
    clauses: list[str] = []
    if visibility == "visible":
        clauses.append("catalog_visible_zh = 1" if language == "zh" else "catalog_visible_en = 1")
    elif visibility == "neither":
        clauses.append("catalog_visible_en = 0 AND catalog_visible_zh = 0")
    if only_inactive:
        clauses.append("active = 0")
    elif not include_inactive:
        clauses.append("active = 1")
    if query.strip() and not bld_query.strip() and not oe_query.strip():
        bld_query = query
    if bld_query.strip():
        key = f"%{bld_query.strip().upper()}%"
        # Keep old keys searchable as well as both editable names. Matching and
        # the PSA queries below intentionally continue to use the original keys.
        columns = (
            "bld_no", "series", "models", "item", "item_zh", "models_zh",
            "PRODUCT_BRANDS(series, 'en')", "PRODUCT_BRANDS(series, 'zh')",
            "PRODUCT_ITEM_LABEL(item, item_zh, 'en')", "PRODUCT_ITEM_LABEL(item, item_zh, 'zh')",
            "PRODUCT_STATUS_LABEL(product_status, 'en')", "PRODUCT_STATUS_LABEL(product_status, 'zh')",
        )
        clauses.append("(" + " OR ".join(f"UPPER({column}) LIKE ?" for column in columns) + ")")
        params.extend([key] * len(columns))
    if oe_query.strip():
        psa_probe = psa_352x_key(oe_query)
        key = f"%{psa_probe[0] if psa_probe else normalize_code(oe_query)}%"
        oe_clause = f"({_normalized_code_sql('oe_no_1')} LIKE ? OR {_normalized_code_sql('oe_no_2')} LIKE ?)"
        if psa_probe and psa_probe[1]:
            psa_clause, psa_params = _psa_product_clause()
            clauses.append(f"({oe_clause} AND {psa_clause})")
            params.extend((key, key, *psa_params))
        else:
            clauses.append(oe_clause)
            params.extend((key, key))
    if series_query.strip():
        clauses.append("(UPPER(series) LIKE ? OR UPPER(PRODUCT_BRANDS(series, 'en')) LIKE ? "
                       "OR UPPER(PRODUCT_BRANDS(series, 'zh')) LIKE ?)")
        params.extend([f"%{series_query.strip().upper()}%"] * 3)
    if model_query.strip():
        clauses.append("UPPER(models) LIKE ?")
        params.append(f"%{model_query.strip().upper()}%")
    _append_column_filters(
        clauses,
        params,
        brands=brands,
        items=items,
        product_statuses=product_statuses,
        brand_blank=brand_blank,
        item_blank=item_blank,
        product_status_blank=product_status_blank,
        language=language,
    )
    return clauses, params


def list_products(
    connection: sqlite3.Connection,
    query: str = "",
    include_inactive: bool = False,
    only_inactive: bool = False,
    limit: int | None = 3000,
    bld_query: str = "",
    oe_query: str = "",
    series_query: str = "",
    model_query: str = "",
    offset: int = 0,
    brands: Sequence[str] = (),
    items: Sequence[str] = (),
    product_statuses: Sequence[str] = (),
    brand_blank: bool = False,
    item_blank: bool = False,
    product_status_blank: bool = False,
    language: str = "en",
    visibility: str = "all",
    sort_by: str = "bld",
) -> list[sqlite3.Row]:
    sql = "SELECT * FROM products"
    clauses, params = _product_filter_clauses(
        query,
        include_inactive,
        only_inactive,
        bld_query,
        oe_query,
        series_query,
        model_query,
        brands,
        items,
        product_statuses,
        brand_blank,
        item_blank,
        product_status_blank,
        language,
        visibility,
    )
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    if sort_by == "series":
        sql += " ORDER BY series COLLATE NOCASE, bld_no COLLATE BLD_NATURAL"
    else:
        sql += " ORDER BY bld_no COLLATE BLD_NATURAL"
    if limit is not None:
        sql += " LIMIT ? OFFSET ?"
        params.extend((max(0, limit), max(0, offset)))
    return connection.execute(sql, params).fetchall()


def count_products(
    connection: sqlite3.Connection,
    query: str = "",
    include_inactive: bool = False,
    only_inactive: bool = False,
    bld_query: str = "",
    oe_query: str = "",
    series_query: str = "",
    model_query: str = "",
    brands: Sequence[str] = (),
    items: Sequence[str] = (),
    product_statuses: Sequence[str] = (),
    brand_blank: bool = False,
    item_blank: bool = False,
    product_status_blank: bool = False,
    language: str = "en",
    visibility: str = "all",
) -> int:
    sql = "SELECT COUNT(*) FROM products"
    clauses, params = _product_filter_clauses(
        query,
        include_inactive,
        only_inactive,
        bld_query,
        oe_query,
        series_query,
        model_query,
        brands,
        items,
        product_statuses,
        brand_blank,
        item_blank,
        product_status_blank,
        language,
        visibility,
    )
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    return int(connection.execute(sql, params).fetchone()[0] or 0)


def product_filter_option_rows(
    connection: sqlite3.Connection,
    filters: ProductFilters,
) -> list[sqlite3.Row]:
    """Load all three disjunctive facet inputs with one unsorted narrow scan.

    Each facet ignores its own current selection while retaining the other two
    column filters.  The SQL predicates intentionally reuse the catalog filter
    builder so candidate counts stay identical to the result query semantics.
    """

    base_clauses, base_params = _product_filter_clauses(
        query=filters.query,
        include_inactive=filters.include_inactive,
        only_inactive=filters.only_inactive,
        bld_query=filters.bld_query,
        oe_query=filters.oe_query,
        series_query=filters.series_query,
        model_query=filters.model_query,
        language=filters.language,
        visibility=filters.visibility,
    )

    def inclusion_expression(
        *,
        brands: Sequence[str],
        items: Sequence[str],
        product_statuses: Sequence[str],
        brand_blank: bool,
        item_blank: bool,
        product_status_blank: bool,
    ) -> tuple[str, list[object]]:
        clauses: list[str] = []
        params: list[object] = []
        _append_column_filters(
            clauses,
            params,
            brands=brands,
            items=items,
            product_statuses=product_statuses,
            brand_blank=brand_blank,
            item_blank=item_blank,
            product_status_blank=product_status_blank,
            language=filters.language,
        )
        return (" AND ".join(clauses) if clauses else "1"), params

    brand_expression, brand_params = inclusion_expression(
        brands=(),
        items=filters.items,
        product_statuses=filters.product_statuses,
        brand_blank=False,
        item_blank=filters.item_blank,
        product_status_blank=filters.product_status_blank,
    )
    item_expression, item_params = inclusion_expression(
        brands=filters.brands,
        items=(),
        product_statuses=filters.product_statuses,
        brand_blank=filters.brand_blank,
        item_blank=False,
        product_status_blank=filters.product_status_blank,
    )
    status_expression, status_params = inclusion_expression(
        brands=filters.brands,
        items=filters.items,
        product_statuses=(),
        brand_blank=filters.brand_blank,
        item_blank=filters.item_blank,
        product_status_blank=False,
    )

    sql = f"""
        SELECT
          bld_no,
          series,
          item,
          item_zh,
          product_status,
          CASE WHEN ({brand_expression}) THEN 1 ELSE 0 END AS include_brand,
          CASE WHEN ({item_expression}) THEN 1 ELSE 0 END AS include_item,
          CASE WHEN ({status_expression}) THEN 1 ELSE 0 END AS include_product_status
        FROM products
    """
    if base_clauses:
        sql += " WHERE " + " AND ".join(base_clauses)
    params = [*brand_params, *item_params, *status_params, *base_params]
    return connection.execute(sql, params).fetchall()


def product_stats(connection: sqlite3.Connection) -> dict[str, int]:
    row = connection.execute(
        "SELECT COUNT(*) AS total, SUM(active = 1) AS active, SUM(active = 0) AS inactive FROM products"
    ).fetchone()
    return {
        "products": int(row["total"] or 0),
        "active": int(row["active"] or 0),
        "inactive": int(row["inactive"] or 0),
    }


def rows_for_catalog(connection: sqlite3.Connection) -> list[dict]:
    labels = load_option_labels(connection)
    products = []
    for row in connection.execute("SELECT * FROM products WHERE active = 1 ORDER BY bld_no COLLATE BLD_NATURAL"):
        keys = set(row.keys())
        item_zh = row["item_zh"] if "item_zh" in keys else ""
        status = row["product_status"] if "product_status" in keys else ""
        products.append(
            {
                "BLD NO.": row["bld_no"],
                "SERIES": row["series"],
                "ITEM": row["item"],
                "OE NO.1": row["oe_no_1"],
                "OE NO.2": row["oe_no_2"],
                "Models": row["models"],
                "price_cny": row["price_cny"],
                "product_status": status,
                "display_series": labels.brands(row["series"], "en"),
                "display_item": labels.item(row["item"], item_zh, "en"),
                "display_item_zh": labels.item(row["item"], item_zh, "zh"),
                "display_status_zh": labels.status(status, "zh"),
                "display_status_en": labels.status(status, "en"),
                **{
                    field: row[field] if field in keys else ""
                    for field in ("image_path", "image_path_2", "image_path_3", "image_path_4", "image_path_5")
                },
            }
        )
    return products
