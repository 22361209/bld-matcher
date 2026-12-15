"""Resolve explicit price identities in the current costing transaction."""
from __future__ import annotations

from contextlib import contextmanager
from functools import cached_property
import sqlite3

from app.modules.materials.bom_query import MaterialBOM
from app.modules.materials.costing_grades import read_costing_grade_rows
from app.modules.tubes.costing import tube_cost_candidates
from app.modules.tubes.domain import TubeCodeConflict

from .component_usage import component_origin
from .cost_basis import component_group, manufacturing_fraction
from .estimate_inputs import restored_stamps
from .grade_rates import read_grade_rates
from .material_price_match import MaterialMatches, is_stamping_charge_excluded
from .parts_repository import PartsRepository
from .values import CostingConflict, CostingValidationError, number, set_amount, text
from .weight_lookup import weight_choices


@contextmanager
def _named_rows(connection):
    original = connection.row_factory
    try:
        connection.row_factory = sqlite3.Row
        yield
    finally:
        connection.row_factory = original


class PriceSources:
    def __init__(self, repository):
        self.repo = repository
        self.connection = repository.connection
        self.parts = PartsRepository(self.connection)
        self._copy = None
        self.copied_projections = {}

    def copied_price(self, reference, src):
        """Only a parked estimate may reuse the original sheet's read-only price."""
        if not (isinstance(reference, dict) and isinstance(reference.get("id"), str)
                and type(reference.get("version")) is int and isinstance(reference.get("item_id"), str)):
            raise CostingConflict("复制来源无效，请重新复制成本单。")
        if self._copy is None:
            original = self.repo.get(reference["id"])
            if not original:
                raise CostingConflict("复制的原单不存在，请核对来源。")
            self._copy = original["id"], original["version"], {r["id"]: r for r in original["items"]}
            self.copied_projections = original["source_info"].get("projections", {})
        key, version, rows = self._copy
        item = rows.get(reference["item_id"])
        if (key != reference["id"] or version != reference["version"]
                or not item or item.get("cost_source") != src):
            raise CostingConflict("复制的原单或明细已变化，请重新复制或选择最新来源。")
        return item

    @cached_property
    def origin(self):
        row = self.connection.execute("SELECT id FROM costing_source_identity").fetchone()
        return row[0]

    @cached_property
    def rates(self):
        return read_grade_rates(self.connection)

    @cached_property
    def stamps(self):
        with _named_rows(self.connection):
            return MaterialMatches(read_costing_grade_rows(self.connection))

    def stamping_rate(self, source):
        material = self.stamps.by_id.get(source["source_id"])
        if material and material["code"] == source["product_code"]:
            return self.rates.get(material["material_grade"], "")
        return None

    def check_restored_stamps(self, sources):
        for source in sources:
            if self.stamping_rate(source) is None:
                raise CostingConflict("原冲压材料来源已失效，请重新取重或保留暂估。")

    def add_stamping_rates(self, candidates):
        if not self.rates:
            return
        for row in candidates:
            if row["kind"] == "stamping":
                price = self.stamping_rate(row)
                if price is not None:
                    row["unit_price"] = price

    def _source(self, kind, row):
        origin = component_origin(row["kind"], row["id"]) if kind == "component" else self.origin
        return {"kind": kind, "id": str(row["id"]), "code": row["code"],
                "origin": origin, "supplier_id": str(row.get("supplier_id") or "")}

    def _part(self, part):
        return {**{key: part[key] for key in ("code", "name", "spec", "supplier", "unit_price", "category")},
                "material_attribute": "外购", "cost_source": self._source("part", part)}

    def _tubes(self, query, *, exact=False, has_exact_alternative=False):
        try:
            rows = tube_cost_candidates(self.connection, query, exact=exact, skip_conflicts=not exact)
        except TubeCodeConflict as exc:
            # A same-code part or component is independently selectable. A
            # saved tube identity must always fail closed, never switch sources.
            if not exact and has_exact_alternative:
                return []
            raise CostingValidationError(str(exc), "product_code") from exc
        return [{**row, "cost_source": self._source("tube", {"id": row["source_id"], "code": row["code"]})}
                for row in rows[:20]]

    def _component(self, sheet):
        group = component_group(sheet)
        price = {}
        set_amount(price, "unit_price", manufacturing_fraction(sheet), places=18)
        price["unit_price"] = price["unit_price"] or ""
        return {**price, "code": sheet["code"], "name": sheet["name"] or group, "spec": group, "category_group": group,
                "material_attribute": "自制", "supplier": "",
                "component_price": {"version": sheet["version"]},
                "cost_source": self._source("component", sheet)}

    def search(self, query):
        query = text(query, "q", 120)
        if not query:
            return []
        with _named_rows(self.connection):
            rows = [self._part(part) for part in self.parts.find(query, lookup=True)]
        exact = self.repo.find_code(query.upper())
        alternative = bool(exact and component_group(exact)) or any(
            row["code"].casefold() == query.casefold() for row in rows
        )
        rows.extend(self._tubes(query, has_exact_alternative=alternative))
        for kind in ("ball", "bushing"):
            # Unpriced matches are valid estimate annotations. Keep room for
            # actual manufacturing amounts even when they fall on a later page.
            priced, unpriced = [], []
            offset = 0
            while len(priced) < 20:
                page = self.repo.list(q=query, kind=kind, status="", sort="code", limit=20, offset=offset)
                for sheet in page:
                    if manufacturing_fraction(sheet) is not None:
                        priced.append(sheet)
                    elif len(unpriced) < 20:
                        unpriced.append(sheet)
                if len(page) < 20:
                    break
                offset += len(page)
            sheets = (priced + unpriced)[:20]
            if exact and exact["kind"] == kind and exact not in sheets:
                sheets.insert(0, exact)
            rows.extend(self._component(sheet) for sheet in sheets)
        # An exact code stays first. Across groups, annotations should not
        # displace priced bushings from a page full of unpriced balls.
        return sorted(rows, key=lambda row: (
            row["code"].casefold() != query.casefold(),
            row["cost_source"]["kind"] == "component" and not row["unit_price"],
        ))[:30]

    def resolve(self, src, *, component=None):
        code = src["code"]
        if src["kind"] == "component":
            sheet = self.repo.get(src["id"]) if component is None else component
            if sheet and component_group(sheet) and self._source("component", sheet) == src:
                return self._component(sheet)
        elif src["origin"] != self.origin:
            raise CostingConflict(f"{code} 来自其他资料库，请重新选择本机来源。")
        elif src["kind"] == "tube":
            for row in self._tubes(code, exact=True):
                if row["cost_source"] == src:
                    return row
        else:
            part = self.parts.get_by_code(code)
            if part and str(part["id"]) == src["id"]:
                if str(part["supplier_id"] or "") == src["supplier_id"]:
                    return self._part(part)
                with _named_rows(self.connection):
                    history = self.parts.history(part["id"])
                for price in history:
                    if str(price["supplier_id"]) == src["supplier_id"]:
                        return self._part({**part, **price})
        raise CostingConflict(f"{code} 原来源、编号或供应商已失效，请重新选择。")


