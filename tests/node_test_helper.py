from __future__ import annotations

import re
import shutil
import subprocess
import unittest
from pathlib import Path


def run_node_test(
    test_case: unittest.TestCase,
    node_test: Path,
    *,
    project_root: Path,
    verify_cases: bool = False,
) -> None:
    node = shutil.which("node")
    if not node:
        test_case.fail("Node.js 不可用，无法执行前端测试。")
    reporter = ["--test-reporter=tap"] if verify_cases else []
    completed = subprocess.run(
        [node, "--test", *reporter, str(node_test)],
        cwd=project_root,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    output = "\n".join(part for part in (completed.stdout, completed.stderr) if part)
    test_case.assertEqual(completed.returncode, 0, output)
    if verify_cases:
        # Node also reports an empty file as one passing test named after the file.
        names = re.findall(r"^ok [0-9]+ - (.+)$", completed.stdout, re.MULTILINE)
        cases = {name for name in names if Path(name).name != node_test.name}
        test_case.assertTrue(cases, output)
        test_case.assertRegex(output, r"(?m)^# tests [1-9][0-9]*$", output)
        test_case.assertRegex(output, r"(?m)^# pass [1-9][0-9]*$", output)
        for status in ("skipped", "cancelled", "todo"):
            test_case.assertRegex(output, rf"(?m)^# {status} 0$", output)
        # A loaded file only counts after Node ran real cases and all passed.
        test_case.__dict__.setdefault("verified_node_suites", set()).add(node_test.name)
