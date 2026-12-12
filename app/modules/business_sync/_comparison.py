from __future__ import annotations

import hashlib
import json
import sqlite3
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from app.modules.costing.business_sync import costing_state, current_stamping_source_ids
from app.modules.materials.domain import material_grade_for_code
from app.modules.materials.weights import validated_net_weight
from app.modules.products.brand_normalization import canonicalize_brands
from app.modules.products.catalog_language import catalog_values
from app.platform.sync_identity import material_match_key, quote_match_key
from app.product_media import product_image_deletion_paths

from ._media_transaction import archive_media_state, media_digests
from ._date_changes import DateScope
from ._product_drawings import deletion_paths, previous_drawing_paths
from ._product_image_transfer import product_image_state
from ._schema import COMPARISON_EXCLUDED_COLUMNS, DATASETS, FIELD_LABELS, LOCAL_MEDIA_COLUMNS, MEDIA_DIRECTORIES
from ._tube_weights import normalize_synced_tube


def columns(connection: sqlite3.Connection, table: str) -> list[str]:
    return [str(row["name"]) for row in connection.execute(f"PRAGMA table_info({table})") if row["name"] != "id"]


def changed(
    key: str,
    local: sqlite3.Row | None,
    incoming: dict[str, object],
    record_columns: list[str],
) -> bool:
    # Local timestamps, attachments and edit counters can change independently of shared data.
    ignored = LOCAL_MEDIA_COLUMNS.get(key, set()) | COMPARISON_EXCLUDED_COLUMNS
    return local is None or any(
        local[column] != incoming.get(column)
        for column in record_columns
        if column not in ignored
    )


def revision_column(key: str) -> str:
    # Removed links retain the last active revision. Their removal and source rows share removed_at.
    return "removed_at" if key in {"bom_removed_links", "bom_removed_sources"} else "updated_at"


def newer_revision(incoming: object, current: object) -> bool:
    left, right = str(incoming or ""), str(current or "")
    try:
        return datetime.fromisoformat(left) > datetime.fromisoformat(right)
    except ValueError:
        return left > right  # legacy timestamps may be year-only values
    except TypeError:
        return False  # mixing offset-aware and local times cannot establish an order


def status(
    key: str,
    local: sqlite3.Row | None,
    incoming: dict[str, object],
    record_columns: list[str],
) -> str:
    if local is None:
        return "new"
    if not changed(key, local, incoming, record_columns):
        # A restored relationship can have exactly the same usage as before.
        # Keep the restoration clock so a delayed removal cannot delete it.
        if key == "bom_links" and newer_revision(incoming["updated_at"], local["updated_at"]):
            return "updated"
        return "unchanged"
    revision = revision_column(key)
    # A drawing upload or a local owner change advances the row clock. No existing
    # package can establish that a different price/status was actually edited later.
    sensitive = {"products": ("price_cny", "active"), "customers": ("status",)}
    if key == "quotes" or any(local[k] != incoming.get(k) for k in sensitive.get(key, ())):
        return "conflict"
    if not newer_revision(incoming.get(revision), local[revision]):
        return "conflict"
    return "updated"


def changes_customer_identity(local: sqlite3.Row | None, incoming: dict[str, object]) -> bool:
    return local is not None and any(local[key] != incoming.get(key, local[key]) for key in ("name", "code"))


def customer_name_key(value: object) -> str:
    return " ".join(str(value or "").split()).casefold()


def customer_collisions(connection: sqlite3.Connection, payload: dict) -> dict[str, str]:
    """Map a disputed package name to its own local name, never to the homonym's ID."""
    if not payload.get("customers"):
        return {}
    local = dict(connection.execute("SELECT sync_id, name FROM customers"))
    by_name = {customer_name_key(name): identifier for identifier, name in local.items()}
    blocked = {}
    for customer in payload["customers"]:
        if not customer.get("name") or not customer.get("sync_id"):
            raise ValueError("数据包中的客户缺少名称或同步标识。")
        key, identity = customer_name_key(customer["name"]), customer["sync_id"]
        if key in by_name and by_name[key] != identity:
            if identity not in local:
                raise ValueError(f"包内客户「{customer['name']}」与本机同名客户标识不同，请先核对客户资料。")
            blocked[key] = local[identity]
    return blocked


def unresolved_customers(
    connection: sqlite3.Connection,
    payload: dict[str, list[dict[str, object]]],
) -> list[str]:
    """报价行里本机 customers 表和数据包 customers 数据集都不存在的客户名。"""

    names = {str(row.get("customer_name") or "").strip() for row in payload.get("quotes", [])}
    names.discard("")
    if not names:
        return []
    local = {str(row["name"]).upper() for row in connection.execute("SELECT name FROM customers").fetchall()}
    incoming = {str(row.get("name") or "").strip().upper() for row in payload.get("customers", [])}
    return sorted(name for name in names if name.upper() not in local and name.upper() not in incoming)


