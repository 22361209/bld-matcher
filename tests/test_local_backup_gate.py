"""Use docker_local.sh, real local checks, synthetic SQLite and simulated Docker Desktop."""
from contextlib import closing
from pathlib import Path
import sqlite3
import subprocess
import sys
import unittest

from tests import test_docker_local as desktop
from tools import backup_local_runtime as backup


DRIVER = r'''
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import sys

root = Path(os.environ["FAKE_PROJECT"])
name, args = Path(sys.argv[0]).name, sys.argv[1:]
with open(os.environ["FAKE_LOG"], "a") as log:
    log.write(json.dumps({"command": name, "args": args}) + "\n")
sys.path.insert(0, os.environ["REPO"])
from tools import backup_local_runtime as backup, local_release_gate as gate

backup.PROJECT_DIR = gate.desktop.PROJECT_DIR = root
backup.ensure_service_stopped = lambda *args: None
old, candidate = ("sha256:" + char * 64 for char in "ab")
gate.desktop.desktop_identity = lambda stopped: (
    "container", (root / "image").read_text() if (root / "image").exists() else old, "env")
env = hashlib.sha256((root / ".env").read_bytes()).hexdigest()
files = {key: "0" * 64 for key in ("Dockerfile", "app.py", "app/database.py", "app/migrations.py",
                                  "tools/local_release_gate.py", "tools/quick_runtime.py")}
files["compose.local.yml"] = hashlib.sha256((root / "compose.local.yml").read_bytes()).hexdigest()
manifest = {"format": 1, "files": files}
scenario = os.environ.get("SCENARIO")
if name == "uv":
    if "pack" in args:
        Path(args[-1]).write_bytes(b"synthetic package")
        sys.exit()
    if "local-gate" in args:
        print("catalog-ui")
        sys.exit()
    if "-c" in args:
        print("c" * 40)
        sys.exit()
    if "scripts/verify.py" in args:
        sys.exit()
    if "tools/backup_local_runtime.py" in args:
        sys.exit(backup.main(["--project-dir", str(root), "--backup-root", os.environ["BACKUPS"]]))
    if "tools.local_release_gate" in args:
        gate.main(args[4:])
    else:
        sys.exit(90)
elif name == "git":
    print("d" * 40)
elif name == "docker":
    assert args[:2] == ["--context", "desktop-linux"]
    args = args[2:]
    if args[0] == "context":
        print("unix:///fake.sock")
    elif args[0] == "info":
        print("linux")
    elif "verification-snapshot" in args:
        print(json.dumps({"version": "c" * 40, "image": manifest, "active": manifest}))
    elif args[0] == "inspect" and "env-sha256" in args[-2]:
        print(env)
    elif args[0] == "inspect":
        print(str(root) + "|bld-local|true")
    elif args[:2] == ["image", "inspect"]:
        print(candidate if args[-1] == "bld-matcher:local" else old, '[1,2,3,4]')
    elif args[0] == "run" and old in args:
        print(json.dumps(manifest))
    elif args[0] == "run":
        files["app/unknown.py" if scenario == "unknown" else "static/a.css"] = "1" * 64
        files["changes/test.json"] = hashlib.sha256((root / "changes/test.json").read_bytes()).hexdigest()
        print(json.dumps(manifest))
    elif "running" in args:
        if scenario == "overlay":
            sys.exit(1)
        print(json.dumps(manifest))
    elif "actions" in args:
        pin = json.loads(Path(args[args.index("--project-directory") + 5]).read_text())["services"]["bld-matcher"]
        assert pin["image"] == candidate and len(pin["volumes"]) == 3
        assert all(path.endswith(":ro") for path in pin["volumes"])
        for folder in backup.RUNTIME_DIRS:
            os.environ["BLD_" + folder.rstrip("s").upper() + "_DIR"] = str(root / folder)
        os.environ["BLD_TEST_ISOLATION"] = "1"
        if scenario == "failed-race":
            (root / "uploads/changed").write_text("changed")
            sys.exit(13)
        gate.check_actions()
        if scenario == "race":
            (root / "uploads/changed").write_text("changed")
    elif "up" in args and args.count("-f") == 2:
        image = json.loads(Path(args[args.index("up")-1]).read_text())["services"]["bld-matcher"]["image"]
        (root / "image").write_text(image)
        if image == candidate and scenario in ("startup", "probe"):
            with sqlite3.connect(root / "data/products.sqlite3") as db:
                db.execute("INSERT INTO products (bld_no,created_at,updated_at) VALUES ('latest','','')")
            if scenario == "startup":
                sys.exit(11)
    elif "scripts.runtime_probe" in args and (root / "image").exists():
        if scenario == "probe" and (root / "image").read_text() == candidate:
            sys.exit(12)
'''


