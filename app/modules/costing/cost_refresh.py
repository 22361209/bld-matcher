"""Explicit repricing. Build one consistent projection, then verify it again under the write lock."""
from __future__ import annotations

from graphlib import CycleError, TopologicalSorter
import hashlib
import json
from typing import NamedTuple

from . import local_cutover
from .stamping_identity import stamping_price_issue
from .cost_basis import manufacturing_cost
from .component_prices import refresh_basis, retain_projections
from .domain import CostingNotFound, calculate_cost, displayed_cost
from .price_sources import PriceSources, dependencies
from .service import CostingService, _timestamp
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
    # The batch evidence is immutable and belongs only to the first revision.
    before = {k: v for k, v in before.items() if k != "intake"}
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
    if all(e["kind"] == "stamping" and e["price"] == e["old"] for e in changes.values()):
        return {**before, "items": rows}
    evaluated = calculate_cost({**before, "items": rows}, preview=True)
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
    # Replace all derived fields together, including the removal of a former ratio.
    return {**{k: v for k, v in before.items() if not k.endswith("_fraction") and k != "approved_cost"}, **evaluated}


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
        self.sheets = {r["id"]: r for r in repo.list(q="", kind="", status="", sort="code", limit=-1, offset=0)}
        if record_id is not None:
            if record_id not in self.sheets:
                raise CostingNotFound()
            if type(version) is not int or self.sheets[record_id]["version"] != version:
                raise CostingConflict("成本单版本已变化，请重新打开核对。")
        elif version is not None:
            raise CostingValidationError("更新范围无效。")
        self.targets = set(self.sheets) if record_id is None else {record_id}
        self.checked = {}
        self.projected = {}
        self.resolved = {}
        self.updates = []
        self.prices = {}
        self.bases = {}
        self.projections = {}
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
            component = self.projected.get(src["id"]) if src["kind"] == "component" else None
            if src["kind"] == "component" and component is None:
                raise CostingValidationError(f"组件 {src['code']} 未找到或未通过更新核对。")
            cache_key = tuple(sorted(src.items()))
            if cache_key not in self.prices:
                self.prices[cache_key] = self.sources.resolve(src, component=component)
            candidate = self.prices[cache_key]
            if not candidate["unit_price"]:
                raise CostingValidationError(f"{src['code']} 缺少有效单价或无法拆分制造成本。")
            return (candidate["unit_price"], src["code"], src, candidate["material_attribute"], None,
                    candidate.get("unit_price_fraction"))
        if mode == "weight":
            material, reason = self.sources.stamps.lookup(row)
            if material and not all(text(material[key], "grade_source", 500) for key in ("code", "sync_id")):
                material, reason = None, "材料明细缺少零件编码或来源编号，请补全后再更新"
            if material:
                grade = material["material_grade"]
                if grade in self.sources.rates:
                    stamp = {"kind": "stamping", "source_id": material["sync_id"], "product_code": material["code"]}
                    return self.sources.rates[grade], grade, stamp, None, material.get("master"), None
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
            price, source, identity, attribute, master, ratio = choice
            kind = identity["kind"]
            value = number(price, "unit_price")
            if value is None:
                raise CostingValidationError(f"{source} 未提供有效单价。")
            price = decimal_text(value)
            proof = None
            if kind == "component":
                key = identity["id"]
                if key not in self.bases:
                    self.bases[key] = refresh_basis(self.sheets[key], self.projected[key],
                                                    writing_child=key in self.targets, projections=self.projections)
                proof = self.bases[key]
            resolved[row["id"]] = _ResolvedPrice(price, source, identity, master, ratio, proof)
            changed_type = kind == "tube" and attribute != row.get("material_attribute")
            bind_grade = kind == "stamping" and not row.get("weight_source") and not row.get("grade_source")
            same_display = value == number(row.get("unit_price"), "unit_price")
            same_price = same_display and ratio == row.get("unit_price_fraction")
            if same_display and not same_price:
                source += "（精确单价变化）"
            if same_price and not changed_type and not bind_grade:
                continue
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

    def _dependencies(self):
        # A detail preview follows only the selected sheet's component references.
        # Missing references are reported by _lookup with their row number.
        graph = {}
        pending = set(self.targets)
        while pending:
            key = pending.pop()
            sheet = self.sheets[key]
            self.checked[key] = sheet["version"]
            graph[key] = sorted(child for child in dependencies(sheet) if child in self.sheets)
            pending.update(child for child in graph[key] if child not in graph)
        return {key: graph[key] for key in sorted(graph)}

    def _project(self):
        graph = self._dependencies()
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
                    if edits and key in self.targets:
                        retain_projections(after, self.projections)
                except (CostingValidationError, CostingConflict) as exc:
                    # No projection means every parent referencing this sheet
                    # will also fail its own price lookup.
                    self._block(key, exc.message)
                else:
                    self.projected[key] = after
                    self.resolved[key] = resolved
                    if edits and key in self.targets:
                        self.details.append(_detail(sheet, after, edits))
                        self.updates.append((sheet, after))
                sorter.done(key)
                del graph[key]
        for key in graph:
            self._block(key, "存在循环引用或依赖循环组件。")

    def result(self):
        self._project()
        result = {"total": len(self.targets), "updated_models": len(self.updates),
                  "updated_rows": sum(len(d["rows"]) for d in self.details), "details": self.details,
                  "blocked": self.blocked, "reviews": self.reviews, "estimates": self.estimates}
        payload = json.dumps([self.record_id, sorted(self.targets), self.checked, self.resolved, result],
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
                after.update(version=before["version"] + 1, updated_by=actor, updated_at=now)
                self.costing._save_edit(work.repository, before, after, actor)
            work.commit()
            return result
