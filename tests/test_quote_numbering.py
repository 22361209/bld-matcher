from __future__ import annotations

import io
import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock, patch

from app.database import connect
from app.modules.business_sync import _package_archive
from app.modules.business_sync.infrastructure import BusinessSyncRepository
from app.modules.contracts.document_registry import ContractDocumentRegistry
from app.modules.contracts.repository import SQLiteContractUnitOfWork
from app.modules.quotes import service as quote_service
from app.modules.quotes.ports import ContractDocumentDirectoryPort
from app.modules.quotes.repository import SQLiteQuoteUnitOfWork
from app.modules.quotes.service import QuoteService
from tests.test_quotes_module import FakeQuoteImportPort, NoopImportLock, PermissiveCatalog
from tests.web_app_test_base import WebAppTestBase


class QuoteNumberingTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.local = self.root / "local.sqlite3"
        self.remote = self.root / "remote.sqlite3"
        self.source = self.service(self.remote)
        self.target = self.service(self.local)
        self.sync = BusinessSyncRepository(self.local)
        clock = patch.object(quote_service, "datetime")
        clock.start().now.return_value = datetime(2026, 12, 12, 10)
        self.addCleanup(clock.stop)

    @staticmethod
    def service(path):
        with connect(path):
            pass
        return QuoteService(lambda: SQLiteQuoteUnitOfWork(path), FakeQuoteImportPort(), NoopImportLock(),
                            PermissiveCatalog(), PermissiveCatalog())

    @staticmethod
    def row(code):
        return {"customer_name": "测试客户", "bld_no": code, "tax_price": "12.50", "quote_date": "2026-12-10"}

    def export(self, date_range=None):
        package = self.root / "quotes.tar.gz"
        BusinessSyncRepository(self.remote).export(output_path=package, selected=("quotes",), actor="source", date_range=date_range)
        return package

    def apply(self, package, preview, selected_conflicts=None):
        return self.sync.apply(
            package, backup_path=self.root / "backup.sqlite3", actor="target", expected_token=preview["token"],
            customer_mappings={name: None for name in preview["unresolved_customers"]},
            selected_conflicts=selected_conflicts or {},
        )

    def test_synced_batch_does_not_share_a_number_with_local_single_batch_or_excel(self):
        _, _, original = self.source.create_many([self.row("A"), self.row("B")], actor="source")
        package = self.export()
        self.assertEqual(self.apply(package, self.sync.preview(package))["quotes"]["new"], 2)
        first = self.target.create(self.row("C"), actor="target")
        self.assertEqual((original, first.quote_no), ("Q261212001", "Q261212002"))
        self.assertCountEqual([r.bld_no for r in self.target.records_by_quote_no(original)], ["A", "B"])
        records, _, batch = self.target.create_many([self.row("D"), self.row("E")], actor="target")
        self.assertEqual(batch, "Q261212003")
        self.assertEqual([r.quote_no for r in records], [batch, batch])
        rows = [dict(self.row(code), status="valid") for code in ("F", "G")]
        self.assertEqual(self.target.apply_import_payload(json.dumps(rows), actor="target"), (2, 0))
        self.assertEqual([r.bld_no for r in self.target.records_by_quote_no("Q261212004")], ["F", "G"])

    def test_existing_gaps_and_four_digit_sequences_are_honored_under_concurrent_writes(self):
        for code, number in (("A", "Q261212999"), ("B", "Q2612121000"), ("C", "Q2612129999X"), ("D", "Q2612112000")):
            record = self.target.create(self.row(code), actor="fixture")
            with connect(self.local) as connection:
                connection.execute("UPDATE quote_records SET quote_no=? WHERE id=?", (number, record.id))
        with connect(self.local) as connection:
            connection.execute("DELETE FROM quote_no_counters")
        with ThreadPoolExecutor(max_workers=4) as pool:
            records = list(pool.map(lambda code: self.target.create(self.row(code), actor="target"), "EFGH"))
        self.assertCountEqual([r.quote_no for r in records], [f"Q261212{n}" for n in range(1001, 1005)])
        for record in records:
            self.target.delete(record.id, actor="target")
        self.assertEqual(self.target.create(self.row("I"), actor="target").quote_no, "Q2612121005")

    def test_number_referenced_by_an_existing_contract_is_not_reused(self):
        registry = ContractDocumentRegistry(lambda: SQLiteContractUnitOfWork(self.local), self.root)
        directory = Mock(spec=ContractDocumentDirectoryPort)
        directory.list_by_quote_no.side_effect = registry.for_quote
        self.target.contract_document_directory = directory
        with connect(self.local) as connection:
            connection.execute(
                """INSERT INTO contract_documents (contract_no,customer_name,source_quote_no,file_path,created_at)
                   VALUES ('C1','测试客户','Q261212001','example.pdf','2026-12-12')"""
            )
        self.assertEqual(self.target.create(self.row("A"), actor="target").quote_no, "Q261212002")

    def test_remap_preserves_other_incoming_numbers_and_only_reserves_on_confirmation(self):
        original = self.target.create(self.row("A"), actor="target")
        incoming = [dict(self.row(code), customer_name="重号客户") for code in ("B", "C")]
        _, _, number = self.source.create_many(incoming, actor="source")
        other = self.source.create(self.row("D"), actor="source")
        self.assertEqual(number, original.quote_no)
        package = self.export()
        preview = self.sync.preview(package)
        info = preview["summary"]["quotes"]
        self.assertEqual((info["counts"]["conflict"], info["counts"]["new"]), (0, 3))
        self.assertIn("重号客户", preview["unresolved_customers"])
        self.assertEqual(info["number_changes"], [
            {"original": number, "target": "Q261212003", "count": 2, "reused": False},
        ])
        self.assertEqual(self.sync.preview(package)["token"], preview["token"])
        self.assertEqual(self.target.records_by_quote_no("Q261212003"), [])
        with connect(self.local) as connection:
            self.assertEqual(connection.execute("SELECT last_seq FROM quote_no_counters").fetchone()[0], 1)
        result = self.apply(package, preview)
        self.assertEqual((result["quotes"]["conflict"], result["quotes"]["new"]), (0, 3))
        self.assertEqual([r.bld_no for r in self.target.records_by_quote_no(number)], ["A"])
        self.assertEqual([r.bld_no for r in self.target.records_by_quote_no(other.quote_no)], ["D"])
        remapped = self.target.records_by_quote_no("Q261212003")
        self.assertCountEqual([r.bld_no for r in remapped], ["B", "C"])
        repeated = self.sync.preview(package)
        self.assertEqual(repeated["summary"]["quotes"]["counts"]["unchanged"], 3)
        self.assertTrue(repeated["summary"]["quotes"]["number_changes"][0]["reused"])
        self.apply(package, repeated)
        for record in remapped:
            self.target.delete(record.id, actor="target")
        self.assertEqual(self.target.create(self.row("E"), actor="target").quote_no, "Q261212004")

    def test_matching_business_fields_do_not_merge_batches_or_overwrite_the_original_on_conflict(self):
        local = self.target.create(self.row("A"), actor="target")
        remote = self.source.create(self.row("A"), actor="source")
        package = self.export()
        self.assertEqual(self.apply(package, self.sync.preview(package))["quotes"]["new"], 1)
        self.source.update(remote.id, {"remark": "修订"}, expected_version=1, actor="source")
        added = self.source.create(self.row("B"), actor="source")
        with connect(self.remote) as connection:
            connection.execute("UPDATE quote_records SET quote_no=? WHERE id=?", (remote.quote_no, added.id))
        package = self.export()
        preview = self.sync.preview(package)
        info = preview["summary"]["quotes"]
        self.assertEqual(info["counts"]["new"], 1)
        conflict, = info["conflicts"]
        self.assertNotIn("报价单号", [field["label"] for field in conflict["fields"]])
        self.apply(package, preview, {"quotes": {conflict["key"]}})
        self.assertEqual([r.remark for r in self.target.records_by_quote_no(local.quote_no)], [""])
        self.assertCountEqual([(r.bld_no, r.remark) for r in self.target.records_by_quote_no("Q261212002")],
                              [("A", "修订"), ("B", "")])

    def test_disjoint_date_exports_reuse_batch_without_sending_omitted_rows(self):
        local = self.target.create(self.row("LOCAL"), actor="target")
        rows, _, original = self.source.create_many([self.row("A"), self.row("B")], actor="source")
        with connect(self.remote) as connection:
            for day, record in zip(("2026-12-10", "2026-12-11"), rows):
                connection.execute("""
                    UPDATE business_date_changes SET changed_at=? WHERE dataset='quotes'
                    AND identity=(SELECT sync_id FROM quote_records WHERE id=?)
                """, (day + " 09:00:00", record.id))
        for index, day in enumerate(("2026-12-10", "2026-12-11")):
            package = self.export((day, day))
            manifest, data = _package_archive.read_package(package)
            self.assertEqual([row["bld_no"] for row in data["quotes"]], ["AB"[index]])
            digest, = manifest["quote_batch_peers"][original]
            self.assertRegex(digest, "^[0-9a-f]{64}$")
            preview = self.sync.preview(package)
            change, = preview["summary"]["quotes"]["number_changes"]
            self.assertEqual((change["target"], change["reused"]), ("Q261212002", bool(index)))
            self.assertEqual(self.apply(package, preview)["quotes"]["new"], 1)
        self.assertEqual([r.bld_no for r in self.target.records_by_quote_no(local.quote_no)], ["LOCAL"])
        self.assertCountEqual([r.bld_no for r in self.target.records_by_quote_no("Q261212002")], ["A", "B"])
        self.assertEqual(self.sync.preview(self.export())["summary"]["quotes"]["counts"]["unchanged"], 2)

    def test_legacy_date_package_without_batch_hints_and_unrelated_hints_are_safe(self):
        self.target.create(self.row("LOCAL"), actor="target")
        self.source.create(self.row("REMOTE"), actor="source")
        with connect(self.remote) as connection:
            connection.execute("UPDATE business_date_changes SET changed_at='2026-12-10 09:00:00' WHERE dataset='quotes'")
        dates = ("2026-12-10", "2026-12-10")
        for hints in ({}, {"OTHER": ["0" * 64]}):
            with patch.object(_package_archive, "quote_batch_peers", return_value=hints):
                package = self.export(dates)
            change, = self.sync.preview(package)["summary"]["quotes"]["number_changes"]
            self.assertEqual(change["target"], "Q261212002")
        with patch.object(_package_archive, "quote_batch_peers",
                          return_value={"Q261212001": ["0" * 64, "0" * 64]}):
            with self.assertRaisesRegex(ValueError, "报价批次标识"):
                self.export(dates)

    def test_return_package_can_have_a_different_permutation_of_batch_numbers(self):
        self.target.create(self.row("LOCAL"), actor="target")
        self.source.create(self.row("A"), actor="source")
        package = self.export()
        self.apply(package, self.sync.preview(package))
        self.source.create(self.row("B"), actor="source")
        self.source.create(self.row("C"), actor="source")
        package = self.export()
        preview = self.sync.preview(package)
        self.assertEqual([(n["original"], n["target"]) for n in preview["summary"]["quotes"]["number_changes"]],
                         [("Q261212001", "Q261212002"), ("Q261212002", "Q261212004")])
        self.apply(package, preview)
        target_order = ("LOCAL", "A", "C", "B")
        for sequence, code in enumerate(target_order, 1):
            self.assertEqual([r.bld_no for r in self.target.records_by_quote_no(f"Q261212{sequence:03}")], [code])
        self.sync.export(output_path=package, selected=("quotes",), actor="target")
        reverse = BusinessSyncRepository(self.remote)
        preview = reverse.preview(package)
        changes = preview["summary"]["quotes"]["number_changes"]
        self.assertEqual([(n["original"], n["target"]) for n in changes],
                         [("Q261212001", "Q261212005"), ("Q261212002", "Q261212001"), ("Q261212004", "Q261212002")])
        reverse.apply(
            package, backup_path=self.root / "reverse.sqlite3", actor="source", expected_token=preview["token"],
            customer_mappings={name: None for name in preview["unresolved_customers"]}, selected_conflicts={},
        )
        self.assertEqual([r.bld_no for r in self.source.records_by_quote_no("Q261212005")], ["LOCAL"])
        for sequence, code in enumerate(("A", "B", "C"), 1):
            self.assertEqual([r.bld_no for r in self.source.records_by_quote_no(f"Q261212{sequence:03}")], [code])

    def test_contract_and_counter_only_changes_invalidate_preview_and_prevent_reuse(self):
        remote = self.source.create(self.row("A"), actor="source")
        package = self.export()
        preview = self.sync.preview(package)
        with connect(self.local) as connection:
            connection.execute(
                """INSERT INTO contract_documents (contract_no,customer_name,source_quote_no,file_path,created_at)
                   VALUES ('C1','测试客户',?,'example.pdf','2026-12-12')""", (remote.quote_no,)
            )
        with self.assertRaisesRegex(ValueError, "重新上传预览"):
            self.apply(package, preview)
        preview = self.sync.preview(package)
        self.assertEqual(preview["summary"]["quotes"]["number_changes"][0]["target"], "Q261212002")
        with connect(self.local) as connection:
            connection.execute("INSERT INTO quote_no_counters VALUES ('261212', 999)")
        with self.assertRaisesRegex(ValueError, "重新上传预览"):
            self.apply(package, preview)
        self.apply(package, self.sync.preview(package))
        self.assertEqual(self.target.records_by_quote_no(remote.quote_no), [])
        self.assertEqual([r.bld_no for r in self.target.records_by_quote_no("Q2612121000")], ["A"])

    def test_ambiguous_historical_batch_is_rejected_without_renumbering_local_rows(self):
        self.source.create_many([self.row("A"), self.row("B")], actor="source")
        package = self.export()
        self.apply(package, self.sync.preview(package))
        with connect(self.local) as connection:
            connection.execute("UPDATE quote_records SET quote_no='Q261212004' WHERE bld_no='B'")
        with self.assertRaisesRegex(ValueError, "报价批次对应不唯一"):
            self.sync.preview(package)
        self.assertEqual([r.bld_no for r in self.target.records_by_quote_no("Q261212004")], ["B"])

    def test_reimport_and_shared_batch_updates_are_not_number_collisions(self):
        rows, _, number = self.source.create_many([self.row("A"), self.row("B")], actor="source")
        package = self.export()
        self.apply(package, self.sync.preview(package))
        self.assertEqual(self.sync.preview(package)["summary"]["quotes"]["counts"]["unchanged"], 2)
        self.source.update(rows[0].id, {"remark": "新备注"}, expected_version=1, actor="source")
        package = self.export()
        preview = self.sync.preview(package)
        conflict, = preview["summary"]["quotes"]["conflicts"]
        self.assertTrue(conflict.get("selectable", True))
        self.apply(package, preview, {"quotes": {conflict["key"]}})
        self.assertCountEqual([r.remark for r in self.target.records_by_quote_no(number)], ["新备注", ""])

    def test_quote_created_after_preview_requires_a_fresh_preview(self):
        self.source.create(self.row("A"), actor="source")
        package = self.export()
        preview = self.sync.preview(package)
        local = self.target.create(self.row("B"), actor="target")
        with self.assertRaisesRegex(ValueError, "重新上传预览"):
            self.apply(package, preview)
        self.assertEqual(self.target.records_by_quote_no(local.quote_no), [local])
        self.assertEqual(self.sync.preview(package)["summary"]["quotes"]["number_changes"][0]["target"], "Q261212002")


class QuoteNumberPreviewWebTest(WebAppTestBase):
    def test_number_mapping_is_visible_without_overwrite_option(self):
        from app.modules.quotes.factory import get_quote_service

        self.login()
        self.register_customer_and_product("测试客户", "K-LOCAL")
        local = get_quote_service().create(QuoteNumberingTests.row("K-LOCAL"), actor="target")
        remote = self.root / "other.sqlite3"
        source = QuoteNumberingTests.service(remote)
        with patch.object(quote_service, "datetime") as clock:
            clock.now.return_value = datetime.strptime(local.quote_no[1:7], "%y%m%d")
            source.create(QuoteNumberingTests.row("K-OTHER"), actor="source")
        path = self.root / "quotes.tar.gz"
        BusinessSyncRepository(remote).export(output_path=path, selected=("quotes",), actor="source")
        response = self.client.post("/business-data-sync/preview", data={"package": (io.BytesIO(path.read_bytes()), path.name)})
        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        self.assertIn("报价单号对照", html)
        self.assertIn(f"<td>{local.quote_no}</td><td><strong>{local.quote_no[:7]}002</strong>", html)
        self.assertIn("整单分配新号", html)
        self.assertNotIn('name="use_package" value="quotes:', html)
