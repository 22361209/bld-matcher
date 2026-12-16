"""Explicit repricing. Recheck the same saved or in-batch revisions under the write lock."""
from __future__ import annotations

from graphlib import CycleError, TopologicalSorter
import hashlib
import json
from typing import NamedTuple

from . import local_cutover
from .stamping_identity import stamping_price_issue
from .cost_basis import manufacturing_cost
from .component_prices import retain_projections
from .domain import CostingNotFound, calculate_cost, displayed_cost
from .price_sources import PriceSources, dependencies
from .service import CostingService, _inherit_identity, _timestamp
from .values import CostingConflict, CostingValidationError, decimal_text, number, text


class _ResolvedPrice(NamedTuple):
    price: str
    source: str
    identity: dict
    master: str | None
    ratio: str | None
    component_price: dict | None


def _reprice(before, changes, resolved):
    if not changes:
        return before
    rows = []
    for row in before["items"]:
        edit = changes.get(row["id"])
        if edit:
            row = {**row, "unit_price": edit["price"]}
            row.pop("unit_price_fraction", None)
            if resolved[row["id"]].ratio is not None:
                row["unit_price_fraction"] = resolved[row["id"]].ratio
            if edit["kind"] == "component":
                row["source_info"] = {**row["source_info"], "component_price": resolved[row["id"]].component_price}
            if edit["kind"] == "stamping":
                row["auto_grade_price"] = True
                if not row.get("weight_source") and not row.get("grade_source"):
                    # Confirmation binds the material identity even for a manual weight.
                    row["grade_source"] = resolved[row["id"]].identity
            if "attribute" in edit:
                row["material_attribute"] = edit["attribute"]
        rows.append(row)
    evaluated = calculate_cost({**before, "items": rows}, preview=True, use_saved_carton_basis=True)
    for i, (row, updated) in enumerate(zip(rows, evaluated["items"], strict=True), 1):
        if row["id"] in changes:
            if updated["line_total"] is None:
                raise CostingValidationError(f"第 {i} 行缺少用量或重量，无法重算。")
        else:
            old, new = row.get("line_total"), updated.get("line_total")
            if (old != new or row.get("line_total_fraction") != updated.get("line_total_fraction")):
                raise CostingValidationError(f"第 {i} 行未参与更新，复算会改变历史金额，请先核对。")
    if (evaluated.get("scrap_credit") != before.get("scrap_credit")
            or evaluated.get("scrap_credit_fraction") != before.get("scrap_credit_fraction")):
        raise CostingValidationError("复算会改变原废料抵减额，请先核对。")
    # Optional derived fields (e.g. credit_required) can disappear during calculation.
    _inherit_identity(evaluated, before)
    retain_projections(evaluated)
    return evaluated


def _detail(before, after, edits):
    old, new = displayed_cost(before), displayed_cost(after)
    return {"id": old["id"], "code": old["code"], "rows": list(edits.values()),
            "old_cost": old["net_cost"], "new_cost": new["net_cost"],
            "old_total": old["calculated_cost"], "new_total": new["calculated_cost"],
            "old_manufacturing": manufacturing_cost(old), "new_manufacturing": manufacturing_cost(new),
            "old_sale": old["suggested_tax_price"], "new_sale": new["suggested_tax_price"],
            "manual_sale": old.get("suggested_tax_price_override") is not None}