def dependencies(sheet):
    return {src["id"] for row in sheet["items"] if text(row.get("mode", "fixed"), "mode") != "estimate"
            and (src := row.get("cost_source")) and src["kind"] == "component"}


def _check_cycle(repo, sheet, pending):
    visited = set()
    while pending:
        key = pending.pop()
        if key == sheet["id"]:
            raise CostingValidationError("不能循环引用组件成本单，请检查引用关系。", "cost_source")
        if key not in visited:
            visited.add(key)
            child = repo.get(key)
            if child:
                pending.update(dependencies(child) - visited)


def _same_saved_rate(prior, row, weight):
    # Re-weighing the same saved part must not require a simultaneous price update.
    previous = prior.get("weight_source") or prior.get("grade_source")
    return (prior.get("auto_grade_price") and previous and previous["kind"] == "stamping"
            and previous["source_id"] == weight["source_id"] and previous["product_code"] == weight["product_code"]
            and number(prior.get("unit_price"), "unit_price") == number(row.get("unit_price"), "unit_price"))


def _check_weight_choices(repo, raw_items):
    selected = [row["_catalog_weight_check"] for row in raw_items or () if "_catalog_weight_check" in row]
    if not selected:
        return
    with _named_rows(repo.connection):
        bom = MaterialBOM(repo.connection)
        current = {}
        for source, identity_only in selected:
            code = source["product_code"]
            if code not in current:
                current[code] = weight_choices(bom.costing(code))
            matches = current[code]
            if identity_only:
                valid = any(item["source_id"] == source["source_id"] for item in matches)
            else:
                valid = source in matches
            if not valid:
                raise CostingConflict("冲压材料资料已变化，请重新按编码取重。")


