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


def approve(record: dict, migration: dict, evidence: object) -> None:
    """Run the same checks in the write transaction and on the exact release revision in a package."""
    from .cost_basis import manufacturing_fraction

    _check_rows(record, migration)
    if not isinstance(evidence, dict) or set(evidence) != {"basis", "rows", "net", "scrap_credit"}:
        raise CostingValidationError("请按项填写迁入资料的核准依据。", "migration_review")
    _require(_reason(evidence["basis"], 6), "请具体填写整单核对依据，至少 6 个字。")
    explanations = evidence["rows"]
    required = {line["id"] for line in migration["lines"] if line["issues"]}
    _require(isinstance(explanations, dict) and set(explanations) == required,
             "每条存在疑点的原始明细都需要填写处理依据。")
    _require(record["status"] == "ready" and record["minimum_tax_price"] is not None
             and record["scrap_complete"] and manufacturing_fraction(record) is not None,
             "请先补齐本体、类别、必要金额和取重依据，处理待核备注。")
    for i, (row, line) in enumerate(zip(record["items"], migration["lines"], strict=True), 1):
        if line["issues"]:
            _require(_reason(explanations[row["id"]], 4), f"请具体填写第 {i} 行的处理依据，至少 4 个字。")
        if len(line["codes"]) > 1:
            _require(row.get("product_code") in line["codes"],
                     f"第 {i} 行有两个原编码，请核实并保留业务编码，说明另一项的去向。")
        elif line["codes"]:
            _require(bool(set(line["codes"]) & {row.get("product_code"), row["spec"]}),
                     f"第 {i} 行需将核实的原编码填入编码或规格，并说明处理依据。")
        if line["check_weight"]:
            _require(row.get("weight_source") and row.get("scrap_expected") and not row.get("scrap_issue"),
                     f"第 {i} 行需按正确编码重新取重，核对下料和净重。")
        if line["missing"]:
            _require(row["mode"] == line["original"]["mode"] and all(row.get(k) is not None for k in line["missing"]),
                     f"第 {i} 行须补齐原计价方式所需金额或数量。")
    if migration["check_credit"]:
        _require(record["scrap_credit_override"] is not None,
                 "原抵减缺失或存在差异，请按实际依据填写手动抵减额，确认为零时填 0。")
    for key, field in (("net", "net_cost"), ("scrap_credit", "scrap_credit")):
        _require(_matches(evidence[key], read_amount(record, field)), "核对金额与复算结果不一致，请核对抵减和整单净成本。")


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
            approve(record, previous["migration"], record.get("migration_review"))
    else:
        _require("migration" not in record and "migration_review" not in record)
