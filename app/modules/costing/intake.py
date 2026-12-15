"""One-way conversion of the privately authorized first batch, never an editor workflow."""
from __future__ import annotations

import hashlib
import json

from .line_categories import role_of
from .migration_identity import MigrationIdentity, load_identity
from .pricing_completeness import purchased_weld_only
from .values import CostingValidationError, number


def _require(condition, message="迁入首版与原始资料不一致。"):
    if not condition:
        raise CostingValidationError(message, "intake")


def fingerprint(record: dict) -> bytes:
    content = json.dumps(record, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(content.encode()).digest()


def verify_batch(digests: list[bytes]) -> MigrationIdentity | None:
    identity = load_identity()
    if digests:
        if identity is None:
            raise CostingValidationError("成本迁入尚未配置私有校验清单。", "intake")
        _require(len(digests) == len(identity.reserved)
                 and hashlib.sha256(b"".join(sorted(digests))).hexdigest() == identity.baseline_seal,
                 "迁入首版批次不完整或依据已改变，请使用核对过的完整文件。")
    return identity


def check_revision(previous: dict | None, record: dict, identity: MigrationIdentity | None) -> None:
    if previous is None:
        reserved = (identity is not None
                    and hashlib.sha256(bytes.fromhex(record["id"])).hexdigest() in identity.reserved)
        _require(reserved == (record["source"] == "migrated") == ("intake" in record),
                 "迁入单据编号与来源不一致，不能替换为其他首版。")
    else:
        _require("intake" not in record)
        _require(not previous.get("credit_required") or record.get("credit_required")
                 or purchased_weld_only(record["items"]),
                 "成本修订缺失实际抵减要求。")


def _changed(old, new):
    # Retain only the original values changed by normalization. The private
    # manifest authenticates the whole input, including its old derived totals.
    return {key: value for key, value in old.items()
            if key not in new or value != new[key] or key.endswith("_fraction")}


def original_input(record):
    """Recover the exact sealed input for export verification without retaining two ledgers."""
    try:
        proof = record["intake"]
        header = {k: v for k, v in record.items()
                  if k not in {"intake", "credit_required", "items"} and not k.endswith("_fraction")}
        items = [{**row, **proof["lines"].get(row["id"], {})} for row in record["items"]]
        return {**header, **proof["header"], "items": items}
    except (TypeError, KeyError, AttributeError) as exc:
        raise CostingValidationError("接入首版依据无效。") from exc


def _line(row, evidence):
    _require(row["id"] == evidence["id"])
    item = dict(row)
    codes = evidence["codes"]
    if codes:
        # A free-form reference is not necessarily a product code. Never turn
        # it into a price or weight binding, or select between two candidates.
        field = "review_note" if len(codes) > 1 else "remark"
        label = "请核对两个原编码" if len(codes) > 1 else "原辅助编码"
        item[field] = "；".join(filter(None, (item.get(field), label + " " + " / ".join(codes))))
    if evidence["check_weight"]:
        _require(item["mode"] == "weight")
        item["scrap_expected"] = True
    return item


def adopt(source: dict, calculate_snapshot) -> dict:
    """Build an ordinary first version. Only the original package carries old review fields."""
    try:
        info = source["migration"]
        original = info["original"]
        _require(source["version"] == 1 and source["source"] == "migrated"
                 and "approved_cost" not in source and "migration_review" not in source and "intake" not in source
                 and all(source[k] == original[k] for k in ("id", "kind", "code")))
        items = [_line(row, evidence) for row, evidence in zip(source["items"], info["lines"], strict=True)]
        data = {**source, "items": items}
        if info["check_credit"] and source["scrap_credit_override"] is None:
            actual = number(original.get("scrap_credit"), "scrap_credit_override")
            if actual is not None:
                data["scrap_credit_override"] = actual
            elif (original.get("theoretical_scrap") is not None or original.get("source_info", {}).get("scrap_reference_rows")
                  or any(i.get("scrap_expected") or (i["mode"] == "weight" and role_of(i) == "weld"
                                                     and i.get("material_attribute") == "自制") for i in items)):
                data["credit_required"] = True
        result = calculate_snapshot(data)
        differences = {row["id"]: delta for row, current in zip(source["items"], result["items"], strict=True)
                       if (delta := _changed(row, current))}
        header = _changed({k: v for k, v in source.items() if k != "items"}, result)
        result["intake"] = {"header": header, "lines": differences}
        _require(fingerprint(source) == fingerprint(original_input(result)))
        return result
    except CostingValidationError:
        raise
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        raise CostingValidationError("请使用核对过的完整接入资料。") from exc
