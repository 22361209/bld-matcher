from __future__ import annotations

import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from scripts import verify


class ReleaseVerificationTest(unittest.TestCase):
    def setUp(self) -> None:
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.snapshot = self.root / "deployed.json"
        self.write_snapshot()
        subprocess.run(["git", "init", "-q", self.root], check=True)
        (self.root / "README.md").write_text("Earlier notes")
        subprocess.run(["git", "add", "README.md"], cwd=self.root, check=True)
        subprocess.run(["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                        "commit", "-q", "-m", "fixture"], cwd=self.root, check=True)
        # Snapshot is supplied separately from the committed source tree.
        (self.root / ".git" / "info" / "exclude").write_text("deployed.json\n")

    def write_snapshot(self, value: str = "first", active: str = "image") -> None:
        self.snapshot.write_text(json.dumps({
            "version": active,
            "active": {"format": 1, "files": {"static/pages/costing.css": value}},
            "image": {"format": 1, "files": {"static/pages/costing.css": "base"}},
        }))

    def test_receipt_uses_clean_commit_gate_and_running_diff_not_wrapper_version_name(self) -> None:
        with patch.object(verify, "ROOT", self.root):
            one = verify.receipt_key(self.snapshot, "costing_ui")
            self.assertIsNotNone(one)
            self.assertNotEqual(one, verify.receipt_key(self.snapshot, "full"))
            self.write_snapshot(active="1" * 40)
            self.assertEqual(one, verify.receipt_key(self.snapshot, "costing_ui"))
            self.write_snapshot("changed")
            self.assertNotEqual(one, verify.receipt_key(self.snapshot, "costing_ui"))
            (self.root / "pending.py").write_text("pass")
            self.assertIsNone(verify.receipt_key(self.snapshot, "costing_ui"))

    def test_commit_gate_distinguishes_notes_test_additions_and_runtime(self) -> None:
        (self.root / "README.md").write_text("Only notes")
        tests = self.root / "tests"
        tests.mkdir()
        (tests / "test_new.py").write_text("def test_new(): pass")
        with patch.object(verify, "ROOT", self.root):
            self.assertEqual(verify.commit_gate("HEAD"), ("none", ["tests/test_new.py"]))
            (tests / "helper.py").write_text("pass")
            self.assertEqual(verify.commit_gate("HEAD"), ("full", []))
            (tests / "helper.py").unlink()
            style = self.root / "static/pages/inquiry_result.css"
            style.parent.mkdir(parents=True)
            style.write_text("/* pure layout */")
            fragment = self.root / "changes/gate.json"
            fragment.parent.mkdir()
            fragment.write_text('{"impact":{"data":"none","api":"compatible","operations":"quick-update"}}')
            self.assertEqual(verify.commit_gate("HEAD"), ("inquiry-ui", ["tests/test_new.py"]))
            (self.root / "static/pages/inquiry_result.js").write_text("possibly shared behavior")
            self.assertEqual(verify.commit_gate("HEAD"), ("full", []))

    def test_receipt_is_local_private_and_never_follows_symlinks(self) -> None:
        with patch.object(Path, "home", return_value=self.root):
            path = verify.receipt_path("fixture")
            self.assertIsNotNone(path)
            assert path is not None
            self.assertFalse(verify.receipt_is_current(path))
            verify.save_receipt(path)
            self.assertTrue(verify.receipt_is_current(path))
            path.chmod(0o644)
            self.assertFalse(verify.receipt_is_current(path))
            path.unlink()
            actual = self.root / "outside"
            actual.write_text("verified\n")
            path.symlink_to(actual)
            self.assertFalse(verify.receipt_is_current(path))

    def test_github_verification_has_no_automatic_trigger(self) -> None:
        workflow = (verify.ROOT / ".github/workflows/quality.yml").read_text()
        triggers = workflow.split("\non:\n", 1)[1].split("\n\njobs:", 1)[0]
        self.assertEqual(triggers.strip(), "workflow_dispatch:")
