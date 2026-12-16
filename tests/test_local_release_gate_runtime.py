from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tools import quick_runtime


class LocalReleaseGateRuntimeTests(unittest.TestCase):
    def test_version_change_stops_before_reading_or_switching_candidate(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            with (
                patch.object(quick_runtime, "STORE", root),
                patch.object(quick_runtime, "CURRENT", root / "current"),
                patch.object(quick_runtime, "PENDING", root / "pending"),
                patch.object(quick_runtime, "unpack") as unpack,
            ):
                quick_runtime.CURRENT.write_text("a" * 40)
                with self.assertRaisesRegex(RuntimeError, "验证期间运行版本发生变化"):
                    quick_runtime.apply("b" * 40, expected_current="image")
                self.assertEqual(quick_runtime.selected(), "a" * 40)
                unpack.assert_not_called()
