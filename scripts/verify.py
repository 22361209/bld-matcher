from __future__ import annotations

import argparse
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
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


def main() -> int:
    parser = argparse.ArgumentParser(description="运行 BLD 项目统一验收。")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--quick", action="store_true", help="运行合同、依赖、静态、协议检查和成本报价门禁。")
    modes.add_argument("--catalog-ui", action="store_true", help="运行通用检查和产品目录定向验收（仅供本机发布入口选择）。")
    modes.add_argument("--costing", action="store_true", help="仅运行隔离的成本报价门禁。")
    parser.add_argument("--base-ref", help="传给项目合同检查器的 Git 基准引用。")
    args = parser.parse_args()

    tests = [sys.executable, "-m", "scripts.run_unittests"]
    if args.costing:
        run([*tests, "--costing"])
        return 0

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
    if args.catalog_ui:
        run([sys.executable, "-m", "unittest", *CATALOG_UI_MODULES])
    elif args.quick:
        run([*tests, "--costing"])
    else:
        run(tests)
        run([sys.executable, "-m", "pytest", "-q", *PYTEST_MODULES])
    print("verification: ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
