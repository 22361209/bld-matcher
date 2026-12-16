from __future__ import annotations

import sqlite3
from collections.abc import Callable, Collection
from datetime import datetime
from pathlib import Path
from typing import cast

from app.database import connect
from app.modules.costing.business_sync import apply_costing, current_stamping_source_ids
from app.modules.customers.service import customer_sync_id
from app.modules.materials.bom_pending import check_pending, pending_overlaps
from app.modules.materials.tube_references import bom_tube_references, validate_tube_import
from app.modules.products.option_values import register_product_option_values
from app.modules.quotes.service import ensure_drawing_customer
from app.modules.tubes.bom_catalog import normalize_imported_borrows
from app.platform.audit_store import log_event
from app.platform.record_revision import revision_time
from app.product_media import check_discovered_image_ownership, product_image_deletion_paths

from ._authorization import SyncAccess, SyncPermissionError
from ._comparison import (
    changes_customer_identity,
    MATERIAL_IDENTITY_CONFLICT,
    bom_origin_matches,
    check_archived_material_changes,
    check_bom_identities,
    columns,
    package_digest,
    incoming_status,
    legacy_material_matches,
    local_media_state,
    newer_revision,
    normalized_incoming,
    state_token,
    syncable_incoming_rows,
    unresolved_customers,
)
from ._date_changes import Selection, apply_deletions, check_product_identities, date_scope, local_deletions
from ._media_transaction import archive_media_files
from ._package_archive import Manifest, PackageReader, Payload
from ._package_snapshot import prepared_package
from ._product_drawings import (
    apply_drawing_references, archive_deleted_drawings, check_imported_drawings, deletion_paths, drawing_import_problem,
)
from ._product_image_transfer import PRODUCT_IMAGE_SLOTS_FIELD, product_image_entries
from ._product_options import apply_options, missing_local_options
from ._quote_customers import customer_name_key, customer_name_matches
from ._quote_numbers import plan_quote_numbers, reserve_imported_numbers
from ._schema import DATASETS, LOCAL_MEDIA_COLUMNS, MEDIA_DATASETS
from ._development import apply_aggregates, verify_applied_files
from ._development_files import restore_development_files


IncomingNormalizer = Callable[[str, object], dict[str, object]]
MediaCopy = Callable[
    [Path, dict[str, object], dict[str, bool], Path, list[tuple[Path, Path | None]]],
    None,
]
MediaRestore = Callable[[list[tuple[Path, Path | None]]], None]
ProductImageApply = Callable[
    [sqlite3.Connection, Path, dict[str, object], Path, list[tuple[Path, Path | None]], dict[str, str]],
    int,
]
QuoteCustomerResolver = Callable[
    [sqlite3.Connection, dict[str, list[dict[str, object]]], dict[str, str | None], dict[str, str]],
    None,
]


def _reconcile_bom_removals(connection: sqlite3.Connection, payload: Payload) -> None:
    for incoming in payload.get("bom_links", []):
        removed = connection.execute("SELECT removed_at FROM bom_removed_links WHERE sync_id=?", (incoming["sync_id"],)).fetchone()
        if not removed:
            continue
        if not newer_revision(incoming.get("updated_at"), removed["removed_at"]):
            raise ValueError(f"本机已移除 {incoming['parent']} / {incoming['child']}，请使用包含最新移除或恢复记录的数据包。")
        connection.execute("DELETE FROM bom_removed_sources WHERE relation=?", (incoming["sync_id"],))
        connection.execute("DELETE FROM bom_removed_links WHERE sync_id=?", (incoming["sync_id"],))
    for incoming in payload.get("bom_removed_links", []):
        active = connection.execute("SELECT updated_at FROM bom_links WHERE sync_id=?", (incoming["sync_id"],)).fetchone()
        if not active:
            continue
        if not newer_revision(incoming["removed_at"], active["updated_at"]):
            raise ValueError(f"{incoming['parent']} / {incoming['child']} 在移除后又有修改，请重新核对。")
        connection.execute("DELETE FROM bom_source_aliases WHERE relation=?", (incoming["sync_id"],))
        connection.execute("DELETE FROM bom_links WHERE sync_id=?", (incoming["sync_id"],))


