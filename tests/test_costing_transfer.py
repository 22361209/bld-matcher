from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from copy import deepcopy
from io import BytesIO
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from app.modules.costing.domain import CostingConflict, CostingValidationError
from scripts.prepare_costing_baseline import build_baseline
from app.modules.costing.repository import initialize_costing_database
from app.modules.costing.service import CostingService
from app.modules.costing import transfer_codec, transfer_repository
from app.modules.costing.transfer_service import CostingTransferService, snapshot_digest


class CostingTransferTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.source = Path(self.temporary.name) / "source.sqlite3"
        self.target = Path(self.temporary.name) / "target.sqlite3"
        initialize_costing_database(self.source)
        initialize_costing_database(self.target)
        self.source_service = CostingService(self.source)
        self.target_service = CostingService(self.target)
        self.exporter = CostingTransferService(self.source)
        self.receiver = CostingTransferService(self.target)
        with sqlite3.connect(self.target) as conn:
            conn.execute("CREATE TABLE unrelated_products (id INTEGER PRIMARY KEY, value TEXT)")
            conn.execute("INSERT INTO unrelated_products VALUES (1, 'existing price')")
            conn.execute("""CREATE TABLE audit_logs (id INTEGER PRIMARY KEY, action TEXT NOT NULL,
                         target_type TEXT NOT NULL, target_key TEXT NOT NULL, actor TEXT, detail TEXT, created_at TEXT NOT NULL)""")

    def tearDown(self):
        self.temporary.cleanup()

    @staticmethod
    def sheet(code="KTESTLA", **overrides):
        return {"code": code, "kind": "arm", "name": "摆臂", "models": "车型 A",
                "items": [{"name": "材料", "amount": "100", "category": "焊接组件"}], **overrides}

    def compile(self, *sheets, references=None):
        return build_baseline(dict(batch="对账001", actor="原导入人", date="2026-12-01T08:00:00+08:00",
                                   sheets=list(sheets), references=references))

    def load_source(self, *sheets, references=None):
        snapshot = self.compile(*sheets, references=references)
        self.exporter.apply(snapshot, actor="管理员", expected_digest=snapshot["digest"])
        return next(r for r in snapshot["records"] if r["code"] == sheets[0]["code"])

    def test_carton_basis_replays_old_and_new_prices_without_accepting_mixed_totals(self):
        from app.modules.costing.business_sync import apply_costing, export_costing, preview_costing

        box = dict(name="箱", category="外包装", mode="package", unit_price="10", units_per_box="2", strap_rate="0.5")
        old = self.compile(self.sheet(items=[dict(category="焊接组件", name="本体", amount="10"), box],
                                      expected_net="15", expected_manufacturing="10"))
        # Freeze the old v8 result independently of the calculator under test.
        for row in (old["records"][0], old["revisions"][0]["after"]):
            row.pop("carton_basis", None)
            row["items"][1]["line_total"] = None
            row.update(calculated_cost="10", known_subtotal="10", effective_cost="10", net_cost="10",
                       minimum_tax_price="13.75", suggested_tax_price="13.75")
        old["digest"] = snapshot_digest(old)
        self.assertEqual(self.receiver.preview(old)["totals"][0]["minimum_tax_price"], "13.75")
        self.receiver.apply(old, actor="qa", expected_digest=old["digest"])
        key = old["records"][0]["id"]
        first = self.target_service.get(key)
        self.assertEqual(first["minimum_tax_price"], "13.75")
        self.assertEqual(self.target_service.preview({}, previous=first)["minimum_tax_price"], "20.63")
        self.assertEqual(self.receiver.export_snapshot(), old)
        saved = self.target_service.update(key, {}, expected_version=1, actor="qa")
        self.assertEqual((saved["minimum_tax_price"], saved["items"][1]["line_total"]), ("20.63", "5"))
        mixed = self.receiver.export_snapshot()
        self.assertEqual(mixed["revisions"][0], old["revisions"][0])
        incoming = transfer_codec.read_transfer(BytesIO(b"".join(transfer_codec.transfer_chunks(mixed))))
        self.exporter.apply(incoming, actor="qa", expected_digest=incoming["digest"])
        self.assertEqual(self.exporter.export_snapshot(), mixed)
        with closing(sqlite3.connect(self.source)) as db, db:
            self.assertEqual(export_costing(db)["digest"], mixed["digest"])
            self.assertEqual(preview_costing(db, incoming)["counts"]["unchanged"], 1)
            db.execute("BEGIN IMMEDIATE")
            for version, change in ((0, "mark"), (0, "total"), (1, "unmark"), (1, "unknown"), (1, "total")):
                bad = deepcopy(mixed)
                after = bad["revisions"][version]["after"]
                if change == "total":
                    after["items"][1]["line_total"] = "6"
                elif change == "unmark":
                    after.pop("carton_basis")
                else:
                    after["carton_basis"] = saved["carton_basis"] if change == "mark" else "unknown"
                bad = transfer_codec.read_transfer(BytesIO(b"".join(transfer_codec.transfer_chunks(bad))))
                bad["digest"] = snapshot_digest(bad)
                with self.subTest(version=version, change=change):
                    with self.assertRaises(CostingValidationError):
                        self.exporter.preview(bad)
                    with self.assertRaises(CostingValidationError):
                        apply_costing(db, bad, set())
            self.assertEqual(db.total_changes, 0)

    def test_only_archived_revisions_may_contain_an_approved_cost(self):
        for amount, minimum in (("80", "110"), ("0", "0")):
            with self.subTest(amount=amount):
                with self.assertRaises(CostingValidationError):
                    self.compile(self.sheet(approved_cost=amount, expected_net=amount, expected_manufacturing="100"))
                snapshot = self.compile(self.sheet(expected_net="100", expected_manufacturing="100"))
                for row in (snapshot["records"][0], snapshot["revisions"][0]["after"]):
                    row.update(approved_cost=amount, effective_cost=amount, net_cost=amount,
                               minimum_tax_price=minimum, suggested_tax_price=minimum)
                self.resign(snapshot)
                with self.assertRaisesRegex(CostingValidationError, "现行成本单"):
                    self.receiver.preview(snapshot)
                with self.assertRaisesRegex(CostingValidationError, "现行成本单"):
                    self.receiver.apply(snapshot, actor="接入", expected_digest=snapshot["digest"])
                self.assertEqual(self.target_service.list()["total"], 0)

    def seed(self):
        original = self.load_source(*(self.sheet(code, expected_net="100", expected_manufacturing="100")
                                      for code in ("KTESTLA", "KTESTRA")),
                                    references={"cartons": [{"code": "BOX", "unit_price": "4.50"}]})
        self.source_service.update(original["id"], {"suggested_tax_price_override": "142.1234", "remark": "确认价"},
                                   expected_version=1, actor="原修改人")
        return self.exporter.export_snapshot()

    @staticmethod
    def resign(snapshot):
        snapshot["digest"] = snapshot_digest(snapshot)
        return snapshot

    def apply(self, snapshot):
        return self.receiver.apply(snapshot, actor="当前管理员", expected_digest=snapshot["digest"])

    def test_preserves_ids_versions_sources_history_references_and_manual_price(self):
        snapshot = self.seed()
        before = deepcopy(snapshot)
        preview = self.receiver.preview(snapshot)
        self.assertEqual((preview["records"], preview["revisions"], preview["items"]), (2, 3, 2))
        self.assertFalse(preview["already_imported"])
        self.assertEqual(self.target_service.list()["total"], 0)
        self.assertEqual(self.apply(snapshot), preview)
        self.assertEqual(snapshot, before)
        self.assertEqual(CostingTransferService(self.target).export_snapshot(), snapshot)
        edited = next(row for row in snapshot["records"] if row["version"] == 2)
        self.assertEqual(self.target_service.get(edited["id"])["suggested_tax_price"], "142.1234")
        with sqlite3.connect(self.target) as conn:
            self.assertEqual(conn.execute("SELECT value FROM unrelated_products").fetchone(), ("existing price",))
            audit = conn.execute("SELECT action,target_type,target_key,actor FROM audit_logs").fetchone()
        self.assertEqual(audit, ("接入规范成本资料", "costing_transfer", snapshot["digest"], "当前管理员"))

    def test_custom_category_is_validated_and_survives_without_local_directory_rows(self):
        fields = {"category": "定制硫化", "category_id": "b" * 32, "category_group": "衬套组件"}
        self.load_source(self.sheet(items=[{"name": "人工", "amount": "8", **fields}], expected_net=8, expected_manufacturing=8))
        snapshot = self.exporter.export_snapshot()
        self.assertEqual(snapshot["format_version"], 8)
        for key, invalid in (("category_id", None), ("category_id", " " + "f" * 32), ("category_id", "G" * 32),
                             ("category_group", None), ("category_group", "未定义"), ("category_group", " 成品总装"),
                             ("category", "   "), ("category", "外 包装"), ("category", "运")):
            with self.subTest(key=key, invalid=invalid):
                altered = deepcopy(snapshot)
                for record in (altered["records"][0], altered["revisions"][0]["after"]):
                    if invalid is None:
                        del record["items"][0][key]
                    else:
                        record["items"][0][key] = invalid
                with self.assertRaises(CostingValidationError):
                    self.receiver.preview(self.resign(altered))
        with self.assertRaisesRegex(CostingValidationError, "版本"):
            self.receiver.preview(self.resign({**snapshot, "format_version": 4}))
        self.apply(snapshot)
        self.assertEqual(self.receiver.export_snapshot(), snapshot)
        with sqlite3.connect(self.target) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM costing_line_categories").fetchone()[0], 0)

    def test_preserve_bushing_history_after_type_change(self):
        item = {"name": "已登记零件", "amount": "2", "category": "衬套组件"}
        original = self.source_service.create(self.sheet(kind="bushing", items=[item]), actor="fixture")
        latest = self.source_service.update(original["id"], {"kind": "arm"}, actor="fixture", expected_version=1)
        self.assertEqual(latest["kind"], "arm")
        snapshot = self.exporter.export_snapshot()
        self.assertEqual(snapshot["format_version"], 8)
        self.apply(snapshot)
        self.assertEqual(self.receiver.export_snapshot(), snapshot)

    def test_imported_category_preserves_its_group_when_a_local_name_is_reused(self):
        from app.modules.costing.category_service import CategoryService

        line = {"name": "管件", "amount": "8", "category": "专用工序", "category_id": "b" * 32,
                "category_group": "衬套组件"}
        original = self.load_source(self.sheet("K301LA", items=[line], expected_net=8, expected_manufacturing=8))
        self.apply(self.exporter.export_snapshot())
        directory = CategoryService(self.target)
        directory.change("create", {"name": "专用工序", "group_key": "球头组件"}, actor="qa")
        disabled = directory.change("disable", {"id": "衬套组件", "version": 1}, actor="qa")
        current = self.target_service.update(original["id"], {"remark": "核对"}, expected_version=1, actor="qa")
        self.assertEqual(current["items"], original["items"])
        self.assertEqual(self.target_service.list()["total"], 1)
        enabled = directory.change("enable", disabled, actor="qa")
        directory.change("update", {**enabled, "name": "衬套工序", "keywords": ""}, actor="qa")
        incoming = self.target_service.get(original["id"])
        self.assertEqual(incoming["items"][0]["category_id"], line["category_id"])
        self.assertEqual(incoming["items"][0]["category_group"], line["category_group"])
        self.assertEqual(self.receiver.export_snapshot()["revisions"][0]["after"]["items"], original["items"])

    def test_transient_category_selections_are_rejected_even_in_old_revisions(self):
        from app.modules.costing.business_sync import validate_costing

        snapshot = self.seed()
        for key, value in (("category_key", "焊接组件"), ("category_version", 1)):
            with self.subTest(key=key):
                dirty = deepcopy(snapshot)
                revision = next(row for row in dirty["revisions"] if row["version"] == 2)
                first = next(row for row in dirty["revisions"] if row["version"] == 1
                             and row["record_id"] == revision["record_id"])
                for record in (revision["before"], first["after"]):
                    record["items"][0][key] = value
                self.resign(dirty)
                for operation in (self.receiver.preview, self.apply, validate_costing):
                    with self.assertRaisesRegex(CostingValidationError, "规范"):
                        operation(dirty)
                self.assertEqual(self.target_service.list()["total"], 0)

    def test_reviewed_baseline_resolves_explicit_children_only_and_reconciles_both_totals(self):
        child = self.sheet("B1", kind="ball", expected_net=16, expected_manufacturing="12.5", items=[
            dict(category="球头组件", name="球头", amount="12.5"),
            dict(category="外包装", name="纸箱", mode="estimate", amount="1.2"),
            dict(category="成品运费", name="发运", mode="estimate", amount="1.8"),
            dict(category="包装公共工费", name="包装工费", amount=".5")])
        parent = self.sheet("A1", expected_net=26, expected_manufacturing=26, items=[
            dict(category="球头组件", name="球头", mode="unit", component=True, product_code="B1", quantity=2),
            dict(category="球头组件", name="球头", mode="estimate", product_code="B1", amount=1)])
        snapshot = self.compile(parent, child)
        self.assertEqual(self.compile(parent, child), snapshot)
        self.apply(snapshot)
        self.assertTrue(self.apply(snapshot)["already_imported"])
        entry = next(r for r in snapshot["records"] if r["code"] == "A1")
        chosen, estimate = self.target_service.get(entry["id"])["items"]
        self.assertEqual((chosen["unit_price"], chosen["line_total"]), ("12.5", "25"))
        self.assertNotIn("cost_source", estimate)
        for changes in (dict(expected_net=25), dict(expected_manufacturing=25), dict(peer_code="B"),
                        dict(items=[dict(parent["items"][0], product_code="X1")]),
                        dict(items=[dict(parent["items"][0], product_code="A1")])):
            with self.subTest(changes=changes), self.assertRaises(CostingValidationError):
                self.compile({**parent, **changes}, child)

    def test_roundtrip_and_rejection_of_noncanonical_source_and_understated_version(self):
        source = {"kind": "tube", "id": "a" * 32, "code": "KA110", "supplier_id": "", "origin": "e" * 32}
        row = {"name": "管件", "mode": "unit", "product_code": "KA110", "quantity": "2", "unit_price": "1.25",
               "cost_source": source, "category": "专用管", "category_id": "d" * 32, "category_group": "衬套组件"}
        created = self.load_source(self.sheet(items=[row], expected_net="2.5", expected_manufacturing="2.5"))
        snapshot = self.exporter.export_snapshot()
        self.assertEqual(snapshot["format_version"], 8)
        self.assertEqual(snapshot["records"][0]["items"][0]["cost_source"], source)
        for invalid in (None, {}, {**source, "id": " " + source["id"]}, {**source, "code": "OTHER"},
                        {**source, "supplier_id": "wrong"}, {**source, "extra": "field"}):
            with self.subTest(invalid=invalid):
                altered = deepcopy(snapshot)
                for record in (altered["records"][0], altered["revisions"][0]["after"]):
                    record["items"][0]["cost_source"] = invalid
                with self.assertRaises(CostingValidationError):
                    self.apply(self.resign(altered))
        with self.assertRaisesRegex(CostingValidationError, "版本"):
            self.receiver.preview(self.resign({**snapshot, "format_version": 5}))
        self.source_service.update(created["id"], {"items": []}, expected_version=1, actor="qa")
        history = self.exporter.export_snapshot()
        self.assertEqual(history["format_version"], 8)
        self.assertEqual(self.target_service.list()["total"], 0)
        self.apply(history)
        self.assertEqual(self.receiver.export_snapshot(), history)

    def test_group_cannot_change_within_a_sheet_across_sheets_or_across_revisions(self):
        item = {"name": "焊接工费", "amount": "8", "category": "支架", "category_id": "d" * 32,
                "category_group": "衬套组件"}
        first = self.load_source(self.sheet("A", items=[item, item], expected_net=16, expected_manufacturing=16),
                                 self.sheet("B", items=[{**item, "category": "改名后的支架"}],
                                            expected_net=8, expected_manufacturing=8))
        self.source_service.update(first["id"], {"remark": "调整说明"}, expected_version=1, actor="fixture")
        good = self.exporter.export_snapshot()
        self.assertEqual(self.receiver.preview(good)["records"], 2)
        for scope in ("same-sheet", "other-sheet", "older-revision"):
            with self.subTest(scope=scope):
                bad = deepcopy(good)
                sheets = [*bad["records"], *(row["after"] for row in bad["revisions"]),
                          *(row["before"] for row in bad["revisions"] if row["before"])]
                for sheet in sheets:
                    if scope == "same-sheet" and sheet["code"] == "A":
                        sheet["items"][1]["category_group"] = "焊接组件"
                    if scope == "other-sheet" and sheet["code"] == "B":
                        sheet["items"][0]["category_group"] = "焊接组件"
                    if scope == "older-revision" and sheet["code"] == "A" and sheet["version"] == 1:
                        for line in sheet["items"]:
                            line["category_group"] = "焊接组件"
                self.resign(bad)
                for operation in (self.receiver.preview, self.apply):
                    with self.assertRaisesRegex(CostingValidationError, "报价归属"):
                        operation(bad)
                self.assertEqual(self.target_service.list()["total"], 0)
        self.apply(good)
        self.assertEqual(self.receiver.export_snapshot(), good)

    def test_rechecks_disabled_local_category_after_preview_before_restoring_any_rows(self):
        item = {"name": "支架", "amount": "8", "category": "支架组", "category_id": "d" * 32,
                "category_group": "衬套组件"}
        self.load_source(self.sheet(items=[item], expected_net=8, expected_manufacturing=8))
        snapshot = self.exporter.export_snapshot()
        self.assertTrue(self.receiver.preview(snapshot)["can_apply"])
        with sqlite3.connect(self.target) as db:
            db.execute("INSERT INTO costing_line_categories VALUES (?, '旧名称', '球头组件', '[]', 0, 2)",
                       (item["category_id"],))
        for operation in (self.apply, self.receiver.preview):
            with self.assertRaisesRegex(CostingValidationError, "报价归属"):
                operation(snapshot)
        with sqlite3.connect(self.target) as db:
            for table in ("costing_records", "costing_revisions", "audit_logs"):
                self.assertEqual(db.execute(f"SELECT count(*) FROM {table}").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT name, group_key, active FROM costing_line_categories").fetchone(),
                             ("旧名称", "球头组件", 0))

    def test_reviewed_recurring_carton_fraction_only_rounds_the_reconciliation_amount(self):
        sheet = self.sheet(items=[dict(category="焊接组件", name="主板", amount="12.5"),
                                  dict(category="外包装", name="纸箱", mode="package", unit_price=1,
                                       strap_rate=0, units_per_box=3)],
                           expected_net="12.833333333333333333", expected_manufacturing="12.50")
        saved, = self.compile(sheet)["records"]
        self.assertTrue(saved["net_cost"].startswith("12.83333333333333333333"))
        self.assertEqual(saved["minimum_tax_price"], "17.65")
        with self.assertRaisesRegex(CostingValidationError, "复算"):
            self.compile({**sheet, "expected_net": "12.833333333333333334"})

    def test_exact_carton_subtotal_roundtrips_and_rejects_old_rounding(self):
        items = [{"name": "主板", "amount": "80", "category": "焊接组件"}] + [
            dict(name="纸箱", category="外包装", mode="package", unit_price="2", units_per_box="3", strap_rate="0")
            for _ in range(3)
        ]
        sheet = self.sheet(items=items, scrap_mode="auto")
        saved = self.source_service.create(sheet, actor="维护")
        for row in (self.source_service.preview(sheet), saved, self.source_service.get(saved["id"]),
                    self.source_service.list(summary_only=True)["records"][0]):
            self.assertEqual((row["minimum_tax_price"], row["suggested_tax_price"]), ("112.75", "112.75"))
        current = self.exporter.export_snapshot()
        self.assertEqual(self.receiver.preview(current)["records"], 1)
        old = deepcopy(current)
        for row in (old["records"][0], old["revisions"][0]["after"]):
            for key in ("known_subtotal", "calculated_cost", "effective_cost", "net_cost"):
                row[key] = "82." + "0" * 97 + "1"
            row.update(minimum_tax_price="112.76", suggested_tax_price="112.76")
        with self.assertRaisesRegex(CostingValidationError, "复算"):
            self.receiver.preview(self.resign(old))

    def test_snapshot_rejects_forged_sale_price_and_missing_override_even_with_valid_digest(self):
        for key in ("minimum_tax_price", "suggested_tax_price_override"):
            snapshot = self.seed() if key == "minimum_tax_price" else self.exporter.export_snapshot()
            for record in snapshot["records"] + [r["after"] for r in snapshot["revisions"]]:
                if key == "minimum_tax_price":
                    record[key] = "125"
                else:
                    record.pop(key)
            with self.assertRaisesRegex(CostingValidationError, "复算"):
                self.apply(self.resign(snapshot))
        self.assertEqual(self.target_service.list()["total"], 0)

    def test_repeat_and_concurrent_apply_are_idempotent_without_duplicate_audit(self):
        snapshot = self.seed()
        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(lambda _: self.apply(snapshot), range(2)))
        self.assertEqual(sorted(row["already_imported"] for row in results), [False, True])
        self.assertTrue(self.receiver.preview(snapshot)["already_imported"])
        self.assertTrue(self.apply(snapshot)["already_imported"])
        with sqlite3.connect(self.target) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM audit_logs").fetchone()[0], 1)

    def test_partial_existing_or_changed_target_is_never_overwritten(self):
        snapshot = self.seed()
        existing = self.target_service.create(self.sheet(), actor="目标原用户")
        for operation in (self.receiver.preview, self.apply):
            with self.assertRaises(CostingConflict):
                operation(snapshot)
        self.assertEqual(self.target_service.get(existing["id"]), existing)
        self.assertEqual(self.target_service.list()["total"], 1)

    def test_changed_after_transfer_cannot_be_replaced_by_old_package(self):
        snapshot = self.seed()
        self.apply(snapshot)
        original = snapshot["records"][0]
        changed = self.target_service.update(original["id"], {"remark": "正式新内容"},
                                             expected_version=original["version"], actor="正式用户")
        with self.assertRaises(CostingConflict):
            self.apply(snapshot)
        self.assertEqual(self.target_service.get(changed["id"]), changed)

    def test_changed_digest_or_unapproved_digest_is_rejected(self):
        snapshot = self.seed()
        tampered = deepcopy(snapshot)
        tampered["references"]["cartons"][0]["unit_price"] = "99"
        with self.assertRaises(CostingValidationError):
            self.apply(tampered)
        with self.assertRaises(CostingConflict):
            self.receiver.apply(snapshot, actor="管理员", expected_digest="0" * 64)
        with self.assertRaises(CostingConflict):
            self.receiver.apply(snapshot, actor="管理员", expected_digest="无效")
        self.assertEqual(self.target_service.list()["total"], 0)

    def test_invalid_shapes_and_record_metadata_are_validation_errors(self):
        snapshot = self.seed()
        invalid = []
        for key, value in (("format_version", True), ("records", {}), ("revisions", []), ("references", [])):
            item = deepcopy(snapshot)
            item[key] = value
            invalid.append(item)
        for key, value in (("id", "../path"), ("version", True), ("code", "K BAD"), ("updated_at", "yesterday"),
                           ("source", []), ("status", {}), ("net_cost", "Infinity"), ("net_cost", "3000000000000"),
                           ("issues", "wrong")):
            item = deepcopy(snapshot)
            item["records"][0][key] = value
            invalid.append(item)
        for item in invalid:
            with self.subTest(item=item), self.assertRaises(CostingValidationError):
                self.receiver.preview(item)
        self.assertEqual(self.target_service.list()["total"], 0)

    def test_revision_relation_chain_and_last_snapshot_are_checked(self):
        snapshot = self.seed()
        for field, value in (("record_id", "f" * 32), ("version", 99), ("actor", "伪造"), ("action", []), ("before", {})):
            item = deepcopy(snapshot)
            item["revisions"][0][field] = value
            self.resign(item)
            with self.subTest(field=field), self.assertRaises(CostingValidationError):
                self.apply(item)
        item = deepcopy(snapshot)
        item["records"][0]["remark"] = "与最后修订不一致"
        self.resign(item)
        with self.assertRaises(CostingValidationError):
            self.apply(item)

    def test_editor_consumed_item_issues_and_reference_options_are_validated(self):
        snapshot = self.seed()
        for invalid_issues in ("not a list", {}, [None]):
            corrupted = deepcopy(snapshot)
            all_records = corrupted["records"] + [record for revision in corrupted["revisions"]
                                                   for record in (revision["before"], revision["after"]) if record is not None]
            for record in all_records:
                record["items"][0]["issues"] = invalid_issues
            self.resign(corrupted)
            with self.subTest(issues=invalid_issues), self.assertRaises(CostingValidationError):
                self.apply(corrupted)
        for field in ("rates", "cartons"):
            corrupted = deepcopy(snapshot)
            corrupted["references"][field] = [None]
            self.resign(corrupted)
            with self.subTest(reference=field), self.assertRaises(CostingValidationError):
                self.apply(corrupted)
        self.assertEqual(self.target_service.list()["total"], 0)

    def test_existing_null_reference_row_is_not_treated_as_empty_target(self):
        snapshot = self.seed()
        with sqlite3.connect(self.target) as conn:
            conn.execute("INSERT INTO costing_reference_data VALUES ('workbook', 'null')")
        for operation in (self.receiver.preview, self.apply):
            with self.assertRaises(CostingValidationError):
                operation(snapshot)
        with sqlite3.connect(self.target) as conn:
            self.assertEqual(conn.execute("SELECT payload_json FROM costing_reference_data").fetchone()[0], "null")
        self.assertEqual(self.target_service.list()["total"], 0)
        item = deepcopy(snapshot)
        item["revisions"].pop()
        self.resign(item)
        with self.assertRaises(CostingValidationError):
            self.apply(item)

    def test_audit_failure_rolls_back_all_records_revisions_and_references(self):
        snapshot = self.seed()
        with patch.object(transfer_repository, "log_event", side_effect=RuntimeError("audit failed")):
            with self.assertRaisesRegex(RuntimeError, "audit failed"):
                self.apply(snapshot)
        self.assertEqual(self.target_service.list()["total"], 0)
        with sqlite3.connect(self.target) as conn:
            for table in ("costing_records", "costing_revisions", "costing_reference_data", "audit_logs"):
                self.assertEqual(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0], 0)

    def test_size_nonfinite_values_and_missing_actor_are_rejected(self):
        snapshot = self.seed()
        with patch.object(transfer_codec, "MAX_ROW_BYTES", 10):
            with self.assertRaises(CostingValidationError):
                self.apply(snapshot)
        corrupted = deepcopy(snapshot)
        corrupted["references"]["invalid"] = float("nan")
        with self.assertRaises(CostingValidationError):
            self.apply(corrupted)
        with self.assertRaises(CostingValidationError):
            self.receiver.apply(snapshot, actor=" ", expected_digest=snapshot["digest"])

    def test_reference_presence_is_preserved_and_reference_only_target_is_not_empty(self):
        self.source_service.create(self.sheet(), actor="test")
        snapshot = self.exporter.export_snapshot()
        self.assertIsNone(snapshot["references"])
        self.apply(snapshot)
        self.assertIsNone(CostingTransferService(self.target).export_snapshot()["references"])
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "reference-only.sqlite3"
            initialize_costing_database(path)
            with sqlite3.connect(path) as conn:
                conn.execute("INSERT INTO costing_reference_data VALUES ('workbook', '{}')")
            with self.assertRaises(CostingConflict):
                CostingTransferService(path).preview(snapshot)

    def test_export_checks_index_payload_consistency_and_does_not_initialize_missing_database(self):
        self.source_service.create(self.sheet(), actor="test")
        with sqlite3.connect(self.source) as conn:
            conn.execute("UPDATE costing_records SET code='MISMATCH'")
        with self.assertRaises(CostingValidationError):
            self.exporter.export_snapshot()
        missing = Path(self.temporary.name) / "missing.sqlite3"
        with self.assertRaises(sqlite3.OperationalError):
            CostingTransferService(missing).export_snapshot()
        self.assertFalse(missing.exists())

    def test_order_changes_do_not_change_digest_or_idempotence(self):
        snapshot = self.seed()
        shuffled = deepcopy(snapshot)
        shuffled["records"].reverse()
        shuffled["revisions"].reverse()
        self.assertEqual(snapshot_digest(shuffled), snapshot["digest"])
        self.apply(shuffled)
        self.assertTrue(self.apply(snapshot)["already_imported"])
        self.assertEqual(json.loads(json.dumps(snapshot)), CostingTransferService(self.target).export_snapshot())