def check_archived_material_changes(connection, payload):
    """A pre-BOM package cannot silently replace the source of a live shared master."""
    if "materials" not in payload or "bom_parts" in payload:
        return
    fields = ("model", "code", "part", "pieces", "thickness", "width", "length", "net_weight", "active")
    archived = {r["sync_id"]: r for r in connection.execute("""
        SELECT m.* FROM material_items m WHERE m.sync_id IN
        (SELECT origin FROM bom_links WHERE origin IS NOT NULL UNION SELECT origin FROM bom_source_aliases
         UNION SELECT origin FROM bom_removed_sources)
    """)}
    for incoming in payload["materials"]:
        source = archived.get(incoming["sync_id"])
        if source and any(k in incoming and incoming[k] != source[k] for k in fields):
            raise ValueError(f"旧版数据包修改了已归档的 {source['model']} / {source['code']}，请使用含 BOM 的新版数据包。")


def check_bom_identities(connection: sqlite3.Connection, payload: dict) -> None:
    """Keep exact spellings in references and SQLite's NOCASE primary key in agreement."""
    if "bom_parts" not in payload:
        return
    codes = {code.casefold(): code for code, in connection.execute("SELECT code FROM bom_parts")}
    for section, fields in (("bom_parts", ("code", "plate")), ("bom_links", ("parent", "child")),
                            ("bom_removed_links", ("parent", "child"))):
        for row in payload.get(section, []):
            for field in fields:
                code = row.get(field)
                if not code:
                    continue
                if not isinstance(code, str):
                    raise ValueError("BOM 物料编码无效。")
                other = codes.setdefault(code.casefold(), code)
                if other != code:
                    raise ValueError(f"BOM 物料编码 {other} 与 {code} 大小写不同，请统一编号后重新同步。")


def package_digest(package_path: Path) -> str:
    digest = hashlib.sha256()
    with package_path.open("rb") as package:
        while chunk := package.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def local_media_state(connection: sqlite3.Connection, manifest: dict[str, object],
                      media_dirs: dict[str, Path | None]) -> dict[str, dict[str, str | None]]:
    media = media_summary(manifest)
    destinations = {key: directory for key, directory in media_dirs.items() if directory and media.get(key)}
    state = {}
    version = manifest["version"]
    if isinstance(version, int) and version >= 4 and "product_images" in destinations:
        state["image_slots"] = product_image_state(connection, manifest, destinations.pop("product_images"))
    state.update(archive_media_state(manifest, destinations))
    if "drawings" in destinations:
        previous = previous_drawing_paths(connection, manifest)
        state["drawings"].update(media_digests(destinations["drawings"], previous))
    changes = manifest.get("date_changes")
    if isinstance(changes, dict):
        codes = {row["identity"] for row in changes["deletions"] if row["dataset"] == "products"}
        if codes and (root := media_dirs.get("drawings")):
            state["deleted_drawings"] = media_digests(root, deletion_paths(connection, codes))
        if codes and (images := media_dirs.get("product_images")):
            state["deleted_images"] = media_digests(images, product_image_deletion_paths(connection, codes, images))
    return state


