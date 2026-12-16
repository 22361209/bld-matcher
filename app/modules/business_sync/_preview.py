from __future__ import annotations

from collections.abc import Callable, Collection
from pathlib import Path
from typing import cast

from app.database import connect
from app.modules.costing.business_sync import current_stamping_source_ids, preview_costing

from app.modules.products.catalog_language import CATALOG_FIELDS
from app.modules.products.packaging import PACKAGING_FIELDS
from app.platform.record_revision import EditConflict
from app.product_media import check_discovered_image_ownership

from ._authorization import SyncAccess
from ._comparison import (
    changes_customer_identity,
    MATERIAL_IDENTITY_CONFLICT,
    bom_origin_matches,
    check_archived_material_changes,
    check_bom_identities,
    all_comparison_fields,
    package_digest,
    columns,
    comparison_fields,
    incoming_status,
    legacy_material_matches,
    local_media_state,
    media_summary,
    normalized_incoming,
    preview_label,
    revision_column,
    state_token,
    syncable_incoming_rows,
)
from ._date_changes import check_product_identities, date_scope, local_deletions, preview_deletions
from ._package_archive import Manifest, PackageReader, Payload
from ._package_snapshot import prepared_package
from ._product_drawings import drawing_import_problem
from ._product_image_transfer import product_image_entries
from ._product_options import preview_options
from ._quote_customers import customer_name_key, customer_name_matches
from ._quote_numbers import plan_quote_numbers
from ._schema import DATASETS
from ._tube_weights import TUBE_WEIGHT_FIELDS
from ._development import preview_aggregates


IncomingNormalizer = Callable[[str, object], dict[str, object]]
MediaSummarizer = Callable[[dict[str, object]], dict[str, object]]


