import importlib.util
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("ruff_changed", REPO / "tools/ruff_changed.py")
tool = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(tool)


class RuffChangedTest(unittest.TestCase):
    def test_rules_are_the_agreed_set(self):
        self.assertEqual(tool.RULES, "F401,F841,E9")

    def test_no_diff_against_head_lists_nothing(self):
        self.assertEqual(tool.changed_python("HEAD"), [])


if __name__ == "__main__":
    unittest.main()
