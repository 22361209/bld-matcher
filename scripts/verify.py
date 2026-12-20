from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import re
import secrets
import shutil
import stat
import subprocess
import tarfile
import sys
import tempfile
import time
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
if __package__ in {None, ""} and str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
TYPECHECK_PATHS = ("app", "scripts", "tools", "app.py", "wsgi.py")
# Function-based pytest cases are not collected by unittest discovery.
PYTEST_MODULES = (
    "tests/test_customer_documents.py",
    "tests/test_customer_products.py",
    "tests/test_development_core.py",
    "tests/test_development_files.py",
    "tests/test_development_grid.py",
    "tests/test_development_lookup.py",
)


CATALOG_UI_MODULES = (
    "tests.test_web_product_catalog",
    "tests.test_bilingual_catalog",
    "tests.test_bilingual_catalog_outputs",
    "tests.test_product_catalog_navigation_js",
    "tests.test_product_option_picker_js",
    "tests.test_catalog_price_permissions",
)


COSTING_UI_MODULES = (
    "tests.test_costing_formal_web",
    "tests.test_costing_js",
    "tests.test_costing_editor_state",
    "tests.test_costing_plan_calculation",
)
INQUIRY_UI_MODULES = (
    "tests.test_inquiry_quick_navigation_js",
    "tests.test_inquiry_result_js",
    "tests.test_web_inquiry_interactions",
    "tests.test_web_inquiry_image_preview",
    "tests.test_web_inquiry_same_oe",
)


def run(command: list[str]) -> None:
    print("+", " ".join(command), flush=True)
    # Establish safe defaults before discovery imports any application module.
    # Each subprocess gets a fresh root, even if a previous suite left files.
    with tempfile.TemporaryDirectory(prefix="bld-verify-") as temporary:
        root = Path(temporary)
        env = dict(
            os.environ,
            BLD_DATA_DIR=str(root / "data"),
            BLD_UPLOAD_DIR=str(root / "uploads"),
            BLD_OUTPUT_DIR=str(root / "outputs"),
            BLD_TEST_ISOLATION="1",
            BLD_TEST_PROTECTED_DATA_DIR=os.environ.get("BLD_DATA_DIR", ""),
            SECRET_KEY=secrets.token_hex(32),
            INTERNAL_API_TOKEN="",
            DEFAULT_ADMIN_USERNAME="007",
            DEFAULT_ADMIN_PASSWORD=secrets.token_hex(32),
        )
        subprocess.run(command, cwd=ROOT, env=env, check=True)


def receipt_key(snapshot: Path, gate: str) -> str | None:
    """Reuse isolated regressions only on this host for an identical clean tree."""
    try:
        if subprocess.check_output(["git", "status", "--porcelain", "--untracked-files=normal"], cwd=ROOT):
            return None
        revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT).decode().strip()
        baseline = json.loads(snapshot.read_text(encoding="utf-8"))
        manifests = [baseline[name] for name in ("active", "image")]
        if any(not isinstance(m, dict) or m.get("format") != 1 or not isinstance(m.get("files"), dict)
               for m in manifests):
            return None
        node = subprocess.check_output(["node", "--version"], text=True).strip()
        payload = [revision, gate, manifests, platform.platform(), sys.version, node]
        return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
    except (OSError, ValueError, TypeError, KeyError, subprocess.CalledProcessError):
        return None


def receipt_path(key: str) -> Path | None:
    if os.name != "posix":
        return None
    directory = Path.home() / ".bld-matcher-release-verification"
    try:
        directory.mkdir(mode=0o700, exist_ok=True)
        attrs = directory.lstat()
        if not stat.S_ISDIR(attrs.st_mode) or attrs.st_uid != os.getuid() or attrs.st_mode & 0o077:
            return None
    except OSError:
        return None
    return directory / key


def receipt_is_current(path: Path) -> bool:
    try:
        attrs = path.lstat()
        return (stat.S_ISREG(attrs.st_mode) and attrs.st_uid == os.getuid()
                and not attrs.st_mode & 0o077 and 0 <= time.time() - attrs.st_mtime <= 7200
                and path.read_text(encoding="utf-8") == "verified\n")
    except (OSError, ValueError):
        return False


def save_receipt(path: Path) -> None:
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", delete=False, encoding="utf-8") as handle:
            temporary = Path(handle.name)
            handle.write("verified\n")
        try:
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)
    except OSError:
        # No receipt means the next release tests normally, not a failed release.
        pass


