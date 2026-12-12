"""Isolate the entire test process, including collection and non-web tests."""
from __future__ import annotations

import atexit
import os
import secrets
import sys
import tempfile
from pathlib import Path
from urllib.parse import unquote, urlsplit


def _isolate_tests() -> None:
    project = Path(__file__).resolve().parents[1]
    roots = {(project / name).resolve() for name in ("data", "uploads", "outputs")}
    for original in (
        os.environ.get("BLD_TEST_PROTECTED_DATA_DIR"),
        os.environ.get("BLD_DATA_DIR"),
        getattr(sys.modules.get("app.config"), "DATA_DIR", None),
    ):
        if original:
            roots.add(Path(original).expanduser().resolve())

    def reject_runtime_connection(event, args):
        if event != "sqlite3.connect":
            return
        name = os.fsdecode(args[0])
        if not name or name == ":memory:":
            return
        filename = unquote(urlsplit(name).path) if name.startswith("file:") else name
        path = Path(filename).resolve()
        blocked = any(parent in roots for parent in path.parents)
        # Disposable SQLite files need only one name. Reject all hard links
        # without looking up a live database to compare inode numbers.
        if blocked or (path.is_file() and path.stat().st_nlink > 1):
            raise RuntimeError("Test process blocked a runtime SQLite connection. Use a disposable fixture.")

    # This hook also covers early-bound sqlite3.connect references and survives
    # reloading the application modules or leaving a WebAppTestBase fixture.
    sys.addaudithook(reject_runtime_connection)
    sandbox = tempfile.TemporaryDirectory(prefix="bld-test-discovery-")
    atexit.register(sandbox.cleanup)
    root = Path(sandbox.name)
    os.environ.update(
        BLD_TEST_ISOLATION="1",
        BLD_DATA_DIR=str(root / "data"),
        BLD_UPLOAD_DIR=str(root / "uploads"),
        BLD_OUTPUT_DIR=str(root / "outputs"),
        SECRET_KEY=secrets.token_hex(32),
        INTERNAL_API_TOKEN="",
        DEFAULT_ADMIN_USERNAME="007",
        DEFAULT_ADMIN_PASSWORD=secrets.token_hex(32),
    )


_isolate_tests()