def state_token(connection: sqlite3.Connection, package_path: Path, datasets: tuple[str, ...], *, material_sources: set[str],
                deletions: dict[str, dict[str, str]], media_state: dict[str, dict[str, str | None]],
                scope: DateScope | None = None,
                development_file_dir: Path | None = None, development_rows: list[dict] | None = None) -> str:
    state: dict[str, object] = {"deletions": deletions, "media": media_state}
    if scope is not None:
        state["deletion_links"] = scope.links
    if "quotes" in datasets:
        # Quotes-only imports still depend on the local customer chosen in preview.
        state["quote_customers"] = [list(row) for row in connection.execute(
            "SELECT id, sync_id, name FROM customers ORDER BY id"
        )]
        state["quote_number_counters"] = [list(row) for row in connection.execute(
            "SELECT day, last_seq FROM quote_no_counters ORDER BY day"
        )]
        state["reserved_contract_numbers"] = [row[0] for row in connection.execute(
            "SELECT DISTINCT source_quote_no FROM contract_documents WHERE source_quote_no <> '' ORDER BY source_quote_no"
        )]
    if "materials" in datasets:
        state["stamping_source_ids"] = sorted(material_sources)
        state["cost_weight_references"] = sorted(current_stamping_source_ids(connection))
    for key in datasets:
        if key == "costing":
            state[key] = costing_state(connection)
            continue
        if key == "development":
            from ._development import development_state
            state[key] = development_state(connection, development_rows or [], development_file_dir)
            continue
        table, identity, _label = DATASETS[key]
        record_columns = columns(connection, table)
        rows = connection.execute(
            f"SELECT {', '.join(record_columns)} FROM {table} ORDER BY {identity}"
        ).fetchall()
        if scope is not None and key == "products":
            # Date packages never deactivate unlisted products. Media ownership
            # is also checked against the full catalog under the write lock.
            rows = [row for row in rows if row[identity] in scope.products]
        state[key] = [[row[column] for column in record_columns] for row in rows]
    payload = json.dumps(
        {"package": package_digest(package_path), "state": state},
        default=str,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


MATERIAL_IDENTITY_CONFLICT = "本机成本单正在使用这条材料取重，或 BOM 已关联该材料来源，须保留本机材料的同步编号。"


@dataclass(frozen=True)
class MaterialIdentityMatches:
    by_incoming_id: dict[str, sqlite3.Row]
    protected: set[str]


def legacy_material_matches(local: dict[str, sqlite3.Row], incoming_rows: list[dict], material_sources: set[str]) -> MaterialIdentityMatches:
    """Reserve exact identities first, then match unmatched rows one-to-one using their old business key."""
    incoming_ids = {str(row["sync_id"]) for row in incoming_rows}
    available = defaultdict(list)
    for identity, row in local.items():
        if identity not in incoming_ids:
            available[material_match_key(dict(row))].append(row)
    unmatched = defaultdict(list)
    for incoming in incoming_rows:
        identity = str(incoming["sync_id"])
        if identity not in local:
            unmatched[material_match_key(incoming)].append(identity)
    matches = {identities[0]: available[key][0] for key, identities in unmatched.items()
               if len(identities) == 1 and len(available[key]) == 1}
    protected = {incoming_id for incoming_id, row in matches.items() if row["sync_id"] in material_sources}
    return MaterialIdentityMatches(matches, protected)


def equivalent_without_sync(
    key: str,
    local: sqlite3.Row,
    incoming: dict[str, object],
    record_columns: list[str],
) -> bool:
    ignored = {"sync_id", "created_at", "updated_at", "version"} | LOCAL_MEDIA_COLUMNS.get(key, set())
    return all(local[column] == incoming.get(column) for column in record_columns if column not in ignored)


def bom_origin_matches(
    local_rows: list[sqlite3.Row], incoming_rows: list[dict[str, object]],
) -> dict[str, sqlite3.Row]:
    """Match a legacy source whose assembly relationship has a different sync ID."""
    incoming_ids = {row["sync_id"] for row in incoming_rows}
    local_by_origin = {
        row["origin"]: row for row in local_rows
        if row["origin"] is not None and row["sync_id"] not in incoming_ids
    }
    return {
        str(row["sync_id"]): local_by_origin[row["origin"]]
        for row in incoming_rows if row["origin"] in local_by_origin
    }


def incoming_status(
    key: str,
    local: dict[str, sqlite3.Row],
    local_rows: list[sqlite3.Row],
    incoming: dict[str, object],
    record_columns: list[str],
    material_matches: MaterialIdentityMatches | None,
    bom_matches: dict[str, sqlite3.Row],
    deleted_at: str | None = None,
    blocked_customers: dict[str, str] | None = None,
) -> tuple[str, sqlite3.Row | None, bool]:
    identity = DATASETS[key][1]
    local_row = local.get(str(incoming[identity]))
    if key == "customers":
        # Early v1 customer lists did not carry code/status. In particular,
        # importing one must never silently reactivate a local disabled customer.
        incoming.setdefault("code", local_row["code"] if local_row is not None else "")
        incoming.setdefault("status", local_row["status"] if local_row is not None else "active")
        if blocked_customers and customer_name_key(incoming["name"]) in blocked_customers:
            return "conflict", local_row, False
    if key == "products":
        incoming.update(catalog_values(incoming, dict(local_row) if local_row else {}))
    if local_row is None and deleted_at:
        # Relaying a package records the receiving machine's import time.
        # A later timestamp cannot prove the source recreated the record.
        return "conflict", None, False
    if key == "tubes":
        normalize_synced_tube(incoming, dict(local_row) if local_row is not None else None)
    bom_match = bom_matches.get(str(incoming[identity]))
    if bom_match is not None:
        return "conflict", bom_match, False
    candidate = None
    # Different numbered batches may have exactly the same customer, model and date.
    # The old business-key adoption applies only to unnumbered historical quotes.
    if key == "quotes" and local_row is not None:
        incoming["quote_no"] = local_row["quote_no"]
        if blocked_customers and (target := blocked_customers.get(customer_name_key(incoming["customer_name"]))):
            # Compare with the only allowed mapped name. Re-importing an already resolved
            # quote is a no-op, but an existing link to the homonym must be reviewed.
            effective = dict(incoming, customer_name=target)
            return status(key, local_row, effective, record_columns), local_row, False
    if local_row is None and key == "quotes" and not incoming.get("quote_no"):
        match = quote_match_key(incoming)
        candidates = [row for row in local_rows if not row["quote_no"] and quote_match_key(dict(row)) == match]
        candidate = candidates[0] if len(candidates) == 1 else None
    if material_matches is not None:
        incoming_id = str(incoming[identity])
        candidate = material_matches.by_incoming_id.get(incoming_id)
        prior = local_row or candidate
        incoming["material_grade"] = material_grade_for_code(incoming["code"])
        incoming["net_weight"] = validated_net_weight(
            incoming, incoming.get("net_weight", prior["net_weight"] if prior is not None else None)
        )
        if incoming_id in material_matches.protected:
            return "conflict", candidate, False
        # A legacy ID adoption can retain newer local timestamps without creating a fieldless conflict.
        if (local_row is not None and str(incoming.get("updated_at") or "") <= str(local_row["updated_at"] or "")
                and equivalent_without_sync(key, local_row, incoming, record_columns)):
            return "unchanged", local_row, False
    if local_row is not None:
        return status(key, local_row, incoming, record_columns), local_row, False
    if candidate is None:
        return "new", None, False
    if equivalent_without_sync(key, candidate, incoming, record_columns):
        return "updated", candidate, True
    return "conflict", candidate, False


def preview_label(key: str, incoming: dict[str, object]) -> str:
    if key == "customers":
        return str(incoming.get("name") or "—")
    if key == "materials":
        fields = ("model", "code", "category", "car", "part", "spec_text")
        return " · ".join(str(incoming.get(field) or "—") for field in fields)
    if key == "quotes":
        fields = ("customer_name", "bld_no", "customer_product_code", "quote_date")
        label = " · ".join(str(incoming.get(field) or "—") for field in fields)
        return f"{incoming['quote_no']} · {label}" if incoming.get("quote_no") else label
    return str(incoming.get(DATASETS[key][1]) or "—")


def display_value(value: object) -> str:
    return "—" if value is None or value == "" else str(value)


def comparison_fields(
    key: str,
    local: sqlite3.Row,
    incoming: dict[str, object],
    record_columns: list[str],
) -> list[dict[str, str]]:
    return [
        {
            "label": FIELD_LABELS.get(column, column),
            "before": display_value(local[column]),
            "after": display_value(incoming.get(column)),
        }
        for column in record_columns
        if column not in COMPARISON_EXCLUDED_COLUMNS | LOCAL_MEDIA_COLUMNS.get(key, set())
        and local[column] != incoming.get(column)
    ]


def all_comparison_fields(
    key: str,
    local: sqlite3.Row,
    incoming: dict[str, object],
    record_columns: list[str],
) -> list[dict[str, str | bool]]:
    return [
        {
            "label": FIELD_LABELS.get(column, column),
            "before": display_value(local[column]),
            "after": display_value(incoming.get(column)),
            "changed": local[column] != incoming.get(column),
        }
        for column in record_columns
        if column not in COMPARISON_EXCLUDED_COLUMNS | LOCAL_MEDIA_COLUMNS.get(key, set())
    ]


def normalized_incoming(key: str, incoming: object) -> dict[str, object]:
    if not isinstance(incoming, dict):
        raise ValueError(f"{DATASETS[key][2]}包含无效记录。")
    normalized = dict(incoming)
    if key == "products":
        normalized["series"] = canonicalize_brands(normalized.get("series"))
    return normalized


def syncable_incoming_rows(
    key: str,
    incoming_rows: list[dict[str, object]],
    *,
    include_inactive: bool = False,
) -> tuple[list[dict[str, object]], int]:
    """Exclude disabled products from cross-device business synchronization."""

    if key != "products" or include_inactive:
        return incoming_rows, 0
    syncable = [row for row in incoming_rows if row.get("active") not in (0, False, "0")]
    return syncable, len(incoming_rows) - len(syncable)


def media_summary(manifest: dict[str, object]) -> dict[str, object]:
    media = manifest.get("media", {})
    if not isinstance(media, dict):
        media = {}
    files = media.get("files", {})
    if not isinstance(files, dict):
        files = {}
    normalized_files: dict[str, int] = {}
    for key in MEDIA_DIRECTORIES:
        value = files.get(key, 0)
        normalized_files[key] = value if type(value) is int and value >= 0 else 0
    return {
        "drawings": media.get("drawings") is True,
        "product_images": media.get("product_images") is True,
        "material_drawings": media.get("material_drawings") is True,
        "files": normalized_files,
    }
