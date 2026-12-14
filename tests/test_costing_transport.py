"""Round trips use a real, bounded stream and never trust an imported total."""
from copy import deepcopy
from io import BytesIO
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
from unittest import TestCase
from unittest.mock import patch

from app.modules.costing import transfer_codec, transfer_rows
from app.modules.costing.business_sync import apply_costing, export_costing, preview_costing
from app.modules.costing.cost_refresh import CostRefreshService
from app.modules.costing.domain import CostingConflict, CostingValidationError, calculate_cost
from app.modules.costing.repository import initialize_costing_database
from app.modules.costing.service import CostingService
from app.modules.costing.transfer_codec import encoded, read_transfer, transfer_chunks
from app.modules.costing.transfer_service import CostingTransferService, snapshot_digest
from scripts.prepare_costing_baseline import build_baseline


def reviewed():
    return dict(batch="核对", actor="核对人", date="2026-12-14T08:01:00+08:00", sheets=[
        dict(code="ARM", kind="arm", expected_net=30, expected_manufacturing=30, items=[
            dict(category="球头组件", name="球销总成", component=True, product_code="QZ001", mode="unit", quantity=1),
            dict(category="衬套组件", name="衬套", component=True, product_code="CT002", mode="unit", quantity=1)]),
        dict(code="QZ001", kind="ball", expected_net=10, expected_manufacturing=10,
             items=[dict(category="球头组件", name="球销", amount=10)]),
        dict(code="CT002", kind="bushing", expected_net=20, expected_manufacturing=20,
             items=[dict(category="衬套组件", name="衬套", amount=20)])])