def _preview_package(
    database_path: Path,
    package_path: Path,
    *,
    content: tuple[Manifest, Payload],
    media_dirs: dict[str, Path | None],
    normalized_incoming_fn: IncomingNormalizer = normalized_incoming,
    media_summary_fn: MediaSummarizer = media_summary,
    development_file_dir: Path | None = None,
    allow_development: bool = True,
    allow_costing: bool = False,
    permitted_deletions: Collection[str] = (),
    access: SyncAccess | None = None,
) -> dict[str, object]:
    manifest, payload = content
    date_changes = cast(dict | None, manifest.get("date_changes"))
    if "development" in payload and not allow_development:
        raise ValueError("没有开发资料及文件访问权限。")
    if "costing" in payload and not allow_costing:
        raise ValueError("没有成本核算查看权限。")
    summary: dict[str, dict[str, object]] = {}
    required_actions: set[str] = set()
    mandatory_names: set[str] = set()
    optional_names: dict[str, str] = {}
    added_customers: set[str] = set()
    renamed_customers: set[str] = set()
    conditional_customers: set[str] = set()
    new_products: set[str] = set()
    images_required = False
    with connect(database_path) as connection:
        # Keep comparison rows, customer choices and the token in one read snapshot.
        connection.execute("BEGIN")
        check_product_identities(connection, payload, date_changes)
        check_bom_identities(connection, payload)
        customer_ids = cast(dict[str, str], manifest.get("quote_customer_ids", {}))
        blocked_customers, quote_owners = customer_name_matches(connection, payload, customer_ids)
        deletions = local_deletions(connection, payload) if date_changes else {}
        number_changes = plan_quote_numbers(
            connection, payload.get("quotes", []), cast(dict, manifest.get("quote_batch_peers", {})),
            legacy_v1=manifest["version"] == 1,
        )
        check_archived_material_changes(connection, payload)
        material_sources = current_stamping_source_ids(connection) if "materials" in payload else set()
        if "materials" in payload:
            material_sources.update(r[0] for r in connection.execute(
                "SELECT origin FROM bom_links WHERE origin IS NOT NULL UNION SELECT origin FROM bom_source_aliases UNION SELECT origin FROM bom_removed_sources"))
        for key, incoming_rows in payload.items():
            if key == "product_options":
                continue
            if key == "costing":
                summary[key] = preview_costing(connection, incoming_rows[0])
                continue
            if key == "development":
                summary[key] = preview_aggregates(connection, incoming_rows, development_file_dir)
                continue
            table, identity, label = DATASETS[key]
            revision = revision_column(key)
            syncable_rows, ignored_inactive = syncable_incoming_rows(key, incoming_rows, include_inactive=date_changes is not None)
            record_columns = columns(connection, table)
            optional_columns = {"products": (*CATALOG_FIELDS, *PACKAGING_FIELDS), "materials": ("net_weight", "material_grade"),
                                "customers": ("code", "status") if manifest["version"] == 1 else (),
                                "tubes": TUBE_WEIGHT_FIELDS}.get(key, ())
            if any(
                identity not in row or any(column not in row for column in record_columns if column not in optional_columns)
                for row in incoming_rows
                if isinstance(row, dict)
            ):
                raise ValueError(f"{label}字段与当前系统不一致，请先升级后再导入。")
            local_rows = connection.execute(f"SELECT * FROM {table}").fetchall()
            local = {str(row[identity]): row for row in local_rows}
            material_matches = legacy_material_matches(local, syncable_rows, material_sources) if key == "materials" else None
            bom_matches = bom_origin_matches(local_rows, syncable_rows) if key == "bom_links" else {}
            counts = {
                "new": 0,
                "updated": 0,
                "conflict": 0,
                "unchanged": 0,
                "ignored_inactive": ignored_inactive,
            }
            rows: list[dict[str, object]] = []
            conflicts: list[dict[str, object]] = []
            for raw_incoming in syncable_rows:
                incoming = normalized_incoming_fn(key, raw_incoming)
                if not isinstance(incoming, dict):
                    raise ValueError(f"{label}包含无效记录。")
                deleted_at = deletions.get(key, {}).get(str(incoming[identity]))
                row_status, local_row, _adopt_sync_id = incoming_status(
                    key,
                    local,
                    local_rows,
                    incoming,
                    record_columns,
                    material_matches,
                    bom_matches,
                    deleted_at,
                    quote_owners if key == "quotes" else blocked_customers,
                )
                counts[row_status] += 1
                if key == "products" and row_status == "new":
                    new_products.add(str(incoming[identity]))
                denied = access.row_denial(
                    key, new=local_row is None,
                    identity_changed=key == "customers" and changes_customer_identity(local_row, incoming),
                ) if access is not None else ""
                if denied and row_status in ("new", "updated"):
                    required_actions.add(denied)
                if key == "customers":
                    new_name = str(incoming["name"]).strip().upper()
                    old_name = str(local_row["name"]).strip().upper() if local_row is not None else ""
                    if row_status in ("new", "updated"):
                        added_customers.add(new_name)
                        if old_name and old_name != new_name:
                            renamed_customers.add(old_name)
                    elif row_status == "conflict" and old_name != new_name and not denied:
                        conditional_customers.update((old_name, new_name))
                if key == "quotes" and not _adopt_sync_id:
                    name = str(incoming.get("customer_name") or "").strip()
                    if row_status in ("new", "updated"):
                        mandatory_names.add(name)
                    elif row_status == "conflict" and not denied:
                        optional_names[str(incoming[identity])] = name
                if row_status == "conflict":
                    homonym = key == "customers" and customer_name_key(incoming["name"]) in blocked_customers
                    comparison = incoming
                    if key == "quotes" and (target := quote_owners.get(customer_name_key(incoming["customer_name"]))):
                        comparison = dict(incoming, customer_name=target)
                    protected = material_matches is not None and str(incoming[identity]) in material_matches.protected
                    restore = [{"label": "记录状态", "before": "已删除", "after": "恢复包内记录", "changed": True}]
                    conflicts.append(
                        {
                            **({"selectable": False, "reason": MATERIAL_IDENTITY_CONFLICT} if protected else {}),
                            **({"selectable": False, "reason": f"缺少权限（{denied}）。"} if denied else {}),
                            **({"selectable": False, "reason": "本机同名客户标识不同，保留本机名称。"} if homonym else {}),
                            "key": str(incoming[identity]),
                            "label": preview_label(key, incoming),
                            "fields": comparison_fields(key, local_row, comparison, record_columns) if local_row else restore,
                            "all_fields": (
                                all_comparison_fields(key, local_row, comparison, record_columns) if local_row else restore
                            ),
                            "local_updated_at": local_row[revision] if local_row else deleted_at or "",
                            "incoming_updated_at": incoming.get(revision, ""),
                        }
                    )
                if row_status != "unchanged":
                    rows.append(
                        {
                            "status": row_status,
                            "key": str(incoming[identity]),
                            "label": preview_label(key, incoming),
                            "local_updated_at": local_row[revision] if local_row else deleted_at or "",
                            "incoming_updated_at": incoming.get(revision, ""),
                            "change_kind": incoming.get("change_kind"),
                            "change_at": incoming.get("change_at"),
                        }
                    )
            if key == "products" and date_changes is None:
                incoming_ids = {str(row[identity]) for row in syncable_rows}
                counts["local_only"] = sum(
                    1
                    for row in local_rows
                    if bool(row["active"]) and str(row[identity]) not in incoming_ids
                )
            summary[key] = {"label": label, "counts": counts, "rows": rows, "conflicts": conflicts}
            if key == "quotes":
                summary[key]["number_changes"] = number_changes
                if date_changes and "customers" in payload:
                    known_names = set(customer_ids) | {customer_name_key(row["name"]) for row in payload["customers"]}
                    summary[key]["name_only_customers"] = sorted({
                        str(row["customer_name"]) for row in incoming_rows
                        if customer_name_key(row["customer_name"]) not in known_names
                    })
                summary[key]["legacy_date_warning"] = bool(
                    date_changes and "quote_batch_peers" not in manifest and counts["new"]
                )
        if "product_options" in payload:
            options = preview_options(connection, payload["product_options"], access, payload["products"], summary["products"])
            if options["denied_required"]:
                required_actions.add(options["denied_required"])
            summary["product_options"] = options
        if new_products and (images := media_dirs.get("product_images")):
            try:
                check_discovered_image_ownership(connection, new_products, images)
            except EditConflict:
                # Only explicitly imported slots can prevent a blank slot finding another product's file.
                filled = {(entry["bld_no"], entry["slot"]) for entry in product_image_entries(manifest)}
                if not filled:
                    raise
                check_discovered_image_ownership(connection, new_products, images, filled=filled)
                images_required = True
        drawing_problem = drawing_import_problem(connection, manifest, payload.get("products", []))
        media_state = local_media_state(connection, manifest, media_dirs)
        scope = date_scope(connection, payload, date_changes)
        token = state_token(connection, package_path, tuple(payload), material_sources=material_sources, deletions=deletions,
                            scope=scope,
                            media_state=media_state,
                            development_file_dir=development_file_dir, development_rows=payload.get("development", []))
        # A conflicting customer rename is optional. The matching quote can need a mapping
        # for either name, depending on which customer version the operator keeps.
        pending_names = mandatory_names.union(optional_names.values())
        local_names = [str(row["name"]) for row in connection.execute(
            "SELECT name FROM customers ORDER BY name COLLATE NOCASE"
        )] if pending_names else []
        known = {name.upper() for name in local_names} - renamed_customers - conditional_customers
        known.update(added_customers)
        disputed = {name: quote_owners[customer_name_key(name)] for name in pending_names
                    if name.upper() not in added_customers and customer_name_key(name) in quote_owners}
        known.difference_update(name.upper() for name in disputed)
        conditional_customers.difference_update(name.upper() for name in disputed if customer_name_key(name) in blocked_customers)
        missing_customers = sorted(name for name in pending_names if name and name.upper() not in known)
        mandatory_mappings = sorted(name for name in mandatory_names.intersection(missing_customers)
                                    if name.upper() not in conditional_customers)
        customer_options = local_names if missing_customers and (access is None or "view_customers" in access.granted) else []
        if missing_customers and not customer_options and access is not None and "add_customers" not in access.granted:
            # Keep optional conflicts local when there is no permitted way to resolve their customers.
            missing = set(missing_customers)
            for conflict in cast(list[dict], summary["quotes"]["conflicts"]):
                if optional_names.get(conflict["key"]) in missing:
                    conflict.update(selectable=False, reason="无法新建或映射此报价的客户，保留当前端。")
            missing_customers = mandatory_mappings
        removals = (preview_deletions(connection, date_changes["deletions"], permitted_deletions, scope)
                    if date_changes and scope else [])
    return {
        "required_actions": sorted(required_actions),
        "date_changes": date_changes,
        "deletions": removals,
        "manifest": manifest,
        "summary": summary,
        "token": token,
        "required_customer_mappings": mandatory_mappings,
        "disputed_customers": disputed,
        "conditional_customer_mappings": [name for name in missing_customers if name.upper() in conditional_customers],
        "unresolved_customers": missing_customers,
        "customer_options": customer_options,
        "media": media_summary_fn(manifest),
        "images_required": images_required,
        "drawing_import_problem": drawing_problem,
        "existing_drawings": {key: sorted(name for name, digest in media_state.get(key, {}).items() if digest)
                              for key in ("drawings", "material_drawings")},
    }


def preview_package(database_path: Path, package_path: Path, *, read_package_fn: PackageReader, **kwargs) -> dict[str, object]:
    with prepared_package(package_path, read_package_fn) as (snapshot, content):
        result = _preview_package(database_path, snapshot, content=content, **kwargs)
        if package_digest(snapshot) != package_digest(package_path):
            raise ValueError("预览时数据包已变化，请重新上传预览。")
        return result
