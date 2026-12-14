from contextlib import closing
from copy import deepcopy
from pathlib import Path
import sqlite3
import tempfile
import unittest

from app.modules.costing.business_sync import apply_costing, costing_state, export_costing, preview_costing, validate_costing
from app.modules.costing.component_usage import component_origin
from app.modules.costing.domain import CostingValidationError, calculate_cost
from app.modules.costing.repository import SQLiteCostingRepository, initialize_costing_database
from app.modules.costing.service import CostingService
from app.modules.costing.transfer_service import CostingTransferService, snapshot_digest
from scripts.prepare_costing_baseline import build_baseline


class CostingBusinessSyncTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.source = Path(temporary.name) / "source.sqlite3"
        self.target = Path(temporary.name) / "target.sqlite3"
        for path in (self.source, self.target):
            initialize_costing_database(path)

    @staticmethod
    def create(path, code):
        return CostingService(path).create({"code": code, "items": [
            {"name": "测试件", "category": "球头组件", "product_code": "0007", "spec": "10×20",
              "material_attribute": "外购", "amount": "23.47"}
        ]}, actor="测试人")

    @staticmethod
    def export(path):
        with closing(sqlite3.connect(path)) as connection:
            return export_costing(connection)

    def apply(self, snapshot, *, selected=None):
        with closing(sqlite3.connect(self.target)) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            return apply_costing(connection, snapshot, selected or set())

    def preview(self, snapshot):
        with closing(sqlite3.connect(self.target)) as connection:
            return preview_costing(connection, snapshot)

    @staticmethod
    def references(path, value):
        with closing(sqlite3.connect(path)) as connection, connection:
            SQLiteCostingRepository(connection).save_references(value)

    def test_empty_and_reference_only_packages_are_valid_and_never_delete_target_rows(self):
        original = self.create(self.target, "NAS-ONLY")
        self.assertEqual(self.preview(self.export(self.source))["records"], 0)
        self.apply(self.export(self.source))
        self.assertEqual(CostingService(self.target).get(original["id"]), original)
        refs = {"cartons": [{"code": "TEST-BOX", "unit_price": "7.50"}]}
        self.references(self.source, refs)
        package = self.export(self.source)
        self.assertEqual(self.preview(package)["counts"]["new"], 1)
        self.assertEqual(self.apply(package)["new"], 1)
        self.assertEqual(self.apply(package)["unchanged"], 1)
        self.assertEqual(self.export(self.target)["references"], refs)
        newer = {"rates": [{"name": "测试工时", "amount": "1.2"}]}
        self.references(self.source, newer)
        next_package = self.export(self.source)
        info = self.preview(next_package)["conflicts"]
        self.assertEqual([(i["key"], i["selectable"]) for i in info], [("references", True)])
        self.assertEqual(self.apply(next_package)["conflict"], 1)
        self.assertEqual(self.export(self.target)["references"], refs)
        self.assertEqual(self.apply(next_package, selected={"references"})["updated"], 1)
        self.assertEqual(self.export(self.target)["references"], newer)

    def test_numeric_revision_ids_are_local_and_full_common_history_is_required(self):
        self.create(self.target, "NAS-LOCAL")
        record = self.create(self.source, "SYNC-A")
        source = CostingService(self.source)
        initial = self.export(self.source)
        self.assertEqual(self.apply(initial)["new"], 1)
        self.assertNotEqual(source.revisions(record["id"])[0]["id"],
                            CostingService(self.target).revisions(record["id"])[0]["id"])
        self.assertEqual(self.apply(initial)["unchanged"], 1)
        edited = source.update(record["id"], {"remark": "保留原资料"}, expected_version=1, actor="修改人")
        newer = self.export(self.source)
        self.assertEqual(self.apply(newer)["updated"], 1)
        self.assertEqual(CostingService(self.target).get(record["id"]), edited)
        self.assertEqual(self.apply(initial)["stale"], 1)

        # Same latest record, but a different immutable snapshot in their shared past.
        diverged = deepcopy(dict(newer))
        first, last = sorted(diverged["revisions"], key=lambda revision: revision["version"])
        first["after"]["remark"] = last["before"]["remark"] = "另一设备不同的历史"
        diverged["digest"] = snapshot_digest(diverged)
        conflict = self.preview(diverged)["conflicts"][0]
        self.assertFalse(conflict["selectable"])
        self.assertIn("历史", conflict["reason"])
        self.assertEqual(self.apply(diverged)["conflict"], 1)
        with self.assertRaises(CostingValidationError):
            self.apply(diverged, selected={record["id"]})
        self.assertEqual(CostingService(self.target).get(record["id"]), edited)

    def test_independent_model_code_and_cross_record_item_collisions_keep_target(self):
        installed = self.create(self.target, "same")
        separate = self.create(self.source, "same")
        another = self.create(self.source, "another")
        snapshot = deepcopy(dict(self.export(self.source)))
        for item in [*snapshot["records"], *(r["after"] for r in snapshot["revisions"])]:
            if item["id"] == another["id"]:
                item["items"][0]["id"] = installed["items"][0]["id"]
        snapshot["digest"] = snapshot_digest(snapshot)
        preview = self.preview(snapshot)
        self.assertEqual({row["key"] for row in preview["conflicts"]}, {separate["id"], another["id"]})
        self.assertEqual(self.apply(snapshot)["conflict"], 2)
        self.assertEqual(self.export(self.target)["records"], [installed])

    def test_incremental_rename_cannot_overwrite_a_separate_target_model(self):
        record = self.create(self.source, "A")
        self.apply(self.export(self.source))
        self.create(self.target, "B")
        CostingService(self.source).update(record["id"], {"code": "B"}, expected_version=1, actor="源管理员")
        self.assertEqual(self.apply(self.export(self.source))["conflict"], 1)
        self.assertEqual(CostingService(self.target).get(record["id"])["code"], "A")

    @staticmethod
    def register_category(path, key, group):
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("INSERT INTO costing_line_categories VALUES (?, '支架组', ?, '[]', 1, 1)", (key, group))

    def test_compares_category_history_even_when_both_current_sheets_removed_the_lines(self):
        for path, code, group in ((self.target, "LOCAL", "球头组件"), (self.source, "REMOTE", "衬套组件")):
            service = CostingService(path)
            self.register_category(path, "d" * 32, group)
            item = {"name": "焊接工费", "amount": "8", "category": "支架组"}
            record = service.create({"code": code, "items": [item]}, actor="fixture")
            self.assertEqual(record["items"][0]["category_id"], "d" * 32)
            service.update(record["id"], {"items": []}, expected_version=1, actor="fixture")
            with closing(sqlite3.connect(path)) as db, db:
                # Simulate a foreign category present only in the revision.
                db.execute("DELETE FROM costing_line_categories WHERE id=?", ("d" * 32,))
        self.create(self.source, "OTHER")
        self.references(self.source, {"rates": [{"name": "安装工费"}]})
        local = self.export(self.target)
        snapshot = self.export(self.source)
        for operation in (self.preview, self.apply):
            with self.assertRaisesRegex(CostingValidationError, "报价归属"):
                operation(snapshot)
        self.assertEqual(self.export(self.target), local)

    def test_rechecks_local_dictionary_on_apply_and_allows_renamed_matching_groups(self):
        self.register_category(self.source, "f" * 32, "衬套组件")
        item = {"name": "支架", "amount": "8", "category": "支架组"}
        CostingService(self.source).create({"code": "REMOTE", "items": [item]}, actor="fixture")
        snapshot = self.export(self.source)
        self.assertEqual(self.preview(snapshot)["counts"]["new"], 1)
        with closing(sqlite3.connect(self.target)) as db, db:
            db.execute("INSERT INTO costing_line_categories VALUES (?, '另一名称', '焊接组件', '[]', 1, 1)",
                       ("f" * 32,))
        for operation in (self.apply, self.preview):
            with self.assertRaisesRegex(CostingValidationError, "报价归属"):
                operation(snapshot)
        self.assertEqual(self.export(self.target)["records"], [])
        with closing(sqlite3.connect(self.target)) as db, db:
            db.execute("UPDATE costing_line_categories SET group_key='衬套组件'")
        self.assertEqual(self.apply(snapshot)["new"], 1)
        self.assertEqual(self.export(self.target), snapshot)

    def test_tampering_and_partial_writes_use_caller_rollback(self):
        self.create(self.source, "ROLLBACK")
        snapshot = self.export(self.source)
        invalid = deepcopy(dict(snapshot))
        invalid["records"][0]["calculated_cost"] = "1000"
        with self.assertRaises(CostingValidationError):
            self.apply(invalid)
        accepted = validate_costing(snapshot)
        accepted["records"][0]["name"] = "已修改"
        accepted["digest"] = snapshot_digest(accepted)
        with self.assertRaises(CostingValidationError):
            self.apply(accepted)
        with closing(sqlite3.connect(self.target)) as connection:
            original_state = costing_state(connection)
            connection.execute("""CREATE TRIGGER reject_history BEFORE INSERT ON costing_revisions
                                BEGIN SELECT RAISE(ABORT, 'audit failure'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.apply(self.export(self.source))
        with closing(sqlite3.connect(self.target)) as connection:
            self.assertEqual(costing_state(connection), original_state)
            self.assertEqual(export_costing(connection)["records"], [])

    def test_state_token_includes_history_and_reference_changes(self):
        self.create(self.target, "LOCAL")
        with closing(sqlite3.connect(self.target)) as connection, connection:
            original = costing_state(connection)
            connection.execute("UPDATE costing_revisions SET actor='历史发生改变'")
            changed = costing_state(connection)
            self.assertNotEqual(original, changed)
            SQLiteCostingRepository(connection).save_references({"rates": []})
            self.assertNotEqual(changed, costing_state(connection))

    def test_middle_revisions_validate_stored_amounts_and_exact_json_types(self):
        item = self.create(self.source, "INTERMEDIATE")
        CostingService(self.source).update(item["id"], {"remark": "第二版"}, expected_version=1, actor="编辑")
        snapshot = self.export(self.source)
        for invalid in ("0e-1000000", "Infinity", {"value": "23"}, True):
            with self.subTest(invalid=invalid):
                bad = deepcopy(dict(snapshot))
                first, second = bad["revisions"]
                first["after"]["items"][0]["line_total"] = second["before"]["items"][0]["line_total"] = invalid
                bad["digest"] = snapshot_digest(bad)
                with self.assertRaises(CostingValidationError):
                    self.apply(bad)
        bad = deepcopy(dict(snapshot))
        first, second = bad["revisions"]
        first["after"]["source_info"] = {"quantity": 1}
        second["before"]["source_info"] = {"quantity": True}
        bad["digest"] = snapshot_digest(bad)
        with self.assertRaises(CostingValidationError):
            self.apply(bad)

    def test_deleted_item_ids_remain_owned_by_the_original_model_history(self):
        retired = self.create(self.target, "RETIRED")
        CostingService(self.target).update(retired["id"], {"items": []}, expected_version=1, actor="编辑")
        self.create(self.source, "OTHER")
        snapshot = deepcopy(dict(self.export(self.source)))
        for record in (snapshot["records"][0], snapshot["revisions"][0]["after"]):
            record["items"][0]["id"] = retired["items"][0]["id"]
        snapshot["digest"] = snapshot_digest(snapshot)
        self.assertEqual(self.apply(snapshot)["conflict"], 1)

    def test_changed_derived_values_and_old_row_formats_are_rejected_even_if_redigested(self):
        original = self.create(self.source, "CURRENT")
        snapshot = self.export(self.source)
        self.assertEqual(snapshot["format_version"], 8)
        for field, value in (("line_total", "25.6000"), ("source_info", {"cell": "C41"}),
                             ("quote_role", "assembly"), ("part_code", "OLD"), ("category", "未规范")):
            with self.subTest(field=field):
                altered = deepcopy(dict(snapshot))
                for sheet in (altered["records"][0], altered["revisions"][0]["after"]):
                    sheet["items"][0][field] = value
                altered["digest"] = snapshot_digest(altered)
                for operation in (self.preview, self.apply):
                    with self.assertRaises(CostingValidationError):
                        operation(altered)
                self.assertEqual(self.export(self.target)["records"], [])
        self.apply(snapshot)
        recovered = CostingService(self.target).get(original["id"])
        self.assertEqual(recovered, original)
        row, = recovered["items"]
        self.assertEqual((row["product_code"], row["spec"], row["material_attribute"]), ("0007", "10×20", "外购"))

    def test_receiver_rejects_pre_cutover_snapshots_and_retired_links_inside_revisions(self):
        receiver = CostingTransferService(self.target)
        current = self.create(self.source, "K8301LA")
        CostingService(self.source).update(current["id"], {"remark": "已核对"}, expected_version=1, actor="核算")
        snapshot = self.export(self.source)
        for version in range(1, 8):
            old = {**snapshot, "format_version": version}
            old["digest"] = snapshot_digest(old)
            with self.subTest(version=version), self.assertRaises(CostingValidationError):
                receiver.preview(old)
            with self.assertRaises(CostingValidationError):
                receiver.apply(old, expected_digest=old["digest"], actor="本机")
        for key, value in (("pair", {"id": "a" * 32, "peer_id": "b" * 32}), ("peer_item_id", "c" * 32),
                           ("pair_kind", "shared"), ("estimate_link", True)):
            altered = deepcopy(dict(snapshot))
            first, second = altered["revisions"]
            for record in (first["after"], second["before"]):
                target = record if key == "pair" else record["items"][0]
                target[key] = value
            altered["digest"] = snapshot_digest(altered)
            for operation in (receiver.preview, self.preview, self.apply):
                with self.subTest(field=key, operation=operation), self.assertRaises(CostingValidationError):
                    operation(altered)
        self.assertEqual(self.export(self.target)["records"], [])

    def test_estimated_carton_restores_per_box_count_without_reusing_it_as_piece_quantity(self):
        source = CostingService(self.source)
        sheet = source.create({"code": "K8301A", "items": [
            {"category": "外包装", "name": "纸箱", "mode": "estimate", "amount": "1", "unit_price": "12",
             "estimate_mode": "package", "units_per_box": "24", "strap_rate": "0"},
        ]}, actor="核算")
        snapshot = self.export(self.source)
        for value in ("estimate", None, []):
            bad = deepcopy(dict(snapshot))
            for record in (bad["records"][0], bad["revisions"][0]["after"]):
                record["items"][0]["estimate_mode"] = value
            bad["digest"] = snapshot_digest(bad)
            with self.assertRaisesRegex(CostingValidationError, "原计价方式"):
                self.apply(bad)
        self.apply(snapshot)
        target = CostingService(self.target)
        self.assertEqual(target.get(sheet["id"]), sheet)
        row, = sheet["items"]
        self.assertEqual(row["units_per_box"], "24")
        self.assertIsNone(row["quantity"])
        restored = target.update(sheet["id"], {"items": [dict(row, mode="package")]}, expected_version=1, actor="核算")
        self.assertEqual(restored["net_cost"], "0.5")
        by_unit = target.update(sheet["id"], {"items": [dict(restored["items"][0], mode="unit", unit_price="3",
                                                             quantity="1")]}, expected_version=2, actor="核算")
        self.assertEqual(by_unit["net_cost"], "3")
        self.assertEqual(by_unit["items"][0]["quantity"], "1")
        self.assertNotIn("estimate_mode", by_unit["items"][0])

    def test_conflicting_left_does_not_block_independent_right_sheet_or_its_revision(self):
        left = self.create(self.source, "K8301LA")
        right = self.create(self.source, "K8301RA")
        base = self.export(self.source)
        self.assertEqual(self.apply(base)["new"], 2)
        local, remote = CostingService(self.target), CostingService(self.source)
        saved = local.update(left["id"], {"remark": "本机"}, expected_version=1, actor="本机")
        remote.update(right["id"], {"remark": "异机"}, expected_version=1, actor="异机")
        summary = self.apply(self.export(self.source))
        self.assertEqual((summary["stale"], summary["updated"]), (1, 1))
        remote.update(left["id"], {"remark": "不同修改"}, expected_version=1, actor="异机")
        third = remote.update(right["id"], {"remark": "第三版"}, expected_version=2, actor="异机")
        snapshot = self.export(self.source)
        preview = self.preview(snapshot)
        self.assertEqual([row["label"] for row in preview["conflicts"]], ["K8301LA"])
        self.assertEqual([row["label"] for row in preview["rows"]], ["K8301RA"])
        self.assertFalse(preview["conflicts"][0]["selectable"])
        summary = self.apply(snapshot)
        self.assertEqual((summary["conflict"], summary["updated"]), (1, 1))
        self.assertEqual(local.get(left["id"]), saved)
        self.assertEqual(local.get(right["id"]), third)
        self.assertEqual(self.apply(base)["stale"], 2)

    @staticmethod
    def baseline():
        def use(code, qty):
            return dict(category="球头组件", name="球头", mode="unit", product_code=code, component=True, quantity=qty)

        return build_baseline(dict(batch="B", actor="核算", date="2026-01-01T08:00:00+08:00", sheets=[
            dict(code="B1", kind="ball", expected_net=16, expected_manufacturing="12.5", items=[
                dict(category="球头组件", name="球销", amount=13),
                dict(category="外包装", name="外箱", amount="3.5")], scrap_credit_override="0.5"),
            dict(code="B2", kind="ball", expected_net=25, expected_manufacturing=25, items=[use("B1", 2)]),
            dict(code="A1", kind="arm", expected_net=25, expected_manufacturing=25, items=[use("B2", 1)]),
            dict(code="A2", kind="arm", expected_net=2, expected_manufacturing=2, items=[
                dict(category="焊接组件", name="主板", amount=2)]),
        ]))

    def test_recomputed_first_revision_cannot_swap_or_underprice_a_child_even_with_a_new_digest(self):
        transfer = CostingTransferService(self.target)
        for change in ("missing", "code", "type", "price", "delivery", "source"):
            snapshot = self.baseline()
            if change == "missing":
                snapshot["records"] = [s for s in snapshot["records"] if s["code"] != "B1"]
                snapshot["revisions"] = [r for r in snapshot["revisions"] if r["after"]["code"] != "B1"]
            else:
                record = next(r for r in snapshot["records"] if r["code"] == "B2")
                line, = record["items"]
                if change == "code":
                    line["product_code"] = line["cost_source"]["code"] = "A2"
                elif change == "type":
                    line["cost_source"]["origin"] = component_origin("bushing", line["cost_source"]["id"])
                else:
                    if change == "source":
                        record["source"] = "manual"
                    line["unit_price"] = "0.5" if change == "price" else "16"
                record.update(calculate_cost(record))
                next(r for r in snapshot["revisions"] if r["record_id"] == record["id"])["after"] = record
            snapshot["digest"] = snapshot_digest(snapshot)
            for operation in (transfer.preview, self.preview, self.apply):
                reason = "修订操作" if change == "source" else "子单"
                with self.subTest(change=change, operation=operation), self.assertRaisesRegex(CostingValidationError, reason):
                    operation(snapshot)
            self.assertEqual(self.export(self.target)["records"], [])

    def test_child_repriced_and_renamed_later_preserves_the_original_baseline_price(self):
        initial = self.baseline()
        CostingTransferService(self.source).apply(initial, expected_digest=initial["digest"], actor="核算")
        child = next(r for r in initial["records"] if r["code"] == "B1")
        source = CostingService(self.source)
        updated = source.update(child["id"], {"code": "B1-NEW", "items": [
            dict(category="球头组件", name="球销", amount=20)]}, expected_version=1, actor="核算")
        self.assertEqual(updated["net_cost"], "19.5")
        self.assertEqual(self.apply(self.export(self.source))["new"], 4)
        restored = {r["code"]: r for r in self.export(self.target)["records"]}
        self.assertEqual(restored["B2"]["items"][0]["unit_price"], "12.5")
        self.assertEqual(restored["A1"]["net_cost"], "25")

    def test_conflicting_child_blocks_dependent_writes_but_not_independent_sheets(self):
        existing = self.create(self.target, "B1")
        incoming = self.baseline()
        preview = self.preview(incoming)
        self.assertEqual([row["label"] for row in preview["conflicts"]], ["A1", "B1", "B2"])
        self.assertEqual([row["label"] for row in preview["rows"]], ["A2"])
        self.assertEqual(self.apply(incoming), preview["counts"])
        records = {r["code"]: r for r in self.export(self.target)["records"]}
        self.assertEqual(set(records), {"B1", "A2"})
        self.assertEqual(records["B1"], existing)
