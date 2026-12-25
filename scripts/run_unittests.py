"""Run discovery once. Require successful costing scenarios, not specific method names."""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import shutil
import sys
import unittest


TESTS = Path(__file__).resolve().parents[1] / "tests"
# These capabilities must not disappear with a deleted/renamed test file. Also
# discover new costing suites, including those owned by business sync and tubes.
REQUIRED_GROUPS = {
    "tests.test_money_gate", "tests.test_exact_commercial", "tests.test_costing_exact_money",
    "tests.test_tube_weights", "tests.test_tube_weight_sync", "tests.test_tube_code_identity", "tests.test_material_weights",
    "tests.test_quote_sheet_rules", "tests.test_inquiry_quote_prices", "tests.test_inquiry_result_js", "tests.test_contract_document_modules",
    "tests.test_costing_editor_state", "tests.test_costing_stamp_rate_editor", "tests.test_costing_transport",
    "tests.test_costing_pricing", "tests.test_costing_price_trial", "tests.test_costing_gate", "tests.test_costing_js", "tests.test_costing_service",
    "tests.test_costing_migration", "tests.test_business_sync_costing",
    "tests.test_business_sync_costing_permissions", "tests.test_tube_costs", "tests.test_tube_costs_web",
}


def costing_modules(root: Path = TESTS) -> set[str]:
    return REQUIRED_GROUPS | {f"tests.{path.stem}" for path in root.glob("test_*cost*.py")}


class PricingResult(unittest.TextTestResult):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.covered: set[str] = set()
        self.samples: set[str] = set()
        self.node_suites: set[str] = set()
        self.checked = 0

    def addSuccess(self, test: unittest.TestCase) -> None:
        super().addSuccess(test)
        module = type(test).__module__
        if module in self.modules:
            self.covered.add(module)
            self.samples.update(getattr(test, "verified_samples", ()))
            self.node_suites.update(getattr(test, "verified_node_suites", ()))
            self.checked += 1

    def omissions(self, samples: set[str], node_suites: set[str]) -> list[str]:
        missing = sorted(self.modules - self.covered)
        missing.extend(f"样单 {name}" for name in sorted(samples - self.samples))
        missing.extend(sorted(node_suites - self.node_suites))
        if not samples:
            missing.append("成本样单为空")
        if not node_suites:
            missing.append("成本前端测试为空")
        for test, reason in [*self.skipped, *self.expectedFailures]:
            if any(module + "." in test.id() for module in self.modules):
                missing.append(f"{test.id()} ({reason})")
        return missing

    modules: set[str] = costing_modules()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--costing", action="store_true")
    args = parser.parse_args()
    if os.environ.get("BLD_TEST_ISOLATION") != "1":
        raise SystemExit("请使用 uv run python scripts/verify.py 启动隔离测试。")
    if not shutil.which("node"):
        raise SystemExit("成本报价门禁需要 Node.js 执行编辑器检查，不能跳过。")
    from tests.costing_examples import EXAMPLES

    samples = set(EXAMPLES)
    node_suites = {file.name for file in (TESTS / "js").glob("costing*.test.mjs")}
    loader = unittest.defaultTestLoader
    suite = (loader.loadTestsFromNames(sorted(PricingResult.modules)) if args.costing
             else loader.discover("tests", top_level_dir="."))
    result = unittest.TextTestRunner(verbosity=2, resultclass=PricingResult).run(suite)
    assert isinstance(result, PricingResult)
    missing = result.omissions(samples, node_suites)
    if missing:
        print("成本报价门禁存在未通过或跳过的必测项", *missing, sep="\n", file=sys.stderr)
    if missing or not result.wasSuccessful():
        return 1
    print(f"成本报价门禁通过，{len(result.covered)} 个模块、{result.checked} 项测试，"
          f"覆盖 {len(samples)} 组业务样单和 {len(node_suites)} 个前端测试文件，未跳过。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
