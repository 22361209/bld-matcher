import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch


def exercise_early_factory():
    from app.modules.materials.factory import get_material_service
    from app.platform import api_auth as original_auth
    from tests import web_app_test_base as fixture

    checks = unittest.TestCase()
    runtime = Path(os.environ["BLD_DATA_DIR"])
    protected = Path(sys.argv[1])
    checks.assertNotEqual(runtime, protected)
    checks.assertEqual(os.environ.get("BLD_TEST_ISOLATION"), "1")
    sentinel = protected / "products.sqlite3"
    protected_alias = protected.parent / "original-linked.db"
    protected_symlink = protected.parent / "original-symlink.db"
    protected_symlink.symlink_to(sentinel)

    def check_process_guard():
        # The alias was captured before tests installed any fixture or mock.
        from __main__ import early_connect

        # Test the directory rule with one link before exercising the separate
        # hard-link rule. Otherwise either rule could mask a regression in the other.
        for path in (sentinel, protected_symlink, sentinel.as_uri() + "?mode=rw"):
            with checks.assertRaisesRegex(RuntimeError, "Test process blocked a runtime SQLite"):
                early_connect(path, uri=True)
        os.link(sentinel, protected_alias)
        try:
            with checks.assertRaisesRegex(RuntimeError, "Test process blocked a runtime SQLite"):
                early_connect(protected_alias)
        finally:
            protected_alias.unlink()
        checks.assertEqual(sentinel.read_bytes(), b"original fixture")

    check_process_guard()
    other = runtime.parent / "independent"
    other.mkdir()
    runtime.mkdir()
    original = runtime / "products.sqlite3"
    original.write_bytes(b"untouched runtime fixture")
    link = other / "linked.sqlite3"
    os.link(original, link)
    symlink = other / "symlink.sqlite3"
    symlink.symlink_to(original)
    original_connect = sqlite3.connect
    checks.assertIn((fixture.PROJECT_ROOT / "data").resolve(), fixture._runtime_data_dirs)
    # Model the default directory too, using only temporary files.
    with patch.object(fixture, "_runtime_data_dirs", {runtime.parent / "default-data"}):
        for _ in range(2):
            fixture.WebAppTestBase.setUpClass()
            try:
                check_process_guard()
                with checks.assertRaisesRegex(RuntimeError, "Initialize the fixture first"):
                    get_material_service().save_item({"model": "TEST", "code": "A", "part": "主板"}, actor="test")
                for path in (link, symlink, original.as_uri() + "?mode=rw"):
                    with checks.assertRaisesRegex(RuntimeError, "blocked a runtime SQLite"):
                        sqlite3.connect(path, uri=True)
                for allowed in (fixture.WebAppTestBase.web.DB_PATH, other / "separate.db", ":memory:"):
                    with closing(sqlite3.connect(allowed)) as db:
                        checks.assertEqual(db.execute("SELECT 1").fetchone(), (1,))
            finally:
                fixture.WebAppTestBase.tearDownClass()
            checks.assertIs(sqlite3.connect, original_connect)
            checks.assertIs(sys.modules["app.platform.api_auth"], original_auth)
            checks.assertEqual(Path(os.environ["BLD_DATA_DIR"]), runtime)
            check_process_guard()
        checks.assertEqual(original.read_bytes(), b"untouched runtime fixture")


class TestWebAppIsolation(unittest.TestCase):
    def test_isolation_requires_explicit_directories_outside_protected_data(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            protected = root / "original"
            protected.mkdir()
            alias = root / "alias"
            alias.symlink_to(protected, target_is_directory=True)
            safe = dict(os.environ, BLD_TEST_ISOLATION="1", BLD_TEST_PROTECTED_DATA_DIR=str(protected),
                        BLD_DATA_DIR=str(root / "data"), BLD_UPLOAD_DIR=str(root / "uploads"),
                        BLD_OUTPUT_DIR=str(root / "outputs"))
            for key, value in (("BLD_DATA_DIR", ""), ("BLD_UPLOAD_DIR", str(protected / "sub")),
                               ("BLD_OUTPUT_DIR", str(alias)), ("BLD_DATA_DIR", "relative")):
                with self.subTest(setting=key, value=value):
                    result = subprocess.run(
                        [sys.executable, "-c", "import app.config"],
                        env={**safe, key: value}, cwd=Path(__file__).resolve().parents[1],
                        capture_output=True, text=True, timeout=10,
                    )
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn(f"隔离测试必须为 {key}", result.stderr)
            self.assertEqual(list(protected.iterdir()), [])

    def test_early_bound_material_factory_cannot_connect_to_original_database(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            protected = root / "original data"
            protected.mkdir()
            (protected / "products.sqlite3").write_bytes(b"original fixture")
            env = dict(os.environ, BLD_DATA_DIR=str(root / "original data"), BLD_UPLOAD_DIR=str(root / "uploads"),
                       BLD_OUTPUT_DIR=str(root / "outputs"), SECRET_KEY="test-secret")
            result = subprocess.run(
                [sys.executable, "-c",
                 "from sqlite3 import connect as early_connect; "
                 "from tests.test_web_app_isolation import exercise_early_factory; exercise_early_factory()",
                 str(protected)],
                env=env, cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual([entry.name for entry in protected.iterdir()], ["products.sqlite3"])
