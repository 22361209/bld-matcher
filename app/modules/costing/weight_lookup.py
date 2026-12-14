"""Resolve cost weights against the stamping material catalog at selection time."""
from __future__ import annotations

from itsdangerous import BadData, URLSafeSerializer

from .domain import CostingConflict, CostingValidationError, text
from .values import number


class CostWeightLookup:
    def __init__(self, secret: str | bytes, *, materials=None):
        self.signer = URLSafeSerializer(secret, salt="costing-weight-choice-v1")
        self.materials = materials
        self.available = materials is not None

    def _matches(self, code: str) -> list[dict]:
        if self.materials is None:
            return []
        return [{
            "kind": "stamping", "product_code": item["code"], "name": item["name"],
            "model": item["model"], "spec": item["spec"], "source_id": item["sync_id"],
            "pieces": item["pieces"], "gross_weight": item["gross_weight"],
            "net_weight": item["net_weight"], "scrap_weight": item["scrap_weight"],
        } for item in self.materials.costing_candidates(code)]

    def candidates(self, code: object, kind: str = "") -> list[dict]:
        code = text(code, "product_code")
        if kind not in ("", "stamping"):
            raise CostingValidationError("仅可引用冲压件重量。", "kind")
        if not code:
            raise CostingValidationError("请输入产品编码。", "product_code")
        return [{**row, "token": self.signer.dumps(["catalog", row])} for row in self._matches(code)]

    def copy_token(self, snapshot: dict, *, item: dict | None = None) -> str:
        # Copies retain the figures of the source sheet even if the catalog has since changed.
        if snapshot.get("kind") != "stamping":
            raise CostingValidationError("仅可引用冲压件重量。", "weight_source")
        context = {}
        if item is not None:
            if item.get("mode") == "estimate":
                context["estimate"] = True
            if not item.get("product_code"):
                # A price-only selection on an uncoded item cannot confer a weight.
                context["uncoded"] = True
        return self.signer.dumps(["copy", snapshot, context])

    def apply(self, items: list) -> None:
        cached: dict[str, list[dict]] = {}
        for row in items:
            if not isinstance(row, dict):
                continue
            if "grade_choice" in row and row["grade_choice"] is None:
                row["grade_source"] = None
            manual = "weight_choice" in row and row["weight_choice"] in (None, "")
            if manual and row.get("mode") == "estimate":
                row["estimate_weight"] = None
            price_only = bool(row.get("grade_choice")) and row.get("mode") in ("weight", "estimate")
            if price_only:
                if row.get("weight_choice"):
                    raise CostingValidationError("请重新核对冲压材料的重量和单价来源。", "product_code")
                row.pop("weight_choice", None)
                row["weight_source"] = None
                choice = row.pop("grade_choice")
            elif "weight_choice" in row:
                choice = row.pop("weight_choice")
            else:
                continue
            if choice is None or choice == "":
                row["weight_source"] = None
                continue
            if not isinstance(choice, str) or len(choice) > 8192:
                raise CostingValidationError("重量来源无效，请重新按编码取重。", "product_code")
            try:
                origin, source, *extra = self.signer.loads(choice)
            except BadData as exc:
                raise CostingValidationError("重量来源无效，请重新按编码取重。", "product_code") from exc
            code = text(row.get("product_code"), "product_code")
            if source.get("kind") != "stamping":
                raise CostingValidationError("仅可引用冲压件重量。", "weight_choice")
            context = extra[0] if extra else {}
            if set(source) == {"kind", "product_code", "source_id"} and not price_only:
                raise CostingValidationError("冲压材料单价来源不能作为取重资料。", "weight_choice")
            matches = source["product_code"].casefold() == code.casefold()
            if context.get("uncoded"):
                matches = origin == "copy" and price_only and not code
            if not matches or (not price_only and row.get("mode") != "weight"):
                raise CostingValidationError("已选重量与当前编码或计价方式不符，请重新取重。", "product_code")
            if origin == "copy" and context.get("estimate") and row.get("mode") == "weight":
                row["_restoring_estimate"] = True
                if not price_only and number(row.get("weight"), "weight") != number(source["gross_weight"], "weight"):
                    raise CostingValidationError("重量已修改，请确认手填重量或重新取重。", "weight")
            if origin == "catalog":
                key = code.casefold()
                if key not in cached:
                    cached[key] = self._matches(code)
                if price_only:
                    matched = any(item["source_id"] == source["source_id"] for item in cached[key])
                else:
                    matched = source in cached[key]
                if not matched:
                    raise CostingConflict("冲压材料资料已变化，请重新按编码取重。")
                if row.get("auto_grade_price"):
                    # Transient only. A copy token retains the original saved price.
                    row["_selected_grade_rate"] = True
            if price_only:
                row["grade_source"] = {k: source[k] for k in ("kind", "source_id", "product_code")}
                # A freshly selected part can be parked before its first save.
                # park_inputs checks the weight as well as the code before reusing it.
                if row["mode"] == "estimate" and "gross_weight" in source and not manual:
                    row["estimate_weight"] = source
            else:
                row["weight_source"] = source
