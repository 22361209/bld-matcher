from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from werkzeug.datastructures import MultiDict

from app.modules.contracts.repository import SQLiteContractRepository, SQLiteContractUnitOfWork
from app.modules.contracts.service import ContractService


class ContractFilePublicationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.outputs = self.root / "outputs"
        catalog = Mock()
        catalog.find_by_bld.return_value = None
        self.pdf = Mock()
        self.pdf.generate.side_effect = lambda kind, data, path: path.write_bytes(b"%PDF-good")
        self.service = ContractService(
            lambda: SQLiteContractUnitOfWork(self.root / "test.sqlite3"),
            catalog, self.pdf, lambda _: None, document_root=self.outputs,
        )

    def generate(self, kind="sales"):
        form = MultiDict({
            "contract_no": "TEST", "supplier_name": "客户", "product_code[]": "TEST-1",
            "quantity[]": "1", "unit_price[]": "1.00",
        })
        return self.service.generate(kind, form, output_root=self.outputs / "u1-test", actor="test")

    def files(self):
        return {p for p in self.outputs.rglob("*") if p.is_file()}

    def test_overlapping_requests_get_separate_complete_contracts(self):
        for kind in ("sales", "purchase"):
            with self.subTest(kind=kind):
                completed = []

                def render(current_kind, data, path):
                    # Complete a second request while the first is still rendering.
                    self.pdf.generate.side_effect = lambda k, d, p: p.write_bytes(b"%PDF-second")
                    completed.append(self.generate(current_kind))
                    path.write_bytes(b"%PDF-first")

                self.pdf.generate.side_effect = render
                first = self.generate(kind)
                second, = completed
                self.assertEqual({first.name, second.name}, {"TEST客户.pdf", "TEST客户_2.pdf"})
                self.assertEqual(first.read_bytes(), b"%PDF-first")
                self.assertEqual(second.read_bytes(), b"%PDF-second")
                self.assertEqual(set(first.parent.iterdir()), {first, second})
                if kind == "sales":
                    docs = self.service.documents_for_customer(0, customer_name="客户")
                    self.assertEqual(len(docs), 2)
                    paths = {self.service.document_path(doc["id"])[0] for doc in docs}
                    self.assertEqual(paths, {first.resolve(), second.resolve()})

    def test_conflicting_file_created_at_publish_is_never_overwritten(self):
        link = os.link
        competing = []

        def publish(source, target):
            if not competing:
                Path(target).write_bytes(b"%PDF-other")
                competing.append(Path(target))
            link(source, target)

        with patch("os.link", side_effect=publish):
            result = self.generate("purchase")
        self.assertEqual(result.name, "TEST客户_2.pdf")
        self.assertEqual(result.read_bytes(), b"%PDF-good")
        self.assertEqual(competing[0].read_bytes(), b"%PDF-other")
        self.assertEqual(self.files(), {result, competing[0]})

    def test_render_failure_does_not_publish_partial_pdf_or_delete_other_request(self):
        completed = []

        def render(kind, data, path):
            self.pdf.generate.side_effect = lambda k, d, p: p.write_bytes(b"%PDF-second")
            completed.append(self.generate(kind))
            path.write_bytes(b"partial")
            self.assertEqual(set(self.outputs.rglob("*.pdf")), set(completed))
            raise RuntimeError("render failed")

        self.pdf.generate.side_effect = render
        with self.assertRaisesRegex(RuntimeError, "render failed"):
            self.generate()
        self.assertEqual(self.files(), set(completed))
        self.assertEqual(completed[0].read_bytes(), b"%PDF-second")

    def test_audit_and_commit_failures_clean_only_this_pdf(self):
        saved = self.generate()
        for cls, method in ((SQLiteContractRepository, "audit"), (SQLiteContractUnitOfWork, "commit")):
            with self.subTest(method=method):
                with patch.object(cls, method, side_effect=RuntimeError("write failed")):
                    with self.assertRaisesRegex(RuntimeError, "write failed"):
                        self.generate()
                self.assertEqual(self.files(), {saved})
                self.assertEqual(len(self.service.documents_for_customer(0, customer_name="客户")), 1)

    def test_incomplete_render_is_never_published(self):
        self.pdf.generate.side_effect = lambda k, d, p: p.write_bytes(b"")
        with self.assertRaisesRegex(ValueError, "合同 PDF 生成不完整"):
            self.generate()
        self.assertEqual(self.files(), set())
        self.assertEqual(self.service.documents_for_customer(0, customer_name="客户"), [])

    def test_rollback_leaves_replaced_output_untouched(self):
        def replace_and_fail(*args, **kwargs):
            (output,) = self.outputs.rglob("*.pdf")
            output.unlink()
            output.write_bytes(b"%PDF-replacement")
            raise RuntimeError("audit failed")

        with patch.object(SQLiteContractRepository, "audit", side_effect=replace_and_fail):
            with self.assertRaisesRegex(RuntimeError, "audit failed"):
                self.generate()
        (replacement,) = self.files()
        self.assertEqual(replacement.read_bytes(), b"%PDF-replacement")
        self.assertEqual(self.service.documents_for_customer(0, customer_name="客户"), [])

    def test_committed_pdf_survives_context_exit_error(self):
        original_exit = SQLiteContractUnitOfWork.__exit__

        def failing_exit(unit, *args):
            original_exit(unit, *args)
            raise RuntimeError("exit failed")

        with patch.object(SQLiteContractUnitOfWork, "__exit__", failing_exit):
            with self.assertRaisesRegex(RuntimeError, "exit failed"):
                self.generate()
        document, = self.service.documents_for_customer(0, customer_name="客户")
        result = self.service.document_path(document["id"])
        self.assertIsNotNone(result)
        self.assertEqual(self.files(), {result[0]})

    def test_missing_historical_file_does_not_reassign_its_registered_name(self):
        old = self.generate()
        document, = self.service.documents_for_customer(0, customer_name="客户")
        old.unlink()
        new = self.generate()
        self.assertEqual(new.name, "TEST客户_2.pdf")
        self.assertIsNone(self.service.document_path(document["id"]))
        self.assertEqual(self.files(), {new})
