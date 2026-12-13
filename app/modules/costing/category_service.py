"""Administration of category names and keywords, never of past amounts or pricing groups."""
from __future__ import annotations

import re
from pathlib import Path
from uuid import uuid4

from .category_repository import CategoryRepository
from .domain import CostingConflict
from .line_categories import CATEGORY_ROLES, CATEGORY_SHORTCUTS, CategoryCatalog, compact
from .repository import SQLiteCostingUnitOfWork
from .values import CostingValidationError, text


def _labels(data: dict, catalog: CategoryCatalog, key: str) -> tuple[str, list[str]]:
    name = text(data.get("name"), "name", 40)
    if not name or not name.isprintable():
        raise CostingValidationError("请填写单行成本类别名称。", "name")
    terms = re.split(r"[,，;；、\r\n]+", text(data.get("keywords"), "keywords", 2000))
    keywords = list(dict.fromkeys(word.strip() for word in terms if word.strip()))
    if len(keywords) > 40 or any(len(word) > 40 or not word.isprintable() for word in keywords):
        raise CostingValidationError("最多填写 40 个关键词，每个最多 40 字。", "keywords")
    reserved = {**CATEGORY_SHORTCUTS, **{group: group for group in CATEGORY_ROLES}}
    for row in catalog.entries.values():
        for term in (row["name"], *row["keywords"]):
            reserved[compact(term).casefold()] = row["id"]
    for field, words in (("name", [name]), ("keywords", keywords)):
        for word in words:
            if reserved.get(compact(word).casefold(), key) != key:
                raise CostingValidationError(f"「{word}」已被其他成本类别或关键词使用。", field)
    return name, keywords


def _prepare(action: str, data: dict, catalog: CategoryCatalog) -> dict:
    if action == "create":
        group = text(data.get("group_key"), "group_key")
        if group not in CATEGORY_ROLES:
            raise CostingValidationError("请指定有效的报价归属。", "group_key")
        entry = {"id": uuid4().hex, "group_key": group, "builtin": False, "active": True, "version": 0}
    else:
        key = text(data.get("id"), "id")
        if key not in catalog.entries or str(data.get("version")) != str(catalog.entries[key]["version"]):
            raise CostingConflict("成本类别已变化，请刷新后再操作。")
        entry = catalog.entries[key].copy()
        if data.get("group_key", entry["group_key"]) != entry["group_key"]:
            raise CostingValidationError("已建类别的报价归属不能修改。", "group_key")
    if action in ("create", "update"):
        entry["name"], entry["keywords"] = _labels(data, catalog, entry["id"])
    elif action in ("enable", "disable"):
        entry["active"] = action == "enable"
    elif action == "delete":
        if entry["builtin"]:
            raise CostingValidationError("内置成本类别只能停用。")
        if text(data.get("confirm_name"), "confirm_name") != entry["name"]:
            raise CostingValidationError("请输入当前类别名称确认删除。", "confirm_name")
    else:
        raise CostingValidationError("无效的类别操作。")
    entry["version"] += 1
    return entry


class CategoryService:
    def __init__(self, db_path: Path):
        self.path = db_path

    def list(self) -> list[dict]:
        with SQLiteCostingUnitOfWork(self.path) as uow:
            assert uow.connection is not None
            repo = CategoryRepository(uow.connection)
            catalog = repo.catalog()
            used = repo.used_keys()
            return [{**row, "used": row["id"] in used} for row in catalog.entries.values()]

    def change(self, action: str, data: dict, *, actor: str) -> dict:
        actor = text(actor, "actor")
        if not actor:
            raise CostingValidationError("请登录后再维护成本类别。")
        with SQLiteCostingUnitOfWork(self.path, write=True) as uow:
            assert uow.connection is not None
            repo = CategoryRepository(uow.connection)
            entry = _prepare(action, data, repo.catalog())
            if action == "delete" and entry["id"] in repo.used_keys():
                raise CostingConflict("成本单或历史修订已使用该类别，只能停用。")
            repo.persist(entry, action, actor)
            uow.commit()
            return entry
