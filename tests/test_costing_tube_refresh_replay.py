"""Repricing a migrated weld from outsourced to purchased must preserve a replayable ledger."""
from contextlib import closing
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from app.database import connect
from app.modules.costing.business_sync import export_costing
from app.modules.costing.cost_refresh import CostRefreshService
from app.modules.costing.service import CostingService
from app.modules.costing.transfer_codec import read_transfer, transfer_chunks
from app.modules.costing.transfer_service import CostingTransferService
from app.modules.tubes.cost_service import TubeCostService
from app.modules.tubes.repository import TubeUnitOfWork
from app.modules.tubes.service import TubeService
from tests.test_costing_intake import MigrationFixture
from tests.test_costing_refresh_dependencies import reference


class TubeRefreshReplayTest(MigrationFixture, TestCase):
    def prepare_outsourced_weld(self, path, credit):
        self.prepare(path)
        connect(path).close()
        self.install()
        tubes = TubeService(lambda: TubeUnitOfWork(path))
        pricing = TubeCostService(tubes.unit_of_work_factory)
        tube = tubes.save(dict(code="KA123", tube_type="普通管", spec_text="Φ25×2×12",
                               weight_kg=".2", weight_mode="manual", purchase_base="8"), actor="qa")
        pricing.save(tube, dict(pricing.get(tube), material_attribute="委外加工",
                                raw_price="20", processing_fee="1"), actor="qa")
        weld = reference(self.costs, "KA123", "tube", category="焊接组件", id=self.line)
        inputs = dict(items=[weld, self.freight], scrap_credit_override=credit)
        before = self.costs.update(self.key, inputs, expected_version=1, actor="qa")
        self.assertTrue(before["credit_required"])
        self.assertEqual(before["items"][0]["unit_price"], "5")
        pricing.save(tube, dict(pricing.get(tube), material_attribute="外购", purchase_price="4"), actor="qa")
        return before

    def check_replay(self, saved, history):
        package = self.transfer.export_snapshot()
        self.assertNotIn("credit_required", saved)
        self.assertEqual(package["revisions"][:2], history)
        with closing(connect(self.path)) as db:
            self.assertEqual(export_costing(db)["digest"], package["digest"])
        incoming = read_transfer(BytesIO(b"".join(transfer_chunks(package))))
        dest = self.path.with_name("dest.sqlite3")
        connect(dest).close()
        receiver = CostingTransferService(dest)
        preview = receiver.preview(incoming)
        receiver.apply(incoming, actor="qa", expected_digest=preview["digest"])
        self.assertEqual(CostingService(dest).get(self.key), saved)
        self.assertEqual(receiver.export_snapshot(), package)

    def test_last_outsourced_weld_becomes_purchased_without_losing_manual_credit(self):
        for scope in ("sheet", "all"):
            for credit, old_net, net, minimum in (("2", "8", "7", "9.63"), ("0", "10", "9", "12.38")):
                with self.subTest(scope=scope, credit=credit), TemporaryDirectory() as tmp:
                    before = self.prepare_outsourced_weld(Path(tmp) / "source.sqlite3", credit)
                    self.assertEqual(before["net_cost"], old_net)
                    history = self.transfer.export_snapshot()["revisions"]
                    refresh = CostRefreshService(self.costs)
                    target = dict(record_id=self.key, version=2) if scope == "sheet" else {}
                    plan = refresh.preview(**target)
                    self.assertEqual((plan["blocked"], plan["updated_rows"]), ([], 1))
                    self.assertEqual(self.costs.get(self.key), before)
                    refresh.confirm(plan["token"], actor="qa", **target)
                    saved = CostingService(self.path).get(self.key)
                    self.assertEqual((saved["version"], saved["net_cost"], saved["minimum_tax_price"]), (3, net, minimum))
                    self.assertEqual((saved["scrap_credit_override"], saved["scrap_credit"]), (credit, credit))
                    self.assertEqual(saved["suggested_tax_price"], "150")
                    self.assertEqual(saved["items"][0]["material_attribute"], "外购")
                    self.assertEqual(saved["items"][0]["cost_source"], before["items"][0]["cost_source"])
                    self.assertEqual(saved["items"][1], before["items"][1])
                    self.check_replay(saved, history)
