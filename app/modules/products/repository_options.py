from __future__ import annotations

from .domain import ProductOptionValue
from .option_editor import OptionSnapshot, add_bilingual_option, save_category
from .option_labels import stable_key
from .option_values import (
    add_option_value,
    begin_option_value_write,
    delete_option_value,
    get_option_value,
    list_option_values,
    option_value_exists,
    rename_option_value,
    write_option_sort_orders,
)
from .repository_context import ProductRepositoryContext


class ProductOptionRepositoryMixin(ProductRepositoryContext):
    def option_data(self, *, managing: bool) -> dict:
        if not self.connection.in_transaction:
            self.connection.execute("BEGIN")
        return OptionSnapshot(self.connection, managing=managing).payload()

    def save_bilingual_options(
        self, kind: str, revision: str, rows: list[dict], deleted_ids: list[int], *, actor: str,
    ) -> dict:
        self.begin_option_value_write()
        snapshot = OptionSnapshot(self.connection, managing=True)
        snapshot.check(revision)
        detail = save_category(self.connection, snapshot, kind, rows, deleted_ids)
        self._log_event(self.connection, "维护双语产品基础信息", "product_option_value", kind, detail, actor=actor)
        return self.option_data(managing=True)

    def quick_option(self, kind: str, revision: str, en: str, zh: str, *, actor: str) -> tuple[dict, int]:
        self.begin_option_value_write()
        snapshot = OptionSnapshot(self.connection, managing=False)
        snapshot.check(revision)
        oid = add_bilingual_option(self.connection, snapshot, kind, en, zh)
        self._log_event(
            self.connection, "新增双语产品选项", "product_option_value", f"{kind}:{oid}", f"{en} / {zh}", actor=actor,
        )
        return self.option_data(managing=False), oid

    def begin_option_value_write(self) -> None:
        begin_option_value_write(self.connection)

    def option_values(self) -> list[ProductOptionValue]:
        return list_option_values(self.connection)

    def get_option_value(self, option_id: int) -> ProductOptionValue | None:
        return get_option_value(self.connection, option_id)

    def option_value_exists(self, kind: str, value: str, *, exclude_id: int | None = None) -> bool:
        return option_value_exists(self.connection, kind, value, exclude_id=exclude_id)

    def add_option_value(self, kind: str, value: str, *, actor: str) -> bool:
        created = add_option_value(self.connection, kind, value)
        if created:
            self._log_event(
                self.connection,
                "新增产品候选值",
                "product_option_value",
                f"{kind}:{value}",
                "",
                actor=actor,
            )
        return created

    def rename_option_value(self, option_id: int, value: str, *, actor: str) -> ProductOptionValue | None:
        current = get_option_value(self.connection, option_id)
        if current is None:
            return None
        snapshot = OptionSnapshot(self.connection, managing=True)
        opt = snapshot.by_id[option_id]
        if opt.confirmed or opt.merged_into or not opt.active:
            raise ValueError("请在双语基础信息中核对后改名。")
        if stable_key(current.kind, value) != opt.value:
            snapshot.allow_delete(option_id)
        rename_option_value(self.connection, option_id, value)
        self._log_event(
            self.connection,
            "改名产品候选值",
            "product_option_value",
            f"{current.kind}:{value}",
            f"{current.value} -> {value}",
            actor=actor,
        )
        return get_option_value(self.connection, option_id)

    def delete_option_value(self, option_id: int, *, actor: str) -> ProductOptionValue | None:
        self.begin_option_value_write()
        current = get_option_value(self.connection, option_id)
        if current is None:
            return None
        OptionSnapshot(self.connection, managing=True).allow_delete(option_id)
        delete_option_value(self.connection, option_id)
        self._log_event(
            self.connection,
            "删除产品候选值",
            "product_option_value",
            f"{current.kind}:{current.value}",
            "",
            actor=actor,
        )
        return current

    def move_option_value(self, option_id: int, direction: str, *, actor: str) -> ProductOptionValue | None:
        self.begin_option_value_write()
        current = get_option_value(self.connection, option_id)
        if current is None or direction not in ("up", "down"):
            return None
        siblings = [option for option in self.option_values() if option.kind == current.kind]
        index = next((position for position, option in enumerate(siblings) if option.id == option_id), None)
        if index is None:
            return None
        neighbor = index - 1 if direction == "up" else index + 1
        if neighbor < 0 or neighbor >= len(siblings):
            return current
        siblings[index], siblings[neighbor] = siblings[neighbor], siblings[index]
        write_option_sort_orders(self.connection, current.kind, [option.id for option in siblings])
        self._log_event(
            self.connection,
            "调整产品候选值顺序",
            "product_option_value",
            f"{current.kind}:{current.value}",
            f"{'上移' if direction == 'up' else '下移'}到第 {neighbor + 1} 位",
            actor=actor,
        )
        return get_option_value(self.connection, option_id)