def _normalize_quote_customer_links(
    connection: sqlite3.Connection,
    *,
    imported_quotes: dict[int, dict[str, object]],
    renamed: dict[int, str],
    new_names: set[str],
) -> None:
    """Link written quotes and maintain only the customer identities changed in this transaction."""
    if not (imported_quotes or renamed or new_names):
        return
    customers = {row["id"]: row["name"] for row in connection.execute("SELECT id, name FROM customers")}
    by_name: dict[str, list[int]] = {}
    for customer_id, name in customers.items():
        by_name.setdefault(customer_name_key(name), []).append(customer_id)
    old_names = {customer_name_key(old): cid for cid, old in renamed.items()}
    added_names = {customer_name_key(name) for name in new_names}
    for row in connection.execute("SELECT id, customer_id, customer_name FROM quote_records ORDER BY id").fetchall():
        quote_id = row["id"]
        customer_id = row["customer_id"]
        if quote_id in imported_quotes:
            name = imported_quotes[quote_id]["customer_name"]
            matches = by_name.get(customer_name_key(name), [])
            if len(matches) != 1:
                raise ValueError(f"报价客户 {name} 无法映射到本机客户。")
            target_id = matches[0]
        elif customer_id in renamed:
            target_id = customer_id
        elif customer_id is None:
            name_key = customer_name_key(row["customer_name"])
            if name_key in old_names:
                target_id = old_names[name_key]
            elif name_key in added_names and len(by_name.get(name_key, [])) == 1:
                target_id = by_name[name_key][0]
            else:
                continue
        else:
            continue
        target_name = customers[target_id]
        if customer_id == target_id and row["customer_name"] == target_name:
            continue
        if customer_id != target_id:
            # Only the final local mapping identifies the owner, including for legacy name-only quotes.
            ensure_drawing_customer(connection, quote_id, target_id)
        # Imported rows already received their revision in _write_values.
        if quote_id in imported_quotes:
            connection.execute(
                "UPDATE quote_records SET customer_id = ?, customer_name = ? WHERE id = ?",
                (target_id, target_name, quote_id),
            )
        else:
            connection.execute(
                """UPDATE quote_records SET customer_id = ?, customer_name = ?, version = version + 1,
                   updated_at = datetime('now','localtime') WHERE id = ?""",
                (target_id, target_name, quote_id),
            )


def _write_values(
    key: str,
    write_columns: list[str],
    incoming: dict[str, object],
    local_row: sqlite3.Row | None,
) -> list[object]:
    values = [incoming[column] for column in write_columns]
    if key == "tubes" and local_row is not None:
        # Direct and borrowed local cost bindings include the creation timestamp.
        # Repricing must survive a catalogue update, but not deletion and recreation.
        values[write_columns.index("created_at")] = local_row["created_at"]
    if key == "quotes" and local_row is not None and "version" in write_columns:
        values[write_columns.index("version")] = int(local_row["version"] or 0) + 1
    if key == "products" and local_row is not None and incoming["updated_at"] == local_row["updated_at"]:
        values[write_columns.index("updated_at")] = revision_time(local_row["updated_at"])
    return values


def resolve_quote_customers(
    connection: sqlite3.Connection,
    payload: dict[str, list[dict[str, object]]],
    mappings: dict[str, str | None],
    customer_ids: dict[str, str],
) -> None:
    unresolved = unresolved_customers(connection, payload)
    if not unresolved:
        return
    missing = [name for name in unresolved if name not in mappings]
    if missing:
        raise ValueError("报价包含本机未登记的客户，请为每个客户选择新建或映射：" + "、".join(missing[:10]))
    for name in unresolved:
        target = mappings.get(name)
        if target is None:
            sync_id = customer_ids.get(customer_name_key(name)) or customer_sync_id(name)
            existing = connection.execute("SELECT name FROM customers WHERE sync_id = ?", (sync_id,)).fetchone()
            if existing is None:
                connection.execute("INSERT INTO customers (name, sync_id) VALUES (?, ?)", (name, sync_id))
            elif customer_name_key(existing["name"]) != customer_name_key(name):
                raise ValueError(f"「{name}」是已有客户的历史名称，不能重复新建。请重新预览并映射到已有客户。")
            continue
        local = connection.execute(
            "SELECT name FROM customers WHERE name = ? COLLATE NOCASE",
            (target,),
        ).fetchone()
        if local is None:
            raise ValueError(f"映射目标客户 {target} 不存在，请重新上传预览。")
        canonical = str(local["name"])
        for row in payload["quotes"]:
            if str(row.get("customer_name") or "").strip() == name:
                row["customer_name"] = canonical


