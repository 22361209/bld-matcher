"""Costing part library. Only explicit selection copies values to a cost sheet."""
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

from app.modules.exact_money import fraction, quantize

from .domain import CostingConflict, CostingNotFound, CostingValidationError
from .grid import EMPTY_FILTER_VALUE, column_filter_options
from .part_categories import active_rules, check_category_name, suggested_category
from .part_suppliers import check_supplier_name, supplier_fields
from .parts_repository import PartsRepository, part_store
from .values import number, text


TEXT_FIELDS = {"code": "零件编码", "category": "零件类别", "name": "零件名称", "spec": "规格型号", "material": "材质/等级",
               "finish": "表面处理", "supplier": "供应商"}
NUMERIC_FIELDS = ("weight_g", "unit_price", "kg_price")
COLUMNS = (*TEXT_FIELDS, *NUMERIC_FIELDS)
PAGE_SIZE = 50


def today() -> str:
    return datetime.now(ZoneInfo("Asia/Shanghai")).date().isoformat()


def _label(value: object, field: str) -> str:
    limit = 120 if field == "code" else 200
    label = TEXT_FIELDS[field]
    if value is None:
        value = ""
    if not isinstance(value, str) or len(value.strip()) > limit or not value.strip().isprintable():
        raise CostingValidationError(f"{label}须为单行文字，最多 {limit} 个字符。", field)
    if not value.strip() and field in ("name", "code"):
        raise CostingValidationError(f"请填写{label}。", field)
    return value.strip()


def _amount(value: object, *, weight: bool = False) -> str:
    field = "weight_g" if weight else "unit_price"
    parsed = number(value, "weight" if weight else field)
    if weight and parsed is None:
        return ""
    if parsed is None or (weight and not parsed):
        raise CostingValidationError("单重必须大于零或留空。" if weight else "请填写报价单价。", field)
    if parsed > 10_000_000 or parsed != quantize(fraction(parsed), 4):
        label = "单重" if weight else "单价"
        raise CostingValidationError(f"{label}不能超过 10000000，最多四位小数。", field)
    return format(parsed or Decimal(0), ".4f")


def _selected_supplier(repository: PartsRepository, data: dict, field: str) -> dict | None:
    # Legacy clients may still send an exact registered company title.
    supplier_id = data.get("supplier_id")
    name = _label(data.get("supplier"), "supplier")
    if supplier_id is None and not name:
        return None
    if supplier_id is not None and (type(supplier_id) is not int or not 0 < supplier_id < 2**63):
        raise CostingValidationError("请重新选择已登记的供应商。", field)
    supplier = repository.supplier(supplier_id, name)
    if supplier_id is not None and name and (not supplier or supplier["name"] != name):
        raise CostingValidationError("供应商已改名或删除，请重新打开零件资料核对单位抬头。", field)
    if not supplier:
        raise CostingValidationError("请从已有供应商中选择，或先在「供应商管理」登记。", field)
    return supplier


def _price(repository: PartsRepository, raw: object) -> dict | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise CostingValidationError("请核对新增报价。", "price")
    supplier = _selected_supplier(repository, raw, "price_supplier")
    if not supplier:
        raise CostingValidationError("请选择报价供应商。", "price_supplier")
    day = raw.get("effective_date", today())
    try:
        if not isinstance(day, str) or len(day) != 10 or date.fromisoformat(day).isoformat() != day or day > today():
            raise ValueError
    except ValueError as exc:
        raise CostingValidationError("请填写有效的生效日期，不能晚于今天。", "effective_date") from exc
    return {"supplier": supplier["name"], "supplier_id": supplier["id"],
            "unit_price": _amount(raw.get("unit_price")), "effective_date": day}


def _with_kg_price(row: dict) -> dict:
    row["kg_price"] = ""
    if row["unit_price"] and row["weight_g"]:
        price = fraction(row["unit_price"]) * 1000 / fraction(row["weight_g"])
        row["kg_price"] = str(quantize(price, 4))
    return row


