from __future__ import annotations

import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from app.modules.costing import repository as costing_repository
from app.modules.costing.domain import (
    MAX_REFERENCE_BYTES, CostingConflict, CostingNotFound, CostingValidationError, reference_snapshot, source_snapshot,
)
from app.modules.costing.repository import initialize_costing_database
from app.modules.costing.service import CostingService


class CostingServiceTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "costs.sqlite3"
        initialize_costing_database(self.path)
        self.service = CostingService(self.path)

    def tearDown(self):
        self.tmp.cleanup()

    @staticmethod
    def sheet(code="Q8001", **overrides):
        return {"code": code, "kind": "ball", "name": "球头", "models": "ix35",
                "items": [{"category": "球头组件", "name": "螺栓", "mode": "unit", "unit_price": "0.25", "quantity": "3"},
                          {"category": "球头组件", "name": "其余已核定明细", "mode": "fixed", "amount": "9.97"}], **overrides}

    def test_real_change_persists_and_copy_stays_independent(self):
        original = self.service.create(self.sheet(), actor="lin")
        self.assertEqual(original["calculated_cost"], "10.72")
        draft, code = self.service.copy_draft(original["id"], self.service.category_catalog())
        self.assertEqual(code, original["code"])
        copied = self.service.create({**draft, "code": "Q8001-COPY"}, actor="lin", source="copy")
        items = original["items"]
        items[0]["unit_price"] = "0.30"
        after = self.service.update(original["id"], {"items": items}, expected_version=1, actor="lin")
        reopened = CostingService(self.path).get(original["id"])
        self.assertEqual(after, reopened)
        self.assertEqual(reopened["calculated_cost"], "10.87")
        self.assertEqual(self.service.get(copied["id"])["calculated_cost"], "10.72")
        self.assertNotEqual(copied["items"][0]["id"], original["items"][0]["id"])
        history = self.service.revisions(original["id"])
        self.assertEqual([row["action"] for row in history], ["update", "create"])
        self.assertEqual(history[0]["before"]["calculated_cost"], "10.72")
        self.assertEqual(history[0]["after"]["calculated_cost"], "10.87")
        self.assertEqual(history[0]["actor"], "lin")

    def test_duplicate_code_and_rename_cannot_overwrite_existing_cost(self):
        original = self.service.create(self.sheet(), actor="lin")
        with self.assertRaises(CostingConflict):
            self.service.create(self.sheet("q8001"), actor="lin")
        second = self.service.create(self.sheet("Q8002"), actor="lin")
        with self.assertRaises(CostingConflict):
            self.service.update(second["id"], {"code": "Q8001"}, expected_version=1, actor="lin")
        self.assertEqual(self.service.get(original["id"]), original)
        self.assertEqual(self.service.get(second["id"]), second)

    def test_two_editors_cannot_silently_overwrite(self):
        original = self.service.create(self.sheet(), actor="lin")

        def edit(remark):
            try:
                return self.service.update(original["id"], {"remark": remark}, expected_version=1, actor=remark)
            except CostingConflict as exc:
                return exc

        with ThreadPoolExecutor(max_workers=2) as executor:
            outcomes = list(executor.map(edit, ["first", "second"]))
        self.assertEqual(sum(isinstance(value, CostingConflict) for value in outcomes), 1)
        self.assertEqual(self.service.get(original["id"])["version"], 2)
        self.assertEqual(len(self.service.revisions(original["id"])), 2)

    def test_revision_failure_rolls_back_both_create_and_update(self):
        original = self.service.create(self.sheet(), actor="lin")
        # Web fixtures can reload app modules; patch the class captured by this
        # service rather than resolving a newer copy through sys.modules.
        with patch.object(costing_repository.SQLiteCostingRepository, "add_revision", side_effect=RuntimeError("audit")):
            with self.assertRaisesRegex(RuntimeError, "audit"):
                self.service.create(self.sheet("QNEW"), actor="lin")
            with self.assertRaisesRegex(RuntimeError, "audit"):
                self.service.update(original["id"], {"remark": "must rollback"}, expected_version=1, actor="lin")
        self.assertEqual(self.service.list()["total"], 1)
        self.assertEqual(self.service.get(original["id"]), original)

    def test_current_reference_and_source_limits_are_checked_independently(self):
        rows = {"cartons": [{"code": "BOX", "unit_price": "4.5"}], "source_rows": "参考" * 70_000}
        self.assertEqual(reference_snapshot(rows), rows)
        with self.assertRaisesRegex(CostingValidationError, "8 MiB"):
            reference_snapshot({"source_rows": "中" * (MAX_REFERENCE_BYTES // 3 + 1)})
        with self.assertRaisesRegex(CostingValidationError, "来源资料过大"):
            source_snapshot({"raw": "x" * 128_001})
        with self.assertRaisesRegex(CostingValidationError, "参考资料格式无效"):
            reference_snapshot({"price": float("nan")})

    def test_attribution_and_source_snapshots_cannot_be_forged_on_create_or_update(self):
        raw = self.sheet(source_info={"forged": True})
        raw["items"][0]["source_info"] = {"forged": True}
        with self.assertRaises(CostingValidationError):
            self.service.create(raw, actor="trusted", source="excel")
        original = self.service.create(raw, actor="trusted")
        self.assertEqual(original["source_info"], {})
        self.assertEqual(original["items"][0]["source_info"], {})
        items = original["items"]
        items[0]["source_info"] = {"forged": True}
        after = self.service.update(original["id"], {
            "items": items, "created_by": "spoof", "updated_by": "spoof", "source": "api",
            "source_info": {"forged": True},
        }, expected_version=1, actor="real-editor")
        self.assertEqual(after["created_by"], "trusted")
        self.assertEqual(after["updated_by"], "real-editor")
        self.assertEqual(after["source"], "manual")
        self.assertEqual(after["source_info"], {})
        self.assertEqual(after["items"][0]["source_info"], {})

    def test_search_pagination_drafts_and_empty_result(self):
        for code in ("K_01", "KX01", "K_02"):
            self.service.create(self.sheet(code), actor="lin")
        draft = self.service.create(self.sheet("DRAFT", items=[]), actor="lin")
        self.assertEqual(self.service.list(q="_")["total"], 2)
        page = self.service.list(page=99, page_size=2, sort="code")
        self.assertEqual((page["page"], page["pages"], page["total"]), (2, 2, 4))
        self.assertEqual(self.service.list(status="draft")["records"][0]["id"], draft["id"])
        self.assertEqual(self.service.list(q="不存在")["records"], [])
        with self.assertRaises(CostingNotFound):
            self.service.get("missing")

    def test_initialization_is_explicit_idempotent_and_rejects_other_databases(self):
        original = self.service.create(self.sheet(), actor="lin")
        initialize_costing_database(self.path)
        self.assertEqual(self.service.get(original["id"]), original)
        foreign = Path(self.tmp.name) / "unrelated.sqlite3"
        with sqlite3.connect(foreign) as conn:
            conn.execute("CREATE TABLE products(id INTEGER)")
        with self.assertRaisesRegex(ValueError, "独立"):
            initialize_costing_database(foreign)
        with sqlite3.connect(foreign) as conn:
            self.assertEqual(conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall(), [("products",)])
        absent = Path(self.tmp.name) / "absent.sqlite3"
        service = CostingService(absent)
        self.assertFalse(absent.exists())
        with self.assertRaises(sqlite3.OperationalError):
            service.list()
        self.assertFalse(absent.exists())

    def test_interrupted_initialization_rolls_back_schema_and_is_retryable(self):
        path = Path(self.tmp.name) / "interrupted.sqlite3"
        real_connect = sqlite3.connect

        class FailingConnection(sqlite3.Connection):
            def execute(self, sql, parameters=()):
                if sql.startswith("INSERT INTO costing_schema"):
                    raise RuntimeError("simulated interruption")
                return super().execute(sql, parameters)

        with patch.object(costing_repository.sqlite3, "connect",
                   side_effect=lambda filename: real_connect(filename, factory=FailingConnection)):
            with self.assertRaisesRegex(RuntimeError, "interruption"):
                initialize_costing_database(path)
        with real_connect(path) as conn:
            self.assertEqual(conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall(), [])
        initialize_costing_database(path)
        self.assertEqual(CostingService(path).list()["total"], 0)


if __name__ == "__main__":
    unittest.main()