def _apply_package(
    database_path: Path,
    package_path: Path,
    *,
    backup_path: Path,
    actor: str,
    expected_token: str,
    selected_conflicts: dict[str, set[str]],
    customer_mappings: dict[str, str | None],
    include_drawings: bool,
    include_images: bool,
    include_material_drawings: bool,
    deactivate_local_only: bool,
    selected_deletions: Selection,
    permitted_deletions: Collection[str],
    content: tuple[Manifest, Payload],
    media_dirs: dict[str, Path | None],
    normalized_incoming_fn: IncomingNormalizer = normalized_incoming,
    media_copy_fn: MediaCopy,
    media_restore_fn: MediaRestore,
    product_image_apply_fn: ProductImageApply,
    resolve_quote_customers_fn: QuoteCustomerResolver = resolve_quote_customers,
    development_file_dir: Path | None = None,
    original_package_path: Path,
    allow_development: bool = True,
    allow_costing: bool = False,
    access: SyncAccess | None = None,
) -> dict[str, dict[str, int]]:
    initial_digest = package_digest(package_path)
    manifest, payload = content
    date_changes = cast(dict | None, manifest.get("date_changes"))
    if date_changes is not None and deactivate_local_only:
        raise ValueError("日期业务包不能停用包外产品。")
    if "development" in payload and not allow_development:
        raise ValueError("没有开发资料编辑及文件访问权限。")
    if "costing" in payload and not allow_costing:
        raise ValueError("没有成本核算维护权限。")
    backup_path.parent.mkdir(parents=True, exist_ok=True)
    backup = sqlite3.connect(backup_path)
    try:
        with connect(database_path) as source:
            source.backup(backup)
        backup.commit()
    finally:
        backup.close()
    result: dict[str, dict[str, int]] = {}
    media_changes: list[tuple[Path, Path | None]] = []
    development_changes, development_verification = [], None
    media_backup_root = backup_path.with_name(f"{backup_path.name}.media")
    connection = connect(database_path)
    try:
        connection.execute("BEGIN IMMEDIATE")
        check_archived_material_changes(connection, payload)
        material_sources = current_stamping_source_ids(connection) if "materials" in payload else set()
        if "materials" in payload:
            material_sources.update(r[0] for r in connection.execute(
                "SELECT origin FROM bom_links WHERE origin IS NOT NULL UNION SELECT origin FROM bom_source_aliases UNION SELECT origin FROM bom_removed_sources"))
        deletions = local_deletions(connection, payload) if date_changes else {}
        if state_token(connection, package_path, tuple(payload), material_sources=material_sources, deletions=deletions,
                       scope=date_scope(connection, payload, date_changes),
                       media_state=local_media_state(connection, manifest, media_dirs),
                       development_file_dir=development_file_dir, development_rows=payload.get("development", [])) != expected_token:
            raise ValueError("预览后数据包或本机数据已变化，请重新上传预览。")
        check_product_identities(connection, payload, date_changes)
        check_bom_identities(connection, payload)
        customer_ids = cast(dict[str, str], manifest.get("quote_customer_ids", {}))
        blocked_customers, quote_owners = customer_name_matches(connection, payload, customer_ids)
        plan_quote_numbers(
            connection, payload.get("quotes", []), cast(dict, manifest.get("quote_batch_peers", {})),
            legacy_v1=manifest["version"] == 1,
        )
        if access is not None:
            if any(key not in permitted_deletions for key in selected_deletions):
                raise SyncPermissionError("没有所选业务数据的删除权限，整包操作已取消。")
        media_requests = {
            "drawings": include_drawings,
            "product_images": include_images,
            "material_drawings": include_material_drawings,
        }
        requested_media = {
            key: requested
            for key, requested in media_requests.items()
            if MEDIA_DATASETS[key] in payload
        }
        version = manifest["version"]
        structured_product_images = isinstance(version, int) and version >= 4 and requested_media.get("product_images") is True
        legacy_media_requests = dict(requested_media)
        if structured_product_images:
            legacy_media_requests["product_images"] = False
        if requested_media.get("drawings"):
            problem = drawing_import_problem(connection, manifest, payload["products"])
            if problem:
                raise ValueError(problem)
        media_copy_fn(package_path, manifest, legacy_media_requests, media_backup_root, media_changes)
        imported_quotes: dict[int, dict[str, object]] = {}
        renamed: dict[int, str] = {}
        accepted_names: set[str] = set()
        new_names: set[str] = set()
        imported_numbers: set[str] = set()
        imported_tubes: set[str] = set()
        imported_products: set[str] = set()
        previous_image_revisions: dict[str, str] = {}
        new_products: set[str] = set()
        kept_deleted_products: set[str] = set()
        previous_tubes = bom_tube_references(connection) if payload.get("tubes") else {}
        check_bom = bool({"bom_parts", "bom_links", "materials"}.intersection(payload))
        previous_overlaps = pending_overlaps(connection) if check_bom else set()
        # Only legacy packages may infer options from product fields. Bilingual
        # packages must honor the reviewed dictionary, including disabled aliases.
        missing_options: dict[str, str] = {}
        if "product_options" in payload:
            result["product_options"] = apply_options(
                connection, payload["product_options"], selected_conflicts.get("product_options", set()), access,
            )
            if result["product_options"]["conflict"]:
                missing_options = missing_local_options(connection, payload["products"])
        for key, incoming_rows in payload.items():
            if key == "product_options":
                continue
            if key == "costing":
                result[key] = apply_costing(connection, incoming_rows[0], selected_conflicts.get(key, set()))
                continue
            if key == "development":
                result[key], development_verification = apply_aggregates(connection, package_path, incoming_rows, development_file_dir, selected_conflicts.get(key, set()), development_changes)
                continue
            table, identity, _label = DATASETS[key]
            syncable_rows, ignored_inactive = syncable_incoming_rows(key, incoming_rows, include_inactive=date_changes is not None)
            record_columns = columns(connection, table)
            write_columns = [
                column for column in record_columns if column not in LOCAL_MEDIA_COLUMNS.get(key, set())
            ]
            insert_sql = ", ".join(write_columns)
            placeholders = ", ".join("?" for _ in write_columns)
            updates = ", ".join(f"{column}=excluded.{column}" for column in write_columns if column != identity)
            local_rows = connection.execute(f"SELECT * FROM {table}").fetchall()
            local = {str(row[identity]): row for row in local_rows}
            if key == "products" and structured_product_images:
                # An accepted price conflict can overwrite updated_at with a remote clock.
                # Invalidate the local revision visible before either write, once per product.
                previous_image_revisions = {code: row["updated_at"] for code, row in local.items()}
            material_matches = legacy_material_matches(local, syncable_rows, material_sources) if key == "materials" else None
            bom_matches = bom_origin_matches(local_rows, syncable_rows) if key == "bom_links" else {}
            counts = {
                "new": 0,
                "updated": 0,
                "conflict": 0,
                "unchanged": 0,
                "ignored_inactive": ignored_inactive,
            }
            for raw_incoming in syncable_rows:
                incoming = normalized_incoming_fn(key, raw_incoming)
                row_status, local_row, adopt_sync_id = incoming_status(
                    key,
                    local,
                    local_rows,
                    incoming,
                    record_columns,
                    material_matches,
                    bom_matches,
                    deletions.get(key, {}).get(str(incoming[identity])),
                    quote_owners if key == "quotes" else blocked_customers,
                )
                selected_conflict = (
                    row_status == "conflict"
                    and str(incoming[identity]) in selected_conflicts.get(key, set())
                )
                if selected_conflict:
                    if key == "customers" and customer_name_key(incoming["name"]) in blocked_customers:
                        raise ValueError("本机已有同名客户，不能将另一客户改为此名称，请核对客户标识。")
                    if material_matches is not None and str(incoming[identity]) in material_matches.protected:
                        raise ValueError(MATERIAL_IDENTITY_CONFLICT)
                    row_status = "updated"
                counts[row_status] += 1
                if row_status in {"unchanged", "conflict"}:
                    if key == "products" and local_row is None:
                        kept_deleted_products.add(str(incoming[identity]))
                    continue
                if key == "products" and (absent := missing_options.get(str(incoming[identity]))):
                    if access is not None:
                        access.require("manage_product_options")
                    raise ValueError(
                        f"本机缺少产品 {incoming[identity]} 引用的{absent}。请先补齐或勾选采用包内整套基础信息。"
                    )
                if access is not None:
                    denied = access.row_denial(
                        key, new=local_row is None,
                        identity_changed=key == "customers" and changes_customer_identity(local_row, incoming),
                    )
                    if denied:
                        raise SyncPermissionError(f"缺少权限（{denied}），整包操作已取消。")
                if key == "customers":
                    if local_row is None:
                        new_names.add(str(incoming["name"]))
                    elif local_row["name"] != incoming["name"]:
                        renamed[int(local_row["id"])] = str(local_row["name"])
                        accepted_names.add(customer_name_key(incoming["name"]))
                if selected_conflict and str(incoming[identity]) in bom_matches:
                    previous_id = bom_matches[str(incoming[identity])]["sync_id"]
                    # Other historical sources may still own the previous relationship.
                    if connection.execute("SELECT 1 FROM bom_source_aliases WHERE relation = ?", (previous_id,)).fetchone():
                        connection.execute("UPDATE bom_links SET origin = NULL WHERE sync_id = ?", (previous_id,))
                    else:
                        connection.execute("DELETE FROM bom_links WHERE sync_id = ?", (previous_id,))
                elif selected_conflict and local_row is not None and str(local_row[identity]) != str(incoming[identity]):
                    assignments = ", ".join(f"{column} = ?" for column in write_columns)
                    connection.execute(
                        f"UPDATE {table} SET {assignments} WHERE id = ?",
                        _write_values(key, write_columns, incoming, local_row) + [local_row["id"]],
                    )
                    if key == "quotes":
                        imported_quotes[int(local_row["id"])] = incoming
                    continue
                if adopt_sync_id and local_row is not None:
                    if key == "materials":
                        # Keep the latest known timestamp for later conflict detection on this part.
                        connection.execute("UPDATE material_items SET sync_id=?, updated_at=MAX(updated_at, ?) WHERE id=?",
                                           (incoming[identity], incoming["updated_at"], local_row["id"]))
                    else:
                        connection.execute(f"UPDATE {table} SET sync_id = ? WHERE id = ?", (incoming[identity], local_row["id"]))
                    continue
                connection.execute(
                    f"INSERT INTO {table} ({insert_sql}) VALUES ({placeholders}) "
                    f"ON CONFLICT({identity}) DO UPDATE SET {updates}",
                    _write_values(key, write_columns, incoming, local_row),
                )
                if key == "tubes":
                    imported_tubes.add(str(incoming[identity]))
                if key == "products":
                    imported_products.add(str(incoming[identity]))
                    if local_row is None:
                        new_products.add(str(incoming[identity]))
                    if "product_options" not in payload:
                        register_product_option_values(
                            connection,
                            series=str(incoming.get("series") or ""),
                            item=str(incoming.get("item") or ""),
                            product_status=str(incoming.get("product_status") or ""),
                        )
                if key == "quotes":
                    imported = connection.execute(
                        f"SELECT id FROM {table} WHERE {identity} = ?",
                        (incoming[identity],),
                    ).fetchone()
                    if imported is None:
                        raise RuntimeError("Imported quote could not be reloaded.")
                    imported_quotes[int(imported["id"])] = incoming
                    imported_numbers.add(str(incoming.get("quote_no") or ""))
            result[key] = counts
        if imported_numbers:
            reserve_imported_numbers(connection, imported_numbers)
        if check_bom:
            from app.modules.materials.bom_store import validate_graph, migrate_rows
            _reconcile_bom_removals(connection, payload)
            validate_graph(connection, previous_overlaps=previous_overlaps)
            material_counts = result.get("materials", {})
            if material_counts.get("new") or material_counts.get("updated"):
                migrate_rows(connection)
                check_pending(connection, overlap=True, previous=previous_overlaps)
        if imported_tubes:
            normalize_imported_borrows(connection, imported_tubes)
        if previous_tubes:
            validate_tube_import(connection, previous_tubes)
        drawing_root = media_dirs.get("drawings")
        if requested_media.get("drawings") and drawing_root is not None:
            apply_drawing_references(connection, manifest, payload["products"], drawing_root, media_backup_root, media_changes)
        check_imported_drawings(connection, imported_products)
        if structured_product_images:
            if kept_deleted_products:
                slots = [entry for entry in product_image_entries(manifest) if entry["bld_no"] not in kept_deleted_products]
                manifest = {**manifest, "media": {**cast(dict, manifest["media"]), PRODUCT_IMAGE_SLOTS_FIELD: slots}}
            product_image_apply_fn(connection, package_path, manifest, media_backup_root, media_changes,
                                   previous_image_revisions)
        image_root = media_dirs.get("product_images")
        if image_root and new_products:
            check_discovered_image_ownership(connection, new_products, image_root)
        if deactivate_local_only and "products" in payload:
            syncable_products, _ignored_inactive = syncable_incoming_rows("products", payload["products"])
            incoming_bld = {str(row["bld_no"]) for row in syncable_products}
            placeholders = ", ".join("?" for _ in incoming_bld) or "''"
            cursor = connection.execute(
                f"UPDATE products SET active = 0, updated_at = ? WHERE active = 1 AND bld_no NOT IN ({placeholders})",
                [datetime.now().strftime("%Y-%m-%d %H:%M:%S"), *sorted(incoming_bld)],
            )
            result["products"]["deactivated"] = int(cursor.rowcount)
        if imported_quotes:
            # A conflict kept local must not create an unrelated customer. Resolve only rows actually written.
            written = {"quotes": list(imported_quotes.values())}
            for quote in written["quotes"]:
                name = str(quote["customer_name"]).strip()
                name_key = customer_name_key(name)
                expected = quote_owners.get(name_key)
                if expected is not None and name_key not in accepted_names:
                    if access is not None:
                        access.require("view_customers")
                    if customer_mappings.get(name) != expected:
                        raise ValueError(f"「{name}」与本机客户名称不一致，不能按同名匹配。请明确映射到同一标识的客户「{expected}」。")
                    quote["customer_name"] = expected
            for name in unresolved_customers(connection, written):
                if access is not None:
                    access.require("view_customers" if customer_mappings.get(name) else "add_customers")
                if name in customer_mappings and customer_mappings[name] is None:
                    new_names.add(name)
            resolve_quote_customers_fn(connection, written, customer_mappings, customer_ids)
        _normalize_quote_customer_links(
            connection, imported_quotes=imported_quotes, renamed=renamed, new_names=new_names,
        )
        deleting = selected_deletions.get("products", set())
        pdfs = deletion_paths(connection, deleting) if drawing_root else set()
        images = product_image_deletion_paths(connection, deleting, image_root) if image_root else set()
        for key, count in apply_deletions(connection, database_path, date_changes["deletions"] if date_changes else [],
                                          selected_deletions, permitted_deletions, actor).items():
            result[key]["deleted"] = count
        if drawing_root and pdfs:
            archive_deleted_drawings(connection, pdfs, drawing_root, media_backup_root, media_changes)
        if image_root and images:
            archive_media_files(images, image_root, media_backup_root / "product_images", media_changes)
        log_event(
            connection,
            "导入业务数据包",
            "business_sync",
            package_path.name,
            "；".join(
                f"{DATASETS[key][2]}新增 {counts['new']}、更新 {counts['updated']}、冲突 {counts['conflict']}"
                + (f"、忽略禁用 {counts['ignored_inactive']}" if counts["ignored_inactive"] else "")
                + (f"、删除 {counts['deleted']}" if counts.get("deleted") else "")
                for key, counts in result.items()
            ),
            actor=actor,
        )
        if development_verification is not None:
            verify_applied_files(development_file_dir, development_verification)
        if package_digest(original_package_path) != initial_digest:
            raise ValueError("提交前数据包已变化，请重新预览。")
        connection.commit()
    except Exception:
        # Product uploads also take the SQLite writer lock. Keep it until all files are restored.
        try:
            try:
                restore_development_files(development_changes)
            finally:
                media_restore_fn(media_changes)
        finally:
            connection.rollback()
        raise
    finally:
        connection.close()
    return result


def apply_package(database_path: Path, package_path: Path, *, read_package_fn: PackageReader, **kwargs):
    with prepared_package(package_path, read_package_fn) as (snapshot, content):
        return _apply_package(
            database_path, snapshot, original_package_path=package_path, content=content, **kwargs,
        )
