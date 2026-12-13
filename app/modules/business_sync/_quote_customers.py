"""Resolve quote owners from package customer rows and date-scoped identity links."""
from __future__ import annotations

import sqlite3


def customer_name_key(value: object) -> str:
    return " ".join(str(value or "").split()).casefold()


def quote_customer_ids(connection: sqlite3.Connection, quotes: list[dict[str, object]]) -> dict[str, str]:
    if not quotes:
        return {}
    customers = {row["id"]: row for row in connection.execute("SELECT id, name, sync_id FROM customers")}
    by_name: dict[str, list[sqlite3.Row]] = {}
    for row in customers.values():
        by_name.setdefault(customer_name_key(row["name"]), []).append(row)
    result: dict[str, str] = {}
    for quote in quotes:
        key = customer_name_key(quote["customer_name"])
        matches = by_name.get(key, [])
        if quote.get("customer_id") not in (None, ""):
            owner = customers.get(quote["customer_id"])
            if owner is None or customer_name_key(owner["name"]) != key:
                raise ValueError(f"报价客户「{quote['customer_name']}」与关联客户不符，请核对后重新导出。")
        elif not matches:
            continue  # Legacy quotes can predate the creation of customer records.
        if len(matches) != 1 or not matches[0]["sync_id"]:
            raise ValueError(f"报价客户「{quote['customer_name']}」无法唯一确定，请先核对客户资料。")
        result[key] = matches[0]["sync_id"]
    return result


def validate_quote_customer_ids(links: object, payload: dict) -> None:
    if not isinstance(links, dict) or not {"quotes", "customers"}.issubset(payload):
        raise ValueError("报价客户标识仅适用于同时包含客户与报价的日期包。")
    names = {customer_name_key(row.get("customer_name")) for row in payload["quotes"]}
    identities = {customer_name_key(row.get("name")): row.get("sync_id") for row in payload["customers"]}
    by_id = {str(identity): key for key, identity in identities.items()}
    for name, identity in links.items():
        if (not name or name not in names or not isinstance(identity, str) or not identity.strip()
                or identity != identity.strip() or identities.get(name, identity) != identity
                or by_id.setdefault(identity, name) != name):
            raise ValueError("日期包中的报价客户标识无效或与客户资料不符，请重新导出。")


def customer_name_matches(
    connection: sqlite3.Connection, payload: dict, links: dict[str, str],
) -> tuple[dict[str, str], dict[str, str]]:
    """Return blocked customer renames and the existing names of matching quote owners.

    A free incoming name can be adopted on the customer row. Until it is adopted,
    quotes for that identity still belong to the customer under its local name.
    """
    if not payload.get("customers") and not links:
        return {}, {}
    local = dict(connection.execute("SELECT sync_id, name FROM customers"))
    by_name = {customer_name_key(name): identifier for identifier, name in local.items()}
    blocked = {}
    identities = dict(links)
    for customer in payload.get("customers", []):
        if not customer.get("name") or not customer.get("sync_id"):
            raise ValueError("数据包中的客户缺少名称或同步标识。")
        key, identity = customer_name_key(customer["name"]), customer["sync_id"]
        identities[key] = identity
        if key in by_name and by_name[key] != identity:
            if identity not in local:
                raise ValueError(f"包内客户「{customer['name']}」与本机同名客户标识不同，请先核对客户资料。")
            blocked[key] = local[identity]
    owners = {}
    for key, identity in identities.items():
        if identity in local and customer_name_key(local[identity]) != key:
            owners[key] = local[identity]
        elif key in by_name and by_name[key] != identity:
            raise ValueError(f"报价客户「{key}」与本机同名客户标识不同，请先同步客户资料。")
    return blocked, owners
