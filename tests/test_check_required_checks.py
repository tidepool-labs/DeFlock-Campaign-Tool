import importlib.util
import json
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location(
    "check_required_checks", REPO / "tools/check_required_checks.py"
)
tool = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(tool)


class RequiredChecksDiffTest(unittest.TestCase):
    def test_diff_both_directions(self):
        result = tool.diff({"a", "b"}, {"b", "c"})
        self.assertEqual(result["declared_not_enforced"], ["a"])
        self.assertEqual(result["enforced_not_declared"], ["c"])

    def test_enforced_reads_contexts_and_checks(self):
        data = {"contexts": ["x"], "checks": [{"context": "y", "app_id": 1}]}
        self.assertEqual(tool.enforced_contexts(data), {"x", "y"})

    def test_strict_exit_code_and_repo_file_parses(self):
        with tempfile.TemporaryDirectory() as tmp:
            prot = Path(tmp) / "p.json"
            prot.write_text(json.dumps({"contexts": ["only-enforced"]}))
            self.assertEqual(tool.main(["--protection", str(prot)]), 0)
            self.assertEqual(tool.main(["--protection", str(prot), "--strict"]), 1)
        self.assertTrue(tool.declared_contexts())


if __name__ == "__main__":
    unittest.main()