class CostTransportTest(TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.root = Path(root.name)
        self.db = self.root / "target.sqlite3"
        initialize_costing_database(self.db)
        self.service = CostingService(self.db)
        self.transfer = CostingTransferService(self.db)

    def test_same_review_in_separate_processes_with_multiple_children_is_byte_identical(self):
        source = self.root / "reviewed.json"
        source.write_bytes(encoded(reviewed()))
        results = []
        for seed in ("1", "2"):
            output = self.root / f"snapshot-{seed}.json"
            subprocess.run([sys.executable, "-m", "scripts.prepare_costing_baseline", str(source), str(output)],
                           cwd=Path(__file__).resolve().parents[1], env=dict(os.environ, PYTHONHASHSEED=seed),
                           check=True, capture_output=True, timeout=15)
            results.append(output.read_bytes())
        self.assertEqual(results[0], results[1])
        for index, wire in enumerate(results):
            snapshot = read_transfer(BytesIO(wire))
            saved = self.transfer.apply(snapshot, actor="管理员", expected_digest=snapshot["digest"])
            self.assertEqual(saved["already_imported"], bool(index))
        self.assertEqual(self.transfer.export_snapshot(), build_baseline(reviewed()))

    def test_batch_limit_only_applies_per_row_and_replays_all_versions(self):
        record = self.service.create({"code": "TEST", "items": [
            dict(category="焊接组件", name="主板", amount=10) for _ in range(12)
        ]}, actor="qa")
        for version in range(1, 10):
            record = self.service.update(record["id"], {"remark": str(version)}, actor="qa", expected_version=version)
        sheet = self.transfer.export_snapshot()
        payload = b"".join(transfer_chunks(sheet))
        self.assertGreater(len(encoded(sheet)), len(payload) * 1.9)
        self.assertEqual(len(json.loads(payload)["revisions"]), 10)
        largest = max(map(len, transfer_chunks(sheet)))
        self.assertGreater(len(payload), largest * 9)
        with patch.object(transfer_codec, "MAX_ROW_BYTES", largest):
            self.assertEqual(self.transfer.export_snapshot(), sheet)
            self.assertEqual(read_transfer(BytesIO(payload)), sheet)
        with patch.object(transfer_codec, "MAX_ROW_BYTES", largest - 1):
            with self.assertRaisesRegex(CostingValidationError, "单条"):
                self.transfer.export_snapshot()
            with self.assertRaisesRegex(CostingValidationError, "单条"):
                read_transfer(BytesIO(payload))
        decoded = read_transfer(BytesIO(payload))
        self.assertEqual(decoded, sheet)
        self.assertIs(decoded["records"][0], decoded["revisions"][-1]["after"])
        self.assertIs(decoded["revisions"][1]["before"], decoded["revisions"][0]["after"])
        self.assertTrue(self.transfer.preview(decoded)["already_imported"])
        with sqlite3.connect(self.db) as db:
            db.execute("UPDATE costing_revisions SET before_json='{}' WHERE version=7")
        with self.assertRaisesRegex(CostingValidationError, "前后快照"):
            self.transfer.export_snapshot()

    def test_cli_preserves_a_decimal_literal_just_above_an_exact_cent(self):
        source, output = self.root / "decimal.json", self.root / "ledger.json"
        source.write_text('''{"batch":"QA","actor":"qa","date":"2026-12-14T08:00:00+08:00","sheets":[{
            "kind":"arm","code":"QA","expected_net":80.000000000000000001,
            "expected_manufacturing":80.000000000000000001,
            "items":[{"category":"焊接组件","name":"主板","amount":80.000000000000000001}]
        }]}''', encoding="utf-8")
        subprocess.run([sys.executable, "-m", "scripts.prepare_costing_baseline", str(source), str(output)],
                       cwd=Path(__file__).resolve().parents[1], check=True, capture_output=True, timeout=15)
        with output.open("rb") as stream:
            row, = read_transfer(stream)["records"]
        self.assertEqual((row["net_cost"], row["minimum_tax_price"]), ("80.000000000000000001", "110.01"))

    def test_exact_tube_and_component_prices_survive_compilation_and_cannot_be_truncated(self):
        document = reviewed()
        arm, child, _ = document["sheets"]
        child.update(expected_net="0.333333333333333333", expected_manufacturing="0.333333333333333333")
        child["items"] = [dict(
            name="内管", mode="unit", category="球头组件", unit_price="0.333333333333333333",
            unit_price_fraction="1/3", quantity="1", product_code="T",
            cost_source=dict(id="1" * 32, kind="tube", code="T", origin="2" * 32, supplier_id=""),
        )]
        arm["items"][0]["quantity"] = "3"
        arm.update(expected_net="21", expected_manufacturing="21")
        snapshot = build_baseline(document)
        actual = next(r for r in snapshot["records"] if r["code"] == "ARM")
        self.assertEqual(actual["items"][0]["unit_price_fraction"], "1/3")
        self.assertEqual(actual["net_cost"], "21")
        self.assertEqual(self.transfer.preview(read_transfer(BytesIO(b"".join(transfer_chunks(snapshot)))))["records"], 3)
        # A consistent, re-signed parent priced with its 18-place display value
        # still cannot override the child's exact manufacturing cost.
        for parent in [actual, next(r["after"] for r in snapshot["revisions"] if r["after"]["code"] == "ARM")]:
            parent["items"][0].pop("unit_price_fraction")
            parent.update(calculate_cost(parent))
        snapshot["digest"] = snapshot_digest(snapshot)
        with self.assertRaisesRegex(CostingValidationError, "首版制造成本"):
            self.transfer.preview(snapshot)
        arm["items"][0]["unit_price_fraction"] = "1/3"
        with self.assertRaisesRegex(CostingValidationError, "组件价格"):
            build_baseline(document)

    def test_missing_revision_extra_data_and_resigned_incorrect_totals_are_rejected(self):
        snapshot = build_baseline(reviewed())
        wire = b"".join(transfer_chunks(snapshot))
        for broken in (wire[:-1], wire + b"x", wire.replace(b'"after":', b'"before":null,"after":', 1)):
            with self.assertRaises(CostingValidationError):
                read_transfer(BytesIO(broken))
        dirty = deepcopy(snapshot)
        for row in [*dirty["records"], *(r["after"] for r in dirty["revisions"])]:
            row["net_cost"] = "0"
        dirty["digest"] = snapshot_digest(dirty)
        wrong = read_transfer(BytesIO(b"".join(transfer_chunks(dirty))))
        with self.assertRaisesRegex(CostingValidationError, "复算"):
            self.transfer.preview(wrong)
        self.assertEqual(self.service.list()["total"], 0)

    def test_clock_regression_keeps_sync_history_valid_on_save_and_bulk_refresh(self):
        snapshot = build_baseline(reviewed())
        with sqlite3.connect(self.db) as db:
            db.execute("BEGIN IMMEDIATE")
            apply_costing(db, snapshot, set())
        child = next(r for r in snapshot["records"] if r["code"] == "QZ001")
        with patch("app.modules.costing.service._timestamp", return_value="2026-12-14T00:00:00+00:00"):
            with self.assertRaisesRegex(CostingConflict, "时钟"):
                self.service.update(child["id"], {"remark": "时间倒退"}, expected_version=1, actor="qa")
        with patch("app.modules.costing.service._timestamp", return_value="2026-12-14T00:02:00+00:00"):
            self.service.update(child["id"], {"items": [dict(category="球头组件", name="球销", amount=12)]},
                                expected_version=1, actor="qa")
        refresh = CostRefreshService(self.service)
        plan = refresh.preview()
        self.assertEqual(plan["updated_models"], 1)
        before = self.transfer.export_snapshot()
        with patch("app.modules.costing.cost_refresh._timestamp", return_value="2026-12-14T00:00:00+00:00"):
            with self.assertRaisesRegex(CostingConflict, "时钟"):
                refresh.confirm(plan["token"], actor="qa")
        self.assertEqual(self.transfer.export_snapshot(), before)
        with patch("app.modules.costing.cost_refresh._timestamp", return_value="2026-12-14T00:03:00+00:00"):
            refresh.confirm(plan["token"], actor="qa")
        with sqlite3.connect(self.db) as db:
            full = export_costing(db)
        self.assertEqual(next(r for r in full["records"] if r["code"] == "ARM")["net_cost"], "32")

    def test_manual_component_is_checked_against_the_exact_selected_revision(self):
        child = self.service.create({"kind": "ball", "code": "BALL", "items": [
            dict(category="球头组件", name="球座", amount="7.2"),
            dict(category="球头组件", name="球销", mode="unit", unit_price="8.000000000000000001", quantity="0.1"),
        ]}, actor="qa")
        from app.modules.costing.component_usage import component_origin
        from app.modules.costing.cost_basis import manufacturing_fraction
        source = dict(id=child["id"], kind="component", origin=component_origin("ball", child["id"]),
                      code="BALL", supplier_id="")
        parent = self.service.create({"code": "ARM", "items": [dict(
            category="球头组件", name="球头", mode="unit", product_code="BALL", quantity="1",
            cost_source=source, unit_price="8",
            picked_price_fraction=str(manufacturing_fraction(child)), part_price_mode="selected",
        )]}, actor="qa")
        self.assertEqual(parent["minimum_tax_price"], "11.01")
        self.service.update(child["id"], {"items": [dict(category="球头组件", name="球销", amount="8")]},
                            expected_version=1, actor="qa")
        # A later version really is 8. Matching *any* historical version would miss this error.
        self.service.update(parent["id"], {"remark": "仍按旧价"}, expected_version=1, actor="qa")
        original = self.transfer.export_snapshot()
        target = self.root / "verify.sqlite3"
        initialize_costing_database(target)
        recipient = CostingTransferService(target)
        for version in (1, 2):
            dirty = deepcopy(original)
            for record in [*dirty["records"], *(r["after"] for r in dirty["revisions"])]:
                if record["code"] == "ARM" and record["version"] == version:
                    record["items"][0].pop("unit_price_fraction")
                    record.update(calculate_cost(record))
                    self.assertEqual(record["minimum_tax_price"], "11")
            # Rebuild before-images too, just as a tool re-creating an entire ledger would.
            damaged = read_transfer(BytesIO(b"".join(transfer_chunks(dirty))))
            damaged["digest"] = snapshot_digest(damaged)
            with self.assertRaisesRegex(CostingValidationError, "制造成本"):
                recipient.preview(damaged)
            with sqlite3.connect(target) as db:
                db.execute("BEGIN")
                for operation in (preview_costing, lambda conn, data: apply_costing(conn, data, set())):
                    with self.assertRaisesRegex(CostingValidationError, "制造成本"):
                        operation(db, damaged)
                self.assertEqual(db.execute("SELECT count(*) FROM costing_records").fetchone()[0], 0)
        recipient.apply(original, actor="qa", expected_digest=original["digest"])
        self.assertEqual(recipient.export_snapshot(), original)

    @patch.object(transfer_rows, "MEMORY_BYTES", 1)
    def test_spilled_history_replays_in_version_order_and_sync_round_trips(self):
        baseline = build_baseline(reviewed())
        self.transfer.apply(baseline, actor="qa", expected_digest=baseline["digest"])
        child = next(r for r in baseline["records"] if r["code"] == "QZ001")
        with patch("app.modules.costing.service._timestamp", return_value="2027-01-01T00:00:00+00:00"):
            for i in range(1, 8):
                self.service.update(child["id"], {"remark": str(i)}, expected_version=i, actor="qa")
        snapshot = self.transfer.export_snapshot()
        self.assertIsInstance(snapshot["revisions"], transfer_rows.DiskRows)
        stream = BytesIO(b"".join(transfer_chunks({**snapshot, "revisions": list(reversed(snapshot["revisions"]))})))
        incoming = read_transfer(stream)
        self.assertEqual(snapshot_digest(incoming), snapshot["digest"])
        self.assertTrue(self.transfer.preview(incoming)["already_imported"])
        target = self.root / "sync.sqlite3"
        initialize_costing_database(target)
        with sqlite3.connect(target) as db:
            db.execute("BEGIN")
            self.assertEqual(preview_costing(db, incoming)["counts"]["new"], 3)
            self.assertEqual(apply_costing(db, incoming, set())["new"], 3)
            self.assertEqual(preview_costing(db, incoming)["counts"]["unchanged"], 3)
            self.assertEqual(list(export_costing(db)["records"]), list(snapshot["records"]))
            self.assertEqual(db.execute("SELECT count(*) FROM costing_revisions").fetchone()[0], 10)
        # Stored before-images are checked even when the corresponding rows are spilled to disk.
        with sqlite3.connect(target) as db:
            db.execute("UPDATE costing_revisions SET before_json='{}' WHERE version=4")
            with self.assertRaisesRegex(CostingValidationError, "前后快照"):
                export_costing(db)

    def test_merging_sheet_5001_still_allows_export_and_repeat_preview(self):
        doc = reviewed()
        doc["sheets"] = [dict(doc["sheets"][1], code=f"B{index:04}") for index in range(5000)]
        initial = build_baseline(doc)
        self.transfer.apply(initial, actor="qa", expected_digest=initial["digest"])
        incoming = build_baseline({**doc, "sheets": [dict(doc["sheets"][0], code="NEXT")]})
        with sqlite3.connect(self.db) as db:
            db.execute("BEGIN")
            self.assertEqual(preview_costing(db, incoming)["counts"]["new"], 1)
            self.assertEqual(apply_costing(db, incoming, set())["new"], 1)
            self.assertEqual(preview_costing(db, incoming)["counts"]["unchanged"], 1)
        result = self.transfer.export_snapshot()
        self.assertEqual(len(result["records"]), 5001)
        self.assertEqual(len(result["revisions"]), 5001)
        self.assertEqual(sum(r["minimum_tax_price"] == "13.75" for r in result["records"]), 5001)

    def test_decoder_indexes_more_than_100000_revisions_without_materializing_history(self):
        # Keep the framing check lightweight. The other tests cover the full domain validation.
        with patch.object(transfer_rows, "MEMORY_BYTES", 1024), tempfile.TemporaryFile() as stream:
            stream.writelines(transfer_chunks(dict(format_version=8, references=None, digest="0" * 64,
                              revisions=(dict(id=i, record_id="a", version=i, after={"version": i})
                                         for i in range(1, 100002)))))
            stream.seek(0)
            data = read_transfer(stream)
        self.assertIsInstance(data["revisions"], transfer_rows.DiskRows)
        self.assertEqual(len(data["revisions"]), 100001)
        self.assertEqual(data["revisions"][-1]["before"], {"version": 100000})
        self.assertEqual(data["records"][0], {"version": 100001})

    def test_oversized_revision_never_strands_a_previously_exportable_sheet(self):
        saved = self.service.create({"code": "保留记录", "items": [
            dict(category="球头组件", name="球销", amount=10)]}, actor="qa")
        original = self.transfer.export_snapshot()
        largest = max(map(len, transfer_chunks(original)))
        with patch.object(transfer_codec, "MAX_ROW_BYTES", largest + 100):
            with self.assertRaisesRegex(CostingValidationError, "单版成本资料过大"):
                self.service.update(saved["id"], {"remark": "核对" * 100}, actor="qa", expected_version=1)
            self.assertEqual(self.transfer.export_snapshot(), original)
            self.assertEqual(self.service.get(saved["id"]), saved)
