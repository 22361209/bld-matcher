"""Maintain local steel prices independently of existing cost sheets."""
from __future__ import annotations

import hashlib
import json

from app.modules.materials.costing_grades import MATERIAL_GRADES

from .grade_rates import append_grade_rate, current_rate, read_grade_rates, recent_rates
from .repository import SQLiteCostingUnitOfWork
from .service import CostingService, _timestamp
from .values import CostingConflict, CostingValidationError, decimal_text, number, text


class MaterialPriceService:
    def __init__(self, costing: CostingService):
        self.costing = costing

    @staticmethod
    def request(grade, price):
        grade = text(grade, "原材料牌号", 120).upper()
        price = number(price, "unit_price")
        if grade not in MATERIAL_GRADES or price is None:
            raise CostingValidationError("请选择材料牌号并填写新单价（元/kg）。")
        return {"grade": grade, "price": decimal_text(price)}

    def catalog(self):
        with SQLiteCostingUnitOfWork(self.costing.db_path) as work:
            assert work.connection is not None
            return {"grades": MATERIAL_GRADES, "rates": read_grade_rates(work.connection),
                    "history": recent_rates(work.connection)}

    def _plan(self, connection, change):
        validated = self.request(change.get("grade"), change.get("price"))
        version, previous = current_rate(connection, validated["grade"])
        # Include the history ID so that a changed and then restored price invalidates a stale preview.
        data = json.dumps([validated, version, previous], sort_keys=True)
        return {**validated, "previous": previous, "changed": validated["price"] != previous,
                "digest": hashlib.sha256(data.encode()).hexdigest()}

    def preview(self, change):
        with SQLiteCostingUnitOfWork(self.costing.db_path) as work:
            assert work.connection is not None
            return self._plan(work.connection, change)

    def apply(self, change, digest, *, actor, transaction=None):
        actor = self.costing._actor(actor)
        with SQLiteCostingUnitOfWork(self.costing.db_path, write=True, transaction=transaction) as work:
            assert work.connection is not None
            result = self._plan(work.connection, change)
            if digest != result["digest"] or not result["changed"]:
                raise CostingConflict("该牌号单价已变化或已保存，请重新核对。")
            append_grade_rate(work.connection, result["grade"], result["price"], result["previous"],
                              actor=actor, created_at=_timestamp())
            work.commit()
        return result
