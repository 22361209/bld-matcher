from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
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


def run(command: list[str]) -> None:
    print("+", " ".join(command), flush=True)
    subprocess.run(command, cwd=ROOT, check=True)


def main() -> int:
    parser = argparse.ArgumentParser(description="运行 BLD 项目统一验收。")
    parser.add_argument("--quick", action="store_true", help="跳过完整单元测试，保留合同、依赖、静态和协议检查。")
    parser.add_argument("--base-ref", help="传给项目合同检查器的 Git 基准引用。")
    args = parser.parse_args()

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
    if not args.quick:
        run([sys.executable, "-m", "unittest", "discover", "-v"])
        run([sys.executable, "-m", "pytest", "-q", *PYTEST_MODULES])
    print("verification: ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