def _detail(repository: PartsRepository, part_id: int) -> dict:
    if not 0 < part_id < 2**63 or not (part := repository.get(part_id)):
        raise CostingNotFound("找不到该零件。")
    prices = repository.history(part_id)
    seen = set()
    for price in prices:
        price["current"] = price["supplier_id"] not in seen
        seen.add(price["supplier_id"])
        _with_kg_price(price)
    return {**_with_kg_price(part), "prices": prices}


def _column_value(row: dict, field: str) -> str:
    value = row[field]
    if not value:
        return EMPTY_FILTER_VALUE
    return "_" + value if value.startswith("_") else value


def _column_label(field: str, value: str) -> str:
    return "（空）" if value == EMPTY_FILTER_VALUE else value.removeprefix("_")


def _directory_input(data: object, actor: str, label: str, *, deleting: bool = False) -> dict:
    if not isinstance(data, dict) or not actor:
        raise CostingValidationError(f"请提交有效的{label}资料。")
    if deleting or "id" in data or "version" in data:
        for key in ("id", "version"):
            if type(data.get(key)) is not int or not 0 < data[key] < 2**63:
                raise CostingValidationError(f"请重新打开{label}资料核对版本。")
    return data


def _check_version(data: dict, record: dict | None, label: str) -> dict:
    if not record:
        raise CostingNotFound(f"找不到该{label}。")
    if data["version"] != record["version"]:
        raise CostingConflict(f"{label}已被其他人修改，请重新打开核对。")
    return record


