"""Use fake desktop commands and synthetic paths only."""
from __future__ import annotations

from contextlib import nullcontext
import hashlib
import json
import os
from pathlib import Path
import tempfile
from unittest import TestCase
from unittest.mock import patch

from tests import test_docker_local as desktop
from tools import local_cost_cutover as host
from tools.rehearse_local_restore import RestoredCopy


class LocalCutoverHostTest(TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.project = self.root / "project"
        for name in ("data", "uploads", "outputs"):
            (self.project / name).mkdir(parents=True)
        (self.project / ".env").write_bytes(b"local")
        self.enterContext(patch.object(host, "PROJECT_DIR", self.project))
        self.enterContext(patch.dict(os.environ, TMPDIR=str(self.root)))
        self.source = self.root / "private.json"
        self.source.write_bytes(b"synthetic")
        for parent in (self.root, self.project / "data"):
            manifest = parent / host.MANIFEST
            manifest.write_bytes(b"private")
            manifest.chmod(0o600)
        self.sha = hashlib.sha256(self.source.read_bytes()).hexdigest()

    def test_only_current_local_mounts_port_label_and_version_qualify(self):
        labels = {"com.docker.compose.project": "bld-local", "com.docker.compose.project.working_dir": str(self.project),
                  "com.docker.compose.service": "bld-matcher", "bld.local.env-sha256": hashlib.sha256(b"local").hexdigest()}
        mounts = [{"Type": "bind", "Source": str(self.project / name), "Destination": "/app/" + name, "RW": True}
                  for name in ("data", "uploads", "outputs")]
        ports = {"8000/tcp": [{"HostIp": "127.0.0.1", "HostPort": "5055"}]}

        def inspect(*, stopped=False, identity="one", version=host.OLD_VERSION, **changes):
            fields = dict(identity=identity, image="image", running=not stopped, labels=labels, mounts=mounts,
                          bindings=ports, ports=None if stopped else ports)
            fields.update(changes)
            result = "\n".join(map(json.dumps, fields.values()))
            with patch.object(host, "command", side_effect=["unix:///test", result, version]):
                return host.check_container(stopped=stopped)

        self.assertEqual(inspect(), inspect(stopped=True))
        self.assertNotEqual(inspect(), inspect(stopped=True, identity="other"))
        for invalid in (dict(version="unknown"), dict(mounts=mounts[:2]), dict(ports={}), dict(bindings={}),
                        dict(labels={**labels, "bld.local.env-sha256": "other"}),
                        dict(labels={**labels, "com.docker.compose.service": "other"})):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                inspect(**invalid)

    def test_manifest_and_source_checked_again_before_backup(self):
        host.check_inputs(self.source, self.sha, validate=False)
        with self.assertRaises(ValueError):
            host.check_inputs(self.source, "0" * 64, validate=False)
        (self.project / "data" / host.MANIFEST).write_bytes(b"changed")
        with self.assertRaises(ValueError):
            host.check_inputs(self.source, self.sha, validate=False)

    def test_receipt_and_issue_use_only_the_exact_verified_backup(self):
        copy = RestoredCopy(self.root / "copy", {})
        copy.database.parent.mkdir(parents=True)
        (copy.database.parent / host.MANIFEST).write_bytes(b"private")
        backup = self.root / "backup"
        receipt = host.receipt_path()
        report = {"status": "ok", "failed": 0, "missing": 0, "needs_conversion": 0}
        host.isolate(copy.root, copy.database.parent / host.MANIFEST)
        with patch.object(host, "create_backup", return_value=backup) as create, \
                patch.object(host, "restored_copy", return_value=nullcontext(copy)) as restore, \
                patch("app.product_image_migration.migrate_product_images", return_value=report) as images, \
                patch("app.modules.costing.local_cutover.issue", return_value="PERMIT", create=True) as issue:
            result = host.prepare_permit(receipt, self.source, self.sha, "abcdef1" * 5)
            self.assertEqual(result, "PERMIT")
            create.assert_called_once_with(self.project, host.DEFAULT_BACKUP_ROOT)
            restore.assert_called_once_with(backup)
            issue.assert_called_once_with(copy.database, self.source, self.sha, "abcdef1", backup)
            self.assertFalse(images.call_args.kwargs["apply"])
            self.assertEqual(receipt.stat().st_mode & 0o777, 0o600)
            self.assertEqual(json.loads(receipt.read_text())["backup_dir"], str(backup))
            with self.assertRaises(ValueError):
                host.receipt_path()
            for key in ("failed", "missing", "needs_conversion"):
                images.return_value = {**report, key: 1}
                with self.assertRaises(ValueError):
                    host.prepare_permit(self.root / key, self.source, self.sha, "abcdef1" * 5)
            issue.assert_called_once()

    def test_failed_backup_records_private_error_and_cannot_rehearse(self):
        receipt = host.receipt_path()
        error = host.BackupError("source-changed", self.root / "backup")
        with patch.object(host, "create_backup", side_effect=error), patch.object(host, "restored_copy") as restore:
            with self.assertRaises(host.BackupError):
                host.prepare_permit(receipt, self.source, self.sha, "a" * 40)
            restore.assert_not_called()
        self.assertEqual(receipt.stat().st_mode & 0o777, 0o600)
        self.assertEqual(json.loads(receipt.read_text())["status"], "incomplete")


class LocalCutoverShellTest(TestCase):
    def setUp(self):
        self.fixture = desktop.DockerLocalTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        script = desktop.FAKE_COMMAND.replace('if name == "lsof":', '''
permit = os.environ.get("BLD_LOCAL_LEDGER_PERMIT")
if name == "uv" and "tools.local_cost_cutover" in args:
    assert os.environ.get("BLD_LOCAL_COST_SOURCE") == "SOURCE_PATH"
    action = args[args.index("tools.local_cost_cutover") + 1]
    if os.environ.get("BLOCK") == action: sys.exit(41)
    if action == "check": print("a" * 64)
    if action == "backup": print("TOKEN")
elif name == "git":
    print("c" * 40)
    sys.exit(0)
else:
    assert "BLD_LOCAL_COST_SOURCE" not in os.environ
    assert "BLD_LOCAL_COST_SOURCE_SHA256" not in os.environ
    assert permit == ("TOKEN" if "up" in args and os.environ.get("EXPECT") else "")
if name == "lsof":''')
        for name in ("docker", "uv", "lsof", "git"):
            path = self.fixture.root / "bin" / name
            path.write_text(script)
            path.chmod(0o755)
        self.fixture.env.update(FAKE_RUNNING="1", FAKE_EXISTS="1", BLD_LOCAL_LEDGER_PERMIT="untrusted")

    def run_update(self, **kwargs):
        return self.fixture.run_action("update", BLD_LOCAL_COST_SOURCE="SOURCE_PATH",
                                       BLD_LOCAL_COST_SOURCE_SHA256="0" * 64, EXPECT="1", **kwargs)

    def test_normal_update_clears_inherited_permit(self):
        self.assertEqual(self.fixture.run_action("update").returncode, 0)

    def test_cutover_is_private_and_only_up_receives_the_issued_permit(self):
        result = self.run_update()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.fixture.compose_actions(), ["build", "stop", "run", "up", "exec"])
        for private in ("SOURCE_PATH", "TOKEN", "untrusted"):
            self.assertNotIn(private, self.fixture.log.read_text() + result.stdout + result.stderr)

    def test_failed_recheck_leaves_old_service_running(self):
        self.assertNotEqual(self.run_update(BLOCK="recheck").returncode, 0)
        self.assertEqual(self.fixture.compose_actions(), ["build"])

    def test_failed_restore_stops_before_migration(self):
        self.assertNotEqual(self.run_update(BLOCK="backup").returncode, 0)
        self.assertEqual(self.fixture.compose_actions(), ["build", "stop"])