def commit_gate(base: str) -> tuple[str, list[str]]:
    from tools.quick_release import ReleaseError, committed_manifest, local_gate, pack

    def git(*args: str) -> bytes:
        return subprocess.check_output(["git", *args], cwd=ROOT)

    baseline = git("rev-parse", "--verify", "--end-of-options", f"{base}^{{commit}}").decode().strip()
    worktree = git("diff", "--name-only", "--no-renames", "-z", baseline)
    untracked = git("ls-files", "--others", "--exclude-standard", "-z")
    paths = {os.fsdecode(path) for path in (worktree + untracked).split(b"\0") if path}
    tests = sorted(path for path in paths if re.fullmatch(r"tests/test_[a-zA-Z0-9_]+\.py", path)
                   and (ROOT / path).is_file())
    if any(path.startswith((".github/", "tests/")) and path not in tests for path in paths):
        return "full", []
    with tempfile.TemporaryDirectory(prefix="bld-commit-gate-") as temporary:
        folder = Path(temporary)
        source, archive, snapshot = folder / "source.tar", folder / "base.tar", folder / "base.json"
        try:
            git("archive", "--format=tar", f"--output={archive}", baseline)
            manifest = committed_manifest(archive)
            snapshot.write_text(json.dumps({"active": manifest, "image": manifest}), encoding="utf-8")
            pack(ROOT, source)
            gate = local_gate(source, snapshot)
        except (ReleaseError, OSError, tarfile.TarError, subprocess.CalledProcessError):
            return "full", []
    if gate in {"full", "rebuild"}:
        return "full", []
    if gate == "none" and any(path not in tests and not (
        path.endswith(".md") and ("/" not in path or path.startswith("docs/") or path == "changes/README.md")
    ) for path in paths):
        return "full", []
    return gate, tests


def main() -> int:
    parser = argparse.ArgumentParser(description="运行 BLD 项目统一验收。")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--changed", action="store_true", help="提交前按实际 Git 差异选择通用、定向或全量验收。")
    modes.add_argument("--quick", action="store_true", help="运行合同、依赖、静态、协议检查和成本报价门禁。")
    modes.add_argument("--catalog-ui", action="store_true", help="运行通用检查和产品目录定向验收（仅供本机发布入口选择）。")
    modes.add_argument("--costing-ui", action="store_true", help="运行通用检查和成本界面定向验收。")
    modes.add_argument("--inquiry-ui", action="store_true", help="运行通用检查和询价界面定向验收。")
    modes.add_argument("--costing", action="store_true", help="仅运行隔离的成本报价门禁。")
    parser.add_argument("--base-ref", help="传给项目合同检查器的 Git 基准引用。")
    parser.add_argument("--release-snapshot", type=Path, help="可复用同机已验证的干净提交及相同运行差异。")
    args = parser.parse_args()

    tests = [sys.executable, "-m", "scripts.run_unittests"]
    if args.costing:
        run([*tests, "--costing"])
        return 0

    selected_gate, changed_tests = commit_gate(args.base_ref or "HEAD") if args.changed else ("full", [])
    if args.changed:
        print(f"提交前验收门槛：{selected_gate}", flush=True)

    contract = [sys.executable, "scripts/check_project_contract.py"]
    if args.base_ref:
        contract.extend(["--base-ref", args.base_ref])
    run(contract)
    if shutil.which("uv"):
        run(["uv", "lock", "--check"])
    run([sys.executable, "-m", "ruff", "check", "app", "scripts", "tests", "tools", "app.py", "wsgi.py"])
    run([sys.executable, "-m", "pyright", *TYPECHECK_PATHS])
    run([sys.executable, "-m", "compileall", "-q", "app", "tools", "scripts", "app.py", "wsgi.py"])
    run([sys.executable, "scripts/route_snapshot.py", "--check"])
    run([sys.executable, "scripts/openapi_snapshot.py", "--check"])
    gate = next((name for name in ("catalog_ui", "costing_ui", "inquiry_ui", "quick")
                 if getattr(args, name)), "full")
    key = receipt_key(args.release_snapshot, gate) if args.release_snapshot else None
    receipt = receipt_path(key) if key else None
    if receipt and receipt_is_current(receipt):
        print("同机、同提交、同运行差异的回归已通过；本次仍已执行通用检查。")
        return 0
    focused = ()
    if args.catalog_ui or selected_gate == "catalog-ui":
        focused = CATALOG_UI_MODULES
    elif args.costing_ui or selected_gate == "costing-ui":
        focused = COSTING_UI_MODULES
    elif args.inquiry_ui or selected_gate == "inquiry-ui":
        focused = INQUIRY_UI_MODULES
    if focused:
        run([sys.executable, "-m", "unittest", *focused])
    elif args.quick:
        run([*tests, "--costing"])
    elif selected_gate != "none":
        run(tests)
        run([sys.executable, "-m", "pytest", "-q", *PYTEST_MODULES])
    if args.changed and selected_gate != "full":
        remaining_tests = [path for path in changed_tests if path[:-3].replace("/", ".") not in focused]
        if remaining_tests:
            run([sys.executable, "-m", "pytest", "-q", *remaining_tests])
    if receipt and args.release_snapshot and receipt_key(args.release_snapshot, gate) == key:
        save_receipt(receipt)
    print("verification: ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