def validate_sources(repo, sheet, before=None, *, raw_items=None, preview=False):
    _check_weight_choices(repo, raw_items)
    previous = {r["id"]: r for r in before["items"]} if before else {}
    catalog = None
    if restored := restored_stamps(sheet, before, raw_items):
        catalog = PriceSources(repo)
        catalog.check_restored_stamps(restored)
    for i, row in enumerate(sheet["items"]):
        src = row.get("cost_source")
        raw = raw_items[i] if raw_items else {}
        new_rate = raw.get("_selected_grade_rate")
        prior = previous.get(row["id"], {})
        mode = text(row.get("mode", "fixed"), "mode")
        weight = row.get("weight_source") or row.get("grade_source")
        if mode == "weight" and weight and weight != (prior.get("weight_source") or prior.get("grade_source")):
            if is_stamping_charge_excluded(row):
                raise CostingValidationError("费用行请手动填写重量，不能引用材料重量。", "weight_source")
        restoring = text(prior.get("mode", "fixed"), "mode") == "estimate" and mode != "estimate"
        action = raw.get("grade_price_action")
        if action not in (None, "selected"):
            raise CostingValidationError("请核对冲压材料取价方式。", "unit_price")
        if row.get("auto_grade_price") and (mode == "weight" or new_rate):
            if not weight:
                raise CostingValidationError("自动单价缺少材料来源，请重新取重或手填单价。", "unit_price")
            if is_stamping_charge_excluded({**row, "mode": "weight", "weight_source": weight}):
                raise CostingValidationError("该行不能套用冲压材料单价，请手动填写。", "unit_price")
            if action == "selected" or (new_rate and not _same_saved_rate(prior, row, weight)):
                catalog = catalog or PriceSources(repo)
                current = number(catalog.stamping_rate(weight), "unit_price")
                if current is None or current != number(row.get("unit_price"), "unit_price"):
                    raise CostingConflict("冲压材料单价已变化，请重新输入编码取价或手填单价。")
        if not src or src["kind"] != "component" or row.get("unit_price") is None:
            row["source_info"] = {k: v for k, v in row["source_info"].items() if k != "component_price"}
        if not src:
            continue
        unchanged = src == prior.get("cost_source")
        if unchanged and prior.get("material_attribute") != row.get("material_attribute", prior.get("material_attribute")):
            unchanged = False
        supplied = number(row.get("unit_price"), "unit_price")
        same_amount = supplied == number(prior.get("unit_price"), "unit_price")
        # A fresh pick can have the same amount and identity as the saved row.
        # Only purchase parts allow a manual price while retaining a binding.
        selection = raw.get("part_price_mode")
        if selection == "manual" and src["kind"] != "part":
            raise CostingValidationError("管件和组件单价只读，请重新选择来源或使用暂估。", "unit_price")
        if selection not in (None, "manual", "selected"):
            raise CostingValidationError("请重新选择价格来源。", "unit_price")
        picked = src["kind"] != "part" and "picked_price_fraction" in raw
        check_price = picked or selection == "selected" or (selection is None and not (unchanged and same_amount))
        # Restore a parked price only after rechecking the original source.
        if unchanged and not restoring and not check_price and all(
                prior.get(k) == row.get(k) for k in ("product_code", "supplier")):
            if "unit_price_fraction" in prior:
                row["unit_price_fraction"] = prior["unit_price_fraction"]
            continue
        catalog = catalog or PriceSources(repo)
        # A copied estimate parks the verified original, even after a catalogue rename.
        # Reactivation and fresh selections always resolve the live source.
        copying = mode == "estimate" and not before and src["kind"] != "part" and "copy_price_from" in raw
        if copying:
            candidate = catalog.copied_price(raw["copy_price_from"], src)
            if catalog.copied_projections:
                sheet["source_info"] = {"projections": catalog.copied_projections}
        else:
            candidate = catalog.resolve(src)
        if row["supplier"] != candidate["supplier"]:
            raise CostingConflict("引用资料已变化，请重新选择并核对。")
        row["material_attribute"] = candidate["material_attribute"]
        price = number(candidate["unit_price"], "unit_price")
        if src["kind"] == "part":
            if check_price and price is not None and price != supplied:
                raise CostingConflict(f"第 {i + 1} 项「{src['code']}」供应商单价已变化，请重新选择零件取价或手填单价。")
        else:
            if mode == "estimate" and supplied is None:
                continue
            ratio = candidate.get("unit_price_fraction")
            if (mode == "estimate" and src["kind"] == "component" and not copying
                    and (price != supplied or not picked or raw["picked_price_fraction"] != ratio)):
                # A fresh selection can go stale while the user enters an
                # estimate. Keep the verified identity, never an unverified rate.
                row["unit_price"] = None
                row.pop("unit_price_fraction", None)
                row["source_info"] = {k: v for k, v in row["source_info"].items() if k != "component_price"}
                continue
            if price is None or supplied != price:
                if unchanged and selection != "selected":
                    raise CostingValidationError("管件和组件单价只读，请重新选择最新来源或使用暂估。", "unit_price")
                raise CostingConflict("引用的单价缺失或已变化，请重新选择或使用暂估。")
            # An explicit null certifies a decimal price. A missing field cannot
            # distinguish that from a fraction rounded to the same 18 places.
            if check_price and not picked:
                raise CostingConflict("缺少精确单价记录，请刷新后重新选择来源。")
            expected = raw["picked_price_fraction"] if picked else prior.get("unit_price_fraction")
            if expected != ratio:
                raise CostingConflict("引用的精确单价已变化，请重新选择或使用暂估。")
            if ratio is not None:
                row["unit_price_fraction"] = ratio
            if src["kind"] == "component":
                proof = candidate.get("component_price") or candidate.get("source_info", {}).get("component_price")
                if proof:
                    row["source_info"] = {**row["source_info"], "component_price": proof}
    if not before:
        return  # Newly allocated IDs cannot be the target of a saved reference.
    changes = dependencies(sheet) - (dependencies(before) if before else set())
    if changes:
        _check_cycle(repo, sheet, changes)