class PartsService:
    def __init__(self, path: Path, *, transaction=None):
        self.transaction = transaction
        self.path = path

    def listing(self, q: str, sort: str, page: str, filters: dict[str, tuple[str, ...]], *, options: bool) -> dict:
        field = sort.removeprefix("-")
        if field not in COLUMNS:
            raise CostingValidationError("排序条件无效。", "sort")
        try:
            current = max(1, int(page))
        except ValueError as exc:
            raise CostingValidationError("页码必须是整数。", "page") from exc
        if any(k not in COLUMNS or len(values) > 5000 or any(len(v) > 240 for v in values)
               for k, values in filters.items()):
            raise CostingValidationError("列筛选条件无效。", "filters")
        with part_store(self.path) as repository:
            rows = [_with_kg_price(row) for row in repository.find(text(q, "q"))]
            categories = repository.categories(counts=True)
        selected = {k: set(v) for k, v in filters.items()}
        matches = [r for r in rows if all(_column_value(r, k) in choices for k, choices in selected.items())]
        # Missing weights/prices are unknown and stay below actual values in either direction.
        populated = [r for r in matches if r[field]]
        populated.sort(key=lambda r: Decimal(r[field]) if field in NUMERIC_FIELDS else r[field].casefold(),
                       reverse=sort.startswith("-"))
        populated.extend(r for r in matches if not r[field])
        pages = max(1, (len(matches) + PAGE_SIZE - 1) // PAGE_SIZE)
        current = min(current, pages)
        result = {"total": len(matches), "pages": pages, "page": current, "page_size": PAGE_SIZE,
                  "categories": [row["name"] for row in categories], "category_rules": active_rules(categories),
                  "category_records": [{k: v for k, v in row.items() if k != "preset"} for row in categories],
                  "records": populated[(current - 1) * PAGE_SIZE:current * PAGE_SIZE]}
        if options:
            result["column_filter_options"] = column_filter_options(
                rows, filters, COLUMNS, value_of=_column_value, label_of=_column_label)
        return result

    def lookup(self, query: str) -> list[dict]:
        query = text(query, "q")
        if not query:
            return []
        with part_store(self.path) as repository:
            return [_with_kg_price({k: row[k] for k in COLUMNS if k != "kg_price"})
                    for row in repository.find(query, lookup=True)]

    def detail(self, part_id: int) -> dict:
        with part_store(self.path) as repository:
            return _detail(repository, part_id)

    def save_category(self, data: object, *, actor: str) -> str:
        fields = _directory_input(data, actor, "零件类别")
        with part_store(self.path, write=True, transaction=self.transaction) as repository:
            categories = repository.categories()
            current = None
            if "id" in fields:
                row = next((r for r in categories if r["id"] == fields["id"]), None)
                current = _check_version(fields, row, "零件类别")
                categories.remove(current)
            name = check_category_name(fields, categories)
            repository.persist_category(name, current, actor)
            return name

    def delete_category(self, data: object, *, actor: str) -> str:
        fields = _directory_input(data, actor, "零件类别", deleting=True)
        with part_store(self.path, write=True, transaction=self.transaction) as repository:
            row = next((r for r in repository.categories(counts=True) if r["id"] == fields["id"]), None)
            current = _check_version(fields, row, "零件类别")
            if current["part_count"]:
                raise CostingConflict(f"该类别已被 {current['part_count']} 个零件使用，请先调整这些零件的类别。")
            repository.delete_category(current, actor)
            return current["name"]

    def suppliers(self) -> list[dict]:
        with part_store(self.path) as repository:
            return repository.suppliers()

    def save_supplier(self, data: object, *, actor: str) -> dict:
        fields = _directory_input(data, actor, "供应商")
        with part_store(self.path, write=True, transaction=self.transaction) as repository:
            current = None
            if "id" in fields:
                current = _check_version(fields, repository.supplier(fields["id"]), "供应商")
            values = supplier_fields(fields, current)
            renamed = current is not None and values["name"] != current["name"]
            if current is None or renamed:
                check_supplier_name(values["name"], repository.supplier_names(fields.get("id")),
                                    fields.get("confirmed_similar"))
            if current:
                values.update(id=current["id"], version=current["version"])
            result = repository.supplier(repository.persist_supplier(values, actor, renamed=renamed))
            assert result is not None
            return result

    def delete_supplier(self, data: object, *, actor: str) -> dict:
        fields = _directory_input(data, actor, "供应商", deleting=True)
        with part_store(self.path, write=True, transaction=self.transaction) as repository:
            current = _check_version(fields, repository.supplier(fields["id"]), "供应商")
            if current["part_count"] or current["price_count"]:
                raise CostingConflict(f"该供应商已关联 {current['part_count']} 个零件、"
                                      f"{current['price_count']} 条报价，不能删除。")
            repository.delete_supplier(current, actor)
            return current

    def save(self, data: object, *, actor: str) -> dict:
        if not isinstance(data, dict) or not actor:
            raise CostingValidationError("请提交有效的零件资料。")
        part_id = data.get("id")
        with part_store(self.path, write=True, transaction=self.transaction) as repository:
            prior: dict = {}
            if part_id is not None:
                if type(part_id) is not int or type(data.get("version")) is not int:
                    raise CostingValidationError("请重新打开零件资料核对版本。")
                prior = _detail(repository, part_id)
                if data["version"] != prior["version"]:
                    raise CostingConflict("零件资料已被其他人修改，请保留输入并重新打开核对。")
            fields = {**prior, **data}
            part: dict = {key: _label(fields.get(key), key) for key in TEXT_FIELDS}
            categories = repository.categories()
            if "category" not in fields:
                part["category"] = suggested_category(part["name"], active_rules(categories))
            category = next((r for r in categories if r["name"] == part["category"]), None)
            if "category_id" in data and (type(data["category_id"]) is not int or not category
                                          or category["id"] != data["category_id"]):
                raise CostingValidationError("类别已变化，请刷新页面后重新选择。", "category")
            if part["category"] and not category:
                raise CostingValidationError("请从已有类别中选择。新增类别请使用「类别管理」。", "category")
            part["weight_g"] = _amount(fields.get("weight_g"), weight=True)
            if prior:
                if part["code"] != prior["code"]:
                    raise CostingValidationError("已建档的零件编码不能修改。", "code")
                part.update(id=part_id, version=prior["version"])
            price = _price(repository, data.get("price"))
            suppliers = {p["supplier_id"]: p["supplier"] for p in prior.get("prices", [])}
            if price:
                suppliers[price["supplier_id"]] = price["supplier"]
            selected = _selected_supplier(repository, data, "supplier")
            preferred = selected["id"] if selected else prior.get("supplier_id") or (price and price["supplier_id"])
            if preferred is not None and preferred not in suppliers:
                raise CostingValidationError("首选供应商须有该零件的报价。", "supplier")
            part.update(supplier_id=preferred, supplier=suppliers.get(preferred, ""))
            saved_id = repository.persist(part, price, actor)
            return _detail(repository, saved_id)