class _Plan:
    def __init__(self, repo, record_id, version):
        self.sources = PriceSources(repo)
        self.record_id = record_id
        if record_id is not None:
            sheet = repo.get(record_id)
            if sheet is None:
                raise CostingNotFound()
            if type(version) is not int or sheet["version"] != version:
                raise CostingConflict("成本单版本已变化，请重新打开核对。")
            self.sheets = {record_id: sheet}
        else:
            if version is not None:
                raise CostingValidationError("更新范围无效。")
            self.sheets = {r["id"]: r for r in repo.list(q="", kind="", status="", sort="code", limit=-1, offset=0)}
        self.checked = {key: sheet["version"] for key, sheet in self.sheets.items()}
        self.prepared = {}
        self.resolved = {}
        self.updates = []
        self.prices = {}
        self.blocked = []
        self.details = []
        self.reviews = []
        self.estimates = 0

    def _lookup(self, sheet, row, pos):
        src = row.get("cost_source")
        mode = text(row.get("mode", "fixed"), "mode")
        if issue := stamping_price_issue(row):
            raise CostingValidationError(issue)
        if mode == "estimate":
            self.estimates += 1
            return None
        if src:
            component = None
            if src["kind"] == "component" and self.record_id is None:
                # A batch can consume only a child that has passed this same plan.
                # A detail lookup instead lets resolve() read the saved direct child.
                component = self.prepared.get(src["id"])
                if component is None:
                    raise CostingValidationError(f"组件 {src['code']} 未找到或未通过更新核对。")
            cache_key = tuple(sorted(src.items()))
            if cache_key not in self.prices:
                self.prices[cache_key] = self.sources.resolve(src, component=component)
            candidate = self.prices[cache_key]
            if not candidate["unit_price"]:
                raise CostingValidationError(f"{src['code']} 缺少有效单价或无法拆分制造成本。")
            return (candidate["unit_price"], src["code"], src, candidate["material_attribute"], None,
                    candidate.get("unit_price_fraction"), candidate.get("component_price"))
        if mode == "weight":
            material, reason = self.sources.stamps.lookup(row)
            if material and not all(text(material[key], "grade_source", 500) for key in ("code", "sync_id")):
                material, reason = None, "材料明细缺少零件编码或来源编号，请补全后再更新"
            if material:
                grade = material["material_grade"]
                if grade in self.sources.rates:
                    stamp = {"kind": "stamping", "source_id": material["sync_id"], "product_code": material["code"]}
                    return self.sources.rates[grade], grade, stamp, None, material.get("master"), None, None
                reason = f"{grade or '未识别牌号'} 未维护材料单价"
            if reason and (row.get("weight_source") or row.get("grade_source") or row.get("auto_grade_price")):
                raise CostingValidationError(reason)
        elif mode == "unit" and row.get("product_code"):
            reason = "按件行未绑定来源，请核对后从资料中选取"
        else:
            return None
        if reason:
            self.reviews.append({"code": sheet["code"], "position": pos, "reason": reason})
        return None

    def _changes(self, sheet):
        edits, resolved = {}, {}
        for i, row in enumerate(sheet["items"], 1):
            try:
                choice = self._lookup(sheet, row, i)
            except (CostingConflict, CostingValidationError) as exc:
                raise CostingValidationError(f"{sheet['code']} 第 {i} 行，{exc.message}") from exc
            if not choice:
                continue
            price, source, identity, attribute, master, ratio, proof = choice
            kind = identity["kind"]
            value = number(price, "unit_price")
            if value is None:
                raise CostingValidationError(f"{source} 未提供有效单价。")
            price = decimal_text(value)
            resolved[row["id"]] = _ResolvedPrice(price, source, identity, master, ratio, proof)
            changed_type = kind == "tube" and attribute != row.get("material_attribute")
            bind_grade = kind == "stamping" and not row.get("weight_source") and not row.get("grade_source")
            same_display = value == number(row.get("unit_price"), "unit_price")
            same_price = same_display and ratio == row.get("unit_price_fraction")
            if same_display and not same_price:
                source += "（精确单价变化）"
            replace_projection = kind == "component" and "projection" in row["source_info"].get("component_price", {})
            if same_price and not changed_type and not bind_grade and not replace_projection:
                continue
            if proof:
                note = "，采用已存版本，单价不变" if same_price else ""
                source += f"（第 {proof['version']} 版{note}）"
            if bind_grade:
                note = "，单价不变" if same_price else ""
                source = f"{source}（首次绑定材料 {identity['product_code']}{note}）"
                if same_price:
                    price = row["unit_price"]
            edits[row["id"]] = {"position": i, "name": row["name"], "kind": kind, "source": source,
                                 "old": row.get("unit_price"), "price": price}
            if changed_type:
                edits[row["id"]].update(old_attribute=row.get("material_attribute"), attribute=attribute)
        return edits, resolved

    def _project(self):
        # Only target sheets participate in the dependency order.
        graph = {key: sorted(child for child in dependencies(sheet) if child in self.sheets)
                 for key, sheet in sorted(self.sheets.items())}
        sorter = TopologicalSorter(graph)
        try:
            sorter.prepare()
        except CycleError:
            pass  # TopologicalSorter still yields nodes independent of the cycle.
        while sorter.is_active():
            for key in sorted(sorter.get_ready()):
                sheet = self.sheets[key]
                try:
                    edits, resolved = self._changes(sheet)
                    after = _reprice(sheet, edits, resolved)
                except (CostingValidationError, CostingConflict) as exc:
                    # Leave this branch out of the batch, including its parents.
                    self._block(key, exc.message)
                else:
                    self.prepared[key] = after
                    self.resolved[key] = resolved
                    if edits:
                        self.details.append(_detail(sheet, after, edits))
                        self.updates.append((sheet, after))
                sorter.done(key)
                del graph[key]
        for key in graph:
            self._block(key, "存在循环引用或依赖循环组件。")

    def result(self):
        self._project()
        result = {"total": len(self.sheets), "updated_models": len(self.updates),
                  "updated_rows": sum(len(d["rows"]) for d in self.details), "details": self.details,
                  "blocked": self.blocked, "reviews": self.reviews, "estimates": self.estimates}
        payload = json.dumps([self.record_id, sorted(self.sheets), self.checked, self.resolved, result],
                             sort_keys=True, ensure_ascii=False)
        # Even an identical update plan must be previewed on the replacement ledger.
        if local_cutover.requires_current_version(self.sources.connection):
            payload = "costing-normal-entry-v1:refresh:" + payload
        return {**result, "token": hashlib.sha256(payload.encode()).hexdigest()}

    def _block(self, key, reason):
        self.blocked.append({"codes": self.sheets[key]["code"], "reason": reason})


class CostRefreshService:
    def __init__(self, costing: CostingService):
        self.costing = costing

    def preview(self, record_id=None, *, version=None):
        with self.costing._uow(False) as work:
            return _Plan(work.repository, record_id, version).result()

    def confirm(self, token, *, actor, record_id=None, version=None):
        actor = self.costing._actor(actor)
        with self.costing._uow(True) as work:
            plan = _Plan(work.repository, record_id, version)
            result = plan.result()
            if token != result["token"]:
                raise CostingConflict("预览后成本或价格来源已变化，请重新预览。")
            now = _timestamp()
            for before, after in plan.updates:
                after.update(updated_by=actor, updated_at=now)
                self.costing._save_edit(work.repository, before, after, actor)
            work.commit()
            return result
