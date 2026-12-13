from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Mapping
from hashlib import sha256
import json
from math import ceil

from app.modules.tubes.bom_catalog import bom_tube_codes, unavailable_tube

from .bom_common import TUBE_KINDS, assembly_revision, exact_spec, positive
from .bom_pending import merge_revision, pending_label, pending_rows, pending_warning
from .bom_store import ASSEMBLY, KINDS, PLATE, STAMP
from .domain import material_grade_for_code
from .specification import _parse_material_spec_query
from .weights import costing_material


class MaterialBOM:
    def __init__(self, conn):
        owned = not conn.in_transaction
        if owned:
            conn.execute("BEGIN")
        try:
            self._read(conn)
        finally:
            if owned:
                conn.rollback()

    def _read(self, conn):
        self.parts = {r["code"]: dict(r) for r in conn.execute("SELECT * FROM bom_parts ORDER BY code")}
        self.children = defaultdict(list)
        self.parents = defaultdict(list)
        self.legacy = pending_rows(conn)
        groups = defaultdict(list)
        for row in self.legacy:
            groups[row["model"], row["code"]].append(row)
        for group in groups.values():
            revision = merge_revision(group) if len(group) > 1 else ""
            for row in group:
                row.update(duplicate_count=len(group), merge_revision=revision)
        self.source_aliases = defaultdict(list)
        for r in conn.execute("SELECT origin,relation FROM bom_source_aliases"):
            self.source_aliases[r["relation"]].append(r["origin"])
        # Index each source once in the same read snapshot as the parts. A source
        # can refer to the same code in both columns and must only be counted once.
        self.sources = {}
        self._source_versions = defaultdict(list)
        self.tube_availability = bom_tube_codes(conn)
        historical_child = set(self.tube_availability)
        historical_models = set()
        for source in conn.execute("SELECT id,sync_id,source_row,car,category,model,code,updated_at FROM material_items"):
            self.sources[source["sync_id"]] = dict(source)
            historical_child.add(source["code"])
            historical_models.add(source["model"])
            version = (source["id"], source["sync_id"], source["updated_at"])
            for key in {str(source[field] or "").casefold() for field in ("code", "model")}:
                self._source_versions[key].append(version)
        for row in conn.execute("SELECT * FROM bom_links ORDER BY parent,child"):
            link = dict(row)
            self.children[link["parent"]].append(link)
            self.parents[link["child"]].append(link)
        self.removed = []
        self._removed_by_code = defaultdict(list)
        for row in conn.execute("SELECT * FROM bom_removed_links ORDER BY parent,child"):
            removed = dict(row, removed=True)
            self.removed.append(removed)
            self._removed_by_code[row["parent"]].append(removed)
            self._removed_by_code[row["child"]].append(removed)
        for p in self.parts.values():
            if p["kind"] == PLATE:
                p["spec"] = exact_spec(p)
        self.invalid_plates = {}
        for p in self.parts.values():
            if p["kind"] == STAMP:
                plate = self.parts.get(p["plate"])
                if not plate or plate["kind"] != PLATE or plate["grade"] != material_grade_for_code(p["code"]):
                    # Keep historical conflicts editable; never calculate an amount from another kind of part.
                    self.invalid_plates[p["code"]] = f"冲压件 {p['code']} 的板料 {p['plate']} 异常，请核对共享资料和板料编码。"
                    weights = None
                else:
                    p["spec"], p["grade"] = plate["spec"], plate["grade"]
                    weights = costing_material(self.stamp_row(p))
                p["gross_weight"] = weights["gross_weight"] if weights else None
            gross_weight = p.get("gross_weight")
            p["gross_weight_display"] = format(float(gross_weight), ".4f") if isinstance(gross_weight, str) and gross_weight else "—"
        plate_uses = Counter(p["plate"] for p in self.parts.values() if p["plate"])
        incoming = set(self.parents) | set(plate_uses)
        incoming.update(link["child"] for link in self.removed)
        referenced = incoming | set(self.children) | set(self._removed_by_code)
        historical = historical_child | historical_models
        for p in self.parts.values():
            p["reference_count"] = len(self.parents[p["code"]]) + plate_uses[p["code"]]
            if p["kind"] == ASSEMBLY:
                p["deletable"] = p["code"] not in incoming and p["code"] not in historical_child
            elif p["kind"] == PLATE:
                p["deletable"] = p["code"] not in referenced and p["code"] not in historical
            else:
                p["deletable"] = True

    def delete_revision(self, code):
        # Deletion cascades to links even when the part itself did not change.
        item = self.parts[code]
        links = [*self.children.get(code, ()), *self.parents.get(code, ())]
        removed = self._removed_by_code.get(code, [])
        historical = sorted(self._source_versions.get(code.casefold(), ()))
        snapshot = [code, item["updated_at"], links, removed, historical]
        return sha256(json.dumps(snapshot, sort_keys=True, ensure_ascii=False).encode()).hexdigest()

    def page(self, query, status, page, view, selected, column_filters=None):
        groups = []
        needle = query.strip().casefold().replace("*", "×")
        dims = _parse_material_spec_query(query)
        column_filters = column_filters or {}

        def matches(p):
            spec = p.get("spec")
            if dims and spec:
                numbers = list(map(float, spec.split("×")))
                if any(numbers[i:i+len(dims)] == dims for i in range(3)):
                    return True
            return any(needle in str(p.get(k) or "").casefold() for k in ("code", "name", "model", "kind", "spec", "grade"))

        def library_values(p):
            return {
                "code": p["code"],
                "name": p["name"],
                "model": str(p.get("model") or "—"),
                "kind": p["kind"],
                "grade": str(p.get("grade") or "—"),
                "spec": str(p.get("spec") or "—"),
                "pieces": format(p["pieces"], "g") if p["pieces"] is not None else "—",
                "gross_weight": p["gross_weight_display"],
                "net_weight": str(p["net_weight"] or "—"),
                "reference_count": str(p["reference_count"]),
                "actions": "详情、删除" if p["deletable"] else "详情",
            }

        def tree(code, trail, lineage=()):
            p = self.parts[code]
            nested = []
            if code in trail:
                raise ValueError("BOM 存在循环，请核对装配关系。")
            path = (*lineage, code)
            for link in self.children[code]:
                if status == "active" and not link["active"]:
                    continue
                if status == "inactive" and link["active"] and self.parts[link["child"]]["kind"] != ASSEMBLY:
                    continue
                node = tree(link["child"], trail | {code}, path)
                if status == "inactive" and link["active"] and not node["nodes"]:
                    continue
                nested.append(dict(node, link=link))
            hits = sum(1 for n in nested if n["hit"])
            return dict(p, path=path, nodes=nested, hit=matches(p) or hits > 0, matched=hits, own_hit=matches(p))

        filter_options = {}
        if view == "library":
            candidates = [p for p in self.parts.values() if p["kind"] != ASSEMBLY and matches(p)]
            display_values = {p["code"]: library_values(p) for p in candidates}
            for key in ("code", "name", "model", "kind", "grade", "spec", "pieces", "gross_weight", "net_weight", "reference_count", "actions"):
                counts = Counter(display_values[p["code"]][key] for p in candidates)
                filter_options[key] = [dict(value=value, label=value, count=counts[value]) for value in sorted(counts, key=str.casefold)]
            groups.extend(
                p for p in candidates
                if all(not selected or display_values[p["code"]][key.removeprefix("cf_")] in selected
                       for key, selected in column_filters.items())
            )
            kind_order = {kind: index for index, kind in enumerate((*KINDS, PLATE))}
            groups.sort(key=lambda p: (kind_order.get(p["kind"], len(kind_order)), p["code"].casefold()))
        elif status == "removed":
            removed_by_parent = defaultdict(list)
            for link in self.removed:
                if matches(self.parts[link["parent"]]) or matches(self.parts[link["child"]]):
                    removed_by_parent[link["parent"]].append(link)
            for parent, links in removed_by_parent.items():
                nodes = [dict(self.parts[link["child"]], path=(parent, link["child"]), nodes=[], link=link)
                         for link in links]
                groups.append(dict(self.parts[parent], path=(parent,), nodes=nodes))
        else:
            for code, p in self.parts.items():
                if p["kind"] == ASSEMBLY:
                    node = tree(code, set())
                    if node["hit"] and (status != "inactive" or node["nodes"]):
                        groups.append(node)
        detail = self.parts.get(selected)
        structure_revision = ""
        if detail and detail["kind"] == ASSEMBLY:
            structure_revision = assembly_revision(detail, self.children.get(selected, ()))
        weights = None
        if detail and detail["kind"] == STAMP and selected not in self.invalid_plates:
            weights = costing_material(self.stamp_row(detail))
        reference_warning = self.invalid_plates.get(selected)
        pending = [r for r in self.legacy if r["active"] and (r["model"] or "").casefold() == (selected or "").casefold()]
        tube_conflict = False
        if detail and detail["kind"] in TUBE_KINDS and not self.tube_availability.get(selected):
            reference_warning = str(unavailable_tube(selected))
        elif detail and detail["kind"] in TUBE_KINDS:
            tube_conflict = any(c != selected and c.casefold() == selected.casefold() for c in self.tube_availability)
        pages = max(1, ceil(len(groups) / 30))
        page = min(max(1, page), pages)
        return dict(groups=groups[(page-1)*30:page*30], total=len(groups), pages=pages, page=page,
                    parts=self.parts, children=self.children, parents=self.parents,
                    used_by_plate=[p for p in self.parts.values() if detail and p["plate"] == detail["code"]],
                    delete_revision=self.delete_revision, detail=detail, structure_revision=structure_revision,
                    weights=weights, reference_warning=reference_warning, legacy=self.legacy,
                    pending_warning=pending_warning(pending), tube_conflict=tube_conflict,
                    q=query, status=status, view=view,
                    column_filter_options=filter_options, column_filters=column_filters)

    def stamp_row(self, p, link=None):
        if p["code"] in self.invalid_plates:
            raise ValueError(self.invalid_plates[p["code"]])
        plate = self.parts[p["plate"]]
        link = link or {}
        origin = link.get("origin")
        source = self.sources.get(origin, {})
        return dict(thickness=plate["thickness"], width=plate["width"], length=plate["length"],
                    blank_spec=plate["spec"], material_grade=plate["grade"], code=p["code"], part=p["name"], pieces=p["pieces"],
                    net_weight=p["net_weight"], spec_text=plate["spec"], sync_id=origin or "bom/"+p["code"],
                    model=link.get("parent", ""), car=source.get("car", ""), category=source.get("category", ""),
                    source_row=source.get("source_row", 0))

    def _costing_stamps(self, code=None):
        for p in self.parts.values():
            if p["kind"] != STAMP or p["code"] in self.invalid_plates:
                continue
            if code is not None and p["code"].casefold() != code.casefold():
                continue
            links = self.parents.get(p["code"], [])
            active = [link for link in links if link["active"]]
            if active or not links:
                yield p, active

    def active_stamps(self):
        for r in self.legacy:
            if r["active"]:
                yield r
        for p, links in self._costing_stamps():
            if not links:
                yield dict(self.stamp_row(p), id=None, active=1, master=p["code"], aliases=[])
            for link in links:
                yield dict(self.stamp_row(p, link), id=self.sources.get(link["origin"], {}).get("id"),
                           active=link["active"], master=p["code"], aliases=self.source_aliases[link["sync_id"]])

    def costing(self, code):
        rows = [self.stamp_row(p, links[0] if links else None) for p, links in self._costing_stamps(code)]
        rows.extend(r for r in self.legacy if r["active"] and str(r["code"]).casefold() == code.casefold())
        return [c for r in rows if (c := costing_material(r))]

    def production(self, models=None):
        result = defaultdict(list)
        unresolved = defaultdict(list)
        for r in self.legacy:
            if r["active"]:
                unresolved[r["model"]].append(r)
        spellings = defaultdict(set)
        for model in unresolved:
            spellings[model.casefold()].add(model)
        for code, part in self.parts.items():
            if part["kind"] == ASSEMBLY and code.casefold() in spellings:
                spellings[code.casefold()].add(code)
        ambiguous = {key: names for key, names in spellings.items() if len(names) > 1}

        def expand(code, factor, trail, planned):
            if code in trail:
                raise ValueError(f"母件 {code} 存在循环 BOM。")
            path = (*trail, code)
            if names := ambiguous.get(code.casefold()):
                raise ValueError(f"装配路径 {' → '.join(path)} 的母件编号存在大小写冲突："
                                 f"{'、'.join(sorted(names))}，请先核对历史明细。")
            active = {link["child"].casefold() for link in self.children[code] if link["active"]}
            pending = unresolved[code]
            conflicts = [r for r in pending if (r["code"] or "").casefold() in active]
            if conflicts:
                raise ValueError("正式关系与历史明细重复：" + pending_warning(conflicts))
            for row in pending:
                for field, label in (("thickness", "厚度"), ("width", "宽度"), ("length", "长度"), ("pieces", "下料只数")):
                    positive(row[field], f"{pending_label(row)} {label}")
            rows = [dict(r, assembly_qty=factor, component_kind=STAMP, pending_source=pending_label(r),
                         blank_spec=exact_spec(r)) for r in pending]
            for link in self.children[code]:
                if not link["active"]:
                    continue
                p = self.parts[link["child"]]
                qty = factor * link["qty"]
                if p["kind"] == ASSEMBLY:
                    rows.extend(expand(p["code"], qty, path, planned))
                elif p["kind"] == STAMP:
                    rows.append(dict(self.stamp_row(p, link), assembly_qty=qty, component_kind=STAMP))
                else:
                    if not self.tube_availability.get(p["code"]):
                        raise unavailable_tube(p["code"])
                    rows.append(dict(kind=p["kind"], code=p["code"], part=p["name"], assembly_qty=qty))
            if not rows and planned and (trail or models is not None):
                quantity = str(planned * factor).removesuffix(".0")
                raise ValueError(f"装配路径 {' → '.join(path)} 需求 {quantity} 件，"
                                 "没有可展开的启用子件，请先核对装配关系。")
            return rows

        roots = set(unresolved) | set(self.children)
        if models is not None:
            roots.update(code for code in models if code.casefold() in ambiguous
                         or self.parts.get(code, {}).get("kind") == ASSEMBLY)
            roots.intersection_update(models)
        for model in sorted(roots):
            planned = models[model] if isinstance(models, Mapping) else 1
            result[model] = expand(model, 1, (), planned)
        return result