class BackupGateTests(unittest.TestCase):
    def setUp(self):
        import tempfile

        self.shell = desktop.DockerLocalTests()
        self.shell.setUp()
        self.addCleanup(self.shell.doCleanups)
        self.root = self.shell.root
        self.backups = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for variable in ("BLD_DATA_DIR", "BLD_UPLOAD_DIR", "BLD_OUTPUT_DIR", "BLD_TEST_ISOLATION",
                         "BLD_LOCAL_COST_SOURCE", "BLD_LOCAL_COST_SOURCE_SHA256"):
            self.shell.env.pop(variable, None)
        self.shell.env.update(REPO=str(backup.PROJECT_DIR), BACKUPS=str(self.backups), DEFAULT_ADMIN_USERNAME="007",
                              DEFAULT_ADMIN_PASSWORD="synthetic-password", SECRET_KEY="synthetic-test-only-secret" * 2)
        for name in ("uv", "docker", "git"):
            path = self.root / "bin" / name
            path.write_text("#!" + sys.executable + "\n" + DRIVER)
            path.chmod(0o755)
        for name in (*backup.RUNTIME_DIRS, "changes"):
            (self.root / name).mkdir()
        (self.root / "compose.local.yml").write_text("synthetic")
        (self.root / "changes/test.json").write_text(
            '{"impact":{"data":"none","api":"compatible","operations":"quick-update"}}')
        (self.root / "data/product_images/thumbs").mkdir(parents=True)
        subprocess.run([sys.executable, "-m", "scripts.init_database"], cwd=backup.PROJECT_DIR, check=True,
                       env=dict(self.shell.env, BLD_DATA_DIR=str(self.root / "data"), BLD_TEST_ISOLATION="1",
                                BLD_UPLOAD_DIR=str(self.root / "uploads"), BLD_OUTPUT_DIR=str(self.root / "outputs")),
                       capture_output=True)
        self.database = self.root / backup.DATABASE_PATHS[0]

    def publish(self, scenario="", *, success=True, fresh=False):
        self.shell.log.write_text("")
        result = self.shell.run_action("update", SCENARIO=scenario)
        detail = result.stdout + result.stderr
        self.assertEqual(result.returncode == 0, success, detail)
        calls = self.shell.log.read_text()
        self.assertEqual("tools/backup_local_runtime.py" in calls, fresh, detail)
        self.assertEqual("--apply" in calls, fresh, detail)
        self.assertEqual("scripts.init_database" in calls, fresh, detail)
        if fresh:
            self.assertTrue(list(self.backups.glob("*/manifest.json")))
        else:
            self.assertFalse(list(self.backups.iterdir()))
        return detail

    def test_quick_preserves_gate_and_overlay_without_scanning(self):
        result = self.shell.run_action("quick-update")
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.shell.log.read_text()
        self.assertIn("--catalog-ui", calls)
        self.assertIn('"--expected-current", "' + "c" * 40 + '"', calls)
        for forbidden in ("tools.local_release_gate", "backup_local_runtime", "migrate_product_images", '"stop"'):
            self.assertNotIn(forbidden, calls)

    def test_missing_admin_requires_backup(self):
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("UPDATE users SET username='other'")
        self.assertIn("初始化会写入管理员", self.publish(fresh=True))

    def test_safe_rebuild(self):
        before = backup._inventory(self.root)
        self.publish()
        self.assertEqual(before, backup._inventory(self.root))
        self.assertEqual((self.root / "image").read_text(), "sha256:" + "b" * 64)
        self.assertFalse((self.root / "data/product_image_migration_report.json").exists())

    def test_empty_wal_and_image_retention_before_build(self):
        Path(str(self.database) + "-wal").touch()
        Path(str(self.database) + "-shm").touch()
        self.publish()
        calls = self.shell.log.read_text()
        self.assertLess(calls.index('"image", "tag"'), calls.index('"build"'))

    def test_committed_wal_migration_is_not_ignored(self):
        with closing(sqlite3.connect(self.database)) as db:
            db.execute("PRAGMA wal_autocheckpoint=0")
            db.execute("DELETE FROM schema_migrations")
            db.commit()
            self.assertGreater(Path(str(self.database) + "-wal").stat().st_size, 0)
            self.assertIn("数据库待迁移", self.publish(fresh=True))

    def test_failed_preflight_cannot_migrate_changed_data(self):
        self.publish("failed-race", success=False)
        self.assertNotIn('"up"', self.shell.log.read_text())

    def test_startup_failure(self):
        self.check_rollback("startup")

    def test_probe_failure(self):
        self.check_rollback("probe")

    def check_rollback(self, scenario):
        self.assertIn("已恢复原镜像", self.publish(scenario, success=False))
        self.assertEqual((self.root / "image").read_text(), "sha256:" + "a" * 64)
        with closing(sqlite3.connect(self.database)) as db, db:
            self.assertEqual(db.execute("SELECT bld_no FROM products").fetchall(), [("latest",)])

    def test_changed_during_preflight_blocks_start(self):
        self.publish("race", success=False)
        self.assertNotIn('"up"', self.shell.log.read_text())

    def test_unknown_and_overlay_force_backup(self):
        for scenario in ("unknown", "overlay"):
            self.publish(scenario, fresh=True)

    def test_pending_migrations(self):
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("INSERT INTO products (bld_no,image_path,created_at,updated_at) VALUES ('A','data_product_images/a.jpg','','')")
        (self.root / "data/product_images/a.jpg").write_bytes(b"not webp")
        self.assertIn("图片迁移", self.publish(fresh=True))
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("DELETE FROM products")
            db.execute("DELETE FROM schema_migrations")
        self.assertIn("数据库待迁移", self.publish(fresh=True))
