"""Exercise the release pointer and rollback journal without a service or container."""
from __future__ import annotations

import io
import tarfile
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from tools import quick_runtime as runtime


OLD = "a" * 40
CANDIDATE = "b" * 40 + "-" + "1" * 12
NEXT = "c" * 40
BASELINE = ".quick-baseline.json"


class QuickRuntimeTests(unittest.TestCase):
    def setUp(self):
        temporary = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(temporary).resolve()
        self.store = self.root / "releases"
        self.image = self.root / "image"
        self.store.mkdir()
        self.image.mkdir()
        self.stdin = SimpleNamespace(buffer=io.BytesIO())
        self.reload_signal = object()
        self.events = []
        self.failed_probes = set()
        self.previous = "image"
        # Replace module bindings, never the process-wide os, signal, sys or network APIs.
        self.enterContext(patch.multiple(
            runtime, IMAGE=self.image, STORE=self.store, CURRENT=self.store / "current",
            PENDING=self.store / "previous-pending", Path=self._private_path,
            os=SimpleNamespace(kill=self._signal), signal=SimpleNamespace(SIGHUP=self.reload_signal),
            sys=SimpleNamespace(stdin=self.stdin, stderr=io.StringIO(), executable="test-python"),
            subprocess=SimpleNamespace(run=self._prepare), check_workers=self._probe,
            urllib=SimpleNamespace(), HEALTH="test://no-service",
            fcntl=SimpleNamespace(flock=Mock(), LOCK_EX=1, LOCK_NB=2),
        ))
        self.enterContext(patch.object(runtime, "print", create=True))

    def _private_path(self, *parts) -> Path:
        path = Path(*parts)
        self.assertTrue(path.is_absolute() and path.is_relative_to(self.root) and ".." not in path.parts)
        return path

    def _prepare(self, command, *, check):
        self.assertTrue(check)
        self.assertEqual(command[:3], ["test-python", str(self.image / "tools/quick_release.py"), "prepare"])
        self.assertFalse(runtime.PENDING.exists())
        self.assertEqual(runtime.selected(), self.previous)
        if self.previous == "image":
            self.assertNotIn("--previous", command)
        else:
            self.assertEqual(command[-2:], ["--previous", str(self.store / self.previous / BASELINE)])
        source = self._private_path(command[command.index("--source") + 1])
        output = self._private_path(command[command.index("--output") + 1])
        output.mkdir()
        (output / BASELINE).write_bytes((source / "code").read_bytes())
        self.events.append(("prepare", command[command.index("--revision") + 1]))

    def _signal(self, _target, signal):
        self.assertIs(signal, self.reload_signal)
        self.assertEqual(runtime.PENDING.read_text().strip(), self.previous)
        self.events.append(("reload", runtime.selected()))

    def _probe(self, version):
        self.assertEqual(runtime.selected(), version)
        self.events.append(("probe", version))
        if version in self.failed_probes:
            raise RuntimeError(f"failed {version}")

    def _apply(self, version, code=b"candidate"):
        stream = io.BytesIO()
        with tarfile.open(fileobj=stream, mode="w") as package:
            member = tarfile.TarInfo("code")
            member.size = len(code)
            package.addfile(member, io.BytesIO(code))
        stream.seek(0)
        self.stdin.buffer = stream
        runtime.apply(version)

    def test_failed_candidate_restores_the_image_and_removes_the_failed_release(self):
        self.failed_probes.add(CANDIDATE)
        with self.assertRaisesRegex(RuntimeError, f"failed {CANDIDATE}"):
            self._apply(CANDIDATE)
        self.assertEqual(self.events, [
            ("prepare", CANDIDATE), ("reload", CANDIDATE), ("probe", CANDIDATE),
            ("reload", "image"), ("probe", "image"),
        ])
        self.assertEqual(runtime.selected(), "image")
        self.assertFalse(runtime.PENDING.exists())
        self.assertFalse((self.store / CANDIDATE).exists())

    def test_failed_rollback_retains_pending_and_next_apply_must_recover_before_preparing(self):
        self._apply(OLD, b"old")
        self.previous = OLD
        self.failed_probes.update({CANDIDATE, OLD})
        with self.assertRaisesRegex(RuntimeError, f"failed {OLD}"):
            self._apply(CANDIDATE)
        self.assertEqual(runtime.PENDING.read_text().strip(), OLD)
        self.assertTrue((self.store / CANDIDATE / BASELINE).exists())
        self.events.clear()
        with self.assertRaisesRegex(RuntimeError, f"failed {OLD}"):
            self._apply(NEXT)
        self.assertEqual(self.events, [("reload", OLD), ("probe", OLD)])
        self.assertEqual(runtime.PENDING.read_text().strip(), OLD)
        self.assertFalse((self.store / NEXT).exists())

        self.events.clear()
        self.failed_probes.clear()
        self._apply(NEXT, b"next")
        self.assertEqual(self.events, [
            ("reload", OLD), ("probe", OLD), ("prepare", NEXT), ("reload", NEXT), ("probe", NEXT),
        ])
        self.assertEqual(runtime.selected(), NEXT)
        self.assertFalse(runtime.PENDING.exists())
        self.assertEqual((self.store / OLD / BASELINE).read_bytes(), b"old")
        self.assertFalse((self.store / CANDIDATE).exists())

    def test_same_revision_with_different_contents_cannot_replace_or_activate_existing_release(self):
        (self.store / CANDIDATE).mkdir()
        baseline = self.store / CANDIDATE / BASELINE
        baseline.write_bytes(b"existing")
        with self.assertRaisesRegex(RuntimeError, "相同发布版本对应不同代码"):
            self._apply(CANDIDATE, b"different")
        self.assertEqual(self.events, [("prepare", CANDIDATE)])
        self.assertEqual(runtime.selected(), "image")
        self.assertFalse(runtime.PENDING.exists())
        self.assertEqual(baseline.read_bytes(), b"existing")

    def test_retry_of_identical_current_release_only_rechecks_health(self):
        self._apply(CANDIDATE)
        self.previous = CANDIDATE
        self.events.clear()
        self._apply(CANDIDATE)
        self.assertEqual(self.events, [("prepare", CANDIDATE), ("probe", CANDIDATE)])
        self.assertFalse(runtime.PENDING.exists())
