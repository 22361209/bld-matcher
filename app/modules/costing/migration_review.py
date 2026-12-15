"""Protected first revisions. Old formats are never parsed by the application."""
from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from fractions import Fraction

from .migration_identity import MigrationIdentity, load_identity
from .values import CostingValidationError, read_amount, text


HOLD = "迁入资料待核，核准前不能报价或引用制造成本"


def is_pending(record: Mapping | None) -> bool:
    migration = (record or {}).get("migration")
    return isinstance(migration, dict) and migration.get("pending") is True


def _require(condition, message="迁入记录与原始依据不一致。"):
    if not condition:
        raise CostingValidationError(message, "migration_review")


def fingerprint(record: dict) -> bytes:
    content = json.dumps(record, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(content.encode()).digest()


def verify_batch(digests: list[bytes]) -> MigrationIdentity | None:
    # The upload's own checksum cannot vouch for its original inputs or hold state.
    identity = load_identity()
    if digests:
        if identity is None:
            raise CostingValidationError("成本迁入尚未配置私有校验清单。", "migration_review")
        _require(len(digests) == len(identity.reserved)
                 and hashlib.sha256(b"".join(sorted(digests))).hexdigest() == identity.baseline_seal,
                 "迁入首版批次不完整或依据已改变，请使用核对过的完整文件。")
    return identity


def _check_rows(record, migration):
    source = migration["original"]
    _require(record["code"] == source["code"] and record["kind"] == source["kind"],
             "核准前不能更改迁入型号或类型。")
    _require([row["id"] for row in record["items"]] == [row["id"] for row in migration["lines"]],
             "请保留每一条迁入明细的原编号和顺序，不能替换、增删或重排。")


def attach(record: dict, migration: dict) -> dict:
    """Apply the immutable review state after calculation, including historical replay."""
    if not isinstance(migration, dict) or type(migration.get("pending")) is not bool:
        raise CostingValidationError("迁入资料缺少核对状态。")
    origin, lines = migration.get("original"), migration.get("lines")
    _require(isinstance(origin, dict) and {"id", "code", "kind"} <= origin.keys()
             and isinstance(lines, list) and all(isinstance(line, dict) and "id" in line for line in lines)
             and type(migration.get("check_credit")) is bool)
    _check_rows(record, migration)
    record["migration"] = migration
    if migration["pending"]:
        record.update(status="draft", minimum_tax_price=None, suggested_tax_price=None)
        record["issues"].append(HOLD)
        if migration["check_credit"] and record["scrap_credit_override"] is None:
            # Missing/disputed credit is not a confirmed zero. Keep the original for comparison.
            record.update(scrap_credit=None, net_cost=None, scrap_complete=False)
            for key in ("scrap_credit_fraction", "net_cost_fraction"):
                record.pop(key, None)
    return record


def _matches(value, actual: Fraction) -> bool:
    if not isinstance(value, str):
        return False
    raw = value.strip()
    if re.fullmatch(r"[0-9]{1,4000}/[1-9][0-9]{0,3999}", raw):
        return Fraction(raw) == actual
    # A product of two valid decimal inputs can have more than 18 places.
    # Evidence never sets a price. Compare it with the unrounded result.
    return bool(re.fullmatch(r"[0-9]{1,13}(?:\.[0-9]{1,100})?", raw)) and Fraction(raw) == actual


def _reason(value, size):
    note = text(value, "migration_review", 1000)
    return len(set(re.findall(r"[\w]", note))) >= 3 and len("".join(note.split())) >= size


def _validate_inputs(record: dict, migration: dict) -> None:
    """Use the same business conditions for a live confirmation and its replay."""
    from .cost_basis import manufacturing_fraction

    _check_rows(record, migration)
    if migration["check_credit"]:
        _require(record["scrap_credit_override"] is not None,
                 "请在成本汇总中填写实际抵减额，确认为零时填 0。")
    for i, (row, line) in enumerate(zip(record["items"], migration["lines"], strict=True), 1):
        if len(line["codes"]) > 1:
            _require(row.get("product_code") in line["codes"],
                     f"第 {i} 行有两个原编码，请核实并保留业务编码。")
        elif line["codes"]:
            _require(bool(set(line["codes"]) & {row.get("product_code"), row["spec"]}),
                     f"第 {i} 行需将核实的原编码填入编码或规格。")
        if line["check_weight"]:
            _require(row.get("weight_source") and row.get("scrap_expected") and not row.get("scrap_issue"),
                     f"第 {i} 行需按正确编码重新取重，核对下料和净重。")
        if line["missing"]:
            _require(row["mode"] == line["original"]["mode"] and all(row.get(k) is not None for k in line["missing"]),
                     f"第 {i} 行须补齐原计价方式所需金额或数量。")
        _require(not row.get("review_note"), f"请先核对第 {i} 行的待核备注。")
    _require(record["status"] == "ready" and record["minimum_tax_price"] is not None
             and record["scrap_complete"] and manufacturing_fraction(record) is not None,
             "请先补齐本体、类别、必要金额和取重依据。")


def _confirmation(record: dict, previous: dict) -> dict:
    # Bind the confirmation to the actual rows and their source snapshots. The
    # same net amount can result from two different sets of manufacturing lines.
    inputs = {k: record[k] for k in ("items", "source_info", "scrap_unit_price", "scrap_credit_override")}
    inputs.update(record_id=previous["id"], previous_version=previous["version"])
    return {
        "confirmed": True,
        "rows": [line["id"] for line in previous["migration"]["lines"] if line["issues"]],
        "inputs": fingerprint(inputs).hex(),
        "net": record.get("net_cost_fraction") or record["net_cost"],
        "scrap_credit": record.get("scrap_credit_fraction") or record["scrap_credit"],
    }


def approve(record: dict, previous: dict, request: object) -> dict:
    _require(isinstance(request, dict) and set(request) == {"confirmed"} and request["confirmed"] is True,
             "请刷新页面后使用「确认并保存」，核对金额由系统复算。")
    _validate_inputs(record, previous["migration"])
    return _confirmation(record, previous)


def _check_approval(previous: dict, record: dict) -> None:
    migration = previous["migration"]
    _validate_inputs(record, migration)
    evidence = record.get("migration_review")
    if not isinstance(evidence, dict):
        raise CostingValidationError("缺少核准记录。", "migration_review")
    if "confirmed" in evidence:
        _require(evidence["confirmed"] is True and evidence == _confirmation(record, previous),
                 "核准记录与实际明细、来源或复算金额不一致。")
        return

    # Only historical revisions can use the original written reconciliation.
    _require(set(evidence) == {"basis", "rows", "net", "scrap_credit"} and _reason(evidence["basis"], 6))
    explanations = evidence["rows"]
    required = {line["id"] for line in migration["lines"] if line["issues"]}
    _require(isinstance(explanations, dict) and set(explanations) == required
             and all(_reason(note, 4) for note in explanations.values()), "历史核准依据不完整。")
    for key, field in (("net", "net_cost"), ("scrap_credit", "scrap_credit")):
        _require(_matches(evidence[key], read_amount(record, field)), "历史核对金额与复算结果不一致。")


def check_revision(previous: dict | None, record: dict, identity: MigrationIdentity | None) -> None:
    """Only a verified transition may end a hold. Later versions follow ordinary rules."""
    if previous is None:
        _require("migration_review" not in record)
        reserved = (identity is not None
                    and hashlib.sha256(bytes.fromhex(record["id"])).hexdigest() in identity.reserved)
        _require(reserved == (record["source"] == "migrated"), "迁入单据编号与来源不一致，不能替换为其他首版。")
        _require(("migration" in record) == (record["source"] == "migrated"))
        if "migration" in record:
            _require(record["source"] == "migrated" and record["migration"]["original"]["id"] == record["id"])
        return
    if is_pending(previous):
        _require(record.get("suggested_tax_price_override") == previous.get("suggested_tax_price_override"))
        if is_pending(record):
            _require("migration_review" not in record and fingerprint(previous["migration"]) == fingerprint(record["migration"]))
        else:
            _require("migration" not in record, "待核状态不能直接切换。")
            _check_approval(previous, record)
    else:
        _require("migration" not in record and "migration_review" not in record)
