"""Read-only tax-inclusive reference prices for alternative customer supply scopes."""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, localcontext

from .cost_basis import scope_credit
from .domain import COST_KIND_LABELS, scope_subtotal, with_pricing
from .line_categories import COMPONENTS, CategoryCatalog, group_of, role_of
from .stamping_identity import stamping_price_issue
from .values import MAX_VALUE, CostingValidationError, decimal_text


OPTIONS = {"ecoat": "本体表面处理（电泳等）", "inner": "内包装", "outer": "外包装", "freight": "运费"}
STAGES = {"finished": "整件", "weld": "焊接件", "without_ball": "整件（不带球头）", "without_bushing": "整件（不带衬套）"}
_OMITTED_COMPONENT = {"without_ball": "球头组件", "without_bushing": "衬套组件"}


@dataclass(frozen=True)
class Scope:
    stage: str = "finished"
    ecoat: bool = True
    inner: bool = True
    outer: bool = True
    freight: bool = True

    @classmethod
    def from_query(cls, query: dict[str, list[str]]) -> Scope:
        if not query:
            return cls()
        if (set(query) - {"stage", *OPTIONS} or any(len(values) != 1 for values in query.values())
                or "stage" not in query or query["stage"][0] not in STAGES):
            raise CostingValidationError("请选择有效的供货阶段及报价选项。")
        flags = {key: query.get(key, ["0"])[0] for key in OPTIONS}
        if any(value not in ("0", "1") for value in flags.values()):
            raise CostingValidationError("报价选项仅支持勾选或取消。")
        return cls(stage=query["stage"][0], **{key: value == "1" for key, value in flags.items()})


def _problem_rows(prefix: str, rows: list[dict]) -> str:
    details = "、".join(f"第{row['index']}行「{row['name']}」" for row in rows[:4])
    return f"{prefix}：{details}" + (f"等 {len(rows)} 行" if len(rows) > 4 else "")


def _selection(scope: Scope, rows: list[dict], chosen: set[str], *, component: bool) -> tuple[list[dict], str]:
    roles = {row["role"] for row in rows}
    invalid = [row for row in rows if not row["role"]]
    if invalid:
        return [], _problem_rows("请核对成本类别", invalid)
    omitted = _OMITTED_COMPONENT.get(scope.stage)
    if omitted and not any(row["category"] == omitted for row in rows):
        return [], f"缺少可识别的{omitted}明细，请核对成本类别。"
    missing = [] if component else [label for key, label in OPTIONS.items() if key in chosen and key not in roles]
    if scope.stage != "finished" and "weld" not in roles:
        missing.insert(0, "焊接本体")
    if missing:
        return [], "请确认所选范围的费用：" + "、".join(missing) + "缺少可识别的明细。"
    keep = {"weld", *chosen}
    if scope.stage != "weld":
        keep.add("assembly")
    if not roles.intersection(keep - set(OPTIONS)):
        return [], "缺少可识别的产品本体明细。"
    if scope.inner or scope.outer:
        keep.add("packing_shared")
    return [row for row in rows if row["role"] in keep and row["category"] != omitted], ""


def _price(record, scope, rows, *, details):
    chosen = {key for key in OPTIONS if getattr(scope, key)}
    component = record["kind"] in COMPONENTS
    shown = set(OPTIONS)
    if component:
        # Omitted fees are allowed. Never claim an unlisted service is included.
        roles = {row["role"] for row in rows}
        shown &= roles
        if "packing_shared" in roles:
            shown.update(("inner", "outer"))
    captions = [("含" if key in chosen else "不含") + name for key, name in OPTIONS.items() if key in shown]
    label = STAGES[scope.stage] + (" · " + "、".join(captions) if captions else "")
    selected, problem = _selection(scope, rows, chosen, component=component)
    detail = {"label": label, "minimum_tax_price": None, "net_cost": None,
              "scrap_credit": None, "included_lines": [], "problem": problem}
    if details:
        detail["included_lines"] = [
            {key: row[key] for key in ("index", "name", "line_total", "role_label")} for row in selected
        ]
    if problem:
        return detail
    if not selected:
        return {**detail, "problem": "该口径没有可计价的成本明细。"}
    missing = [row for row in selected if row["line_total"] in (None, "")]
    if missing:
        return {**detail, "problem": _problem_rows("请补齐计入项目的金额", missing)}
    indices = {row["index"] for row in selected}
    removed = [row for row in rows if row["index"] not in indices]
    with localcontext() as context:
        context.prec = 110
        applied = Decimal(record.get("scrap_credit") or "0")
        disputed = [row for row in selected if stamping_price_issue(row["item"])]
        if disputed:
            return {**detail, "problem": _problem_rows("请先核对材料来源", disputed)}
        credit = scope_credit(record, [row["item"] for row in selected], [row["item"] for row in removed])
        if credit is None:
            return {**detail, "problem": "整单废料抵减无法分摊，请先核对冲压件取重及实际抵减。"}
        # A change of stage alone does not remove value. Check the actual credit
        # as well as every omitted amount, since a free stamping may still yield scrap.
        unchanged = credit == applied and all(
            row["line_total"] not in (None, "") and Decimal(row["line_total"]) == 0 for row in removed
        )
        if unchanged:
            minimum = record.get("minimum_tax_price")
            return {**detail, "net_cost": record.get("net_cost"), "scrap_credit": record.get("scrap_credit") or "0",
                    "minimum_tax_price": minimum, "problem": "" if minimum is not None else "请核对当前成本单的最低含税售价。"}
        net = scope_subtotal(row["item"] for row in selected) - credit
        if net < 0 or net > MAX_VALUE * 2:
            return {**detail, "problem": "所选明细抵减后成本超出核算范围，请核对。"}
        net_value = decimal_text(net)
        minimum = with_pricing({"net_cost": net_value})["minimum_tax_price"]
        return {**detail, "net_cost": net_value, "scrap_credit": decimal_text(credit), "minimum_tax_price": minimum}


def scope_quote(record: dict, scope: Scope, *, details: bool, catalog: CategoryCatalog | None = None) -> dict:
    if scope.stage != "finished" and record["kind"] != "arm":
        kind = COST_KIND_LABELS[record["kind"]]
        return {"label": STAGES[scope.stage], "minimum_tax_price": None, "problem": f"不适用：此型号为{kind}。"}
    rows = []
    for index, item in enumerate(record["items"], start=1):
        role_label = catalog.display_name(item) if catalog else item["category"]
        rows.append({"index": index, "item": item, "role": role_of(item), "role_label": role_label,
                     "category": group_of(item), "name": item.get("name") or "未命名项目",
                     "line_total": item.get("line_total")})
    quote = _price(record, scope, rows, details=details)
    if not details:
        quote = {**{key: quote[key] for key in ("label", "minimum_tax_price")},
                 "problem": "当前组合待成本维护人员核对。" if quote["problem"] else ""}
    return quote
