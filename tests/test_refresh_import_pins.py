import importlib.util
import json
import shutil
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location(
    "refresh_import_pins", REPO / "tools/refresh_import_pins.py"
)
tool = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(tool)


def copy_tree(dst):
    files = [tool.SCANNER, *tool.MANIFESTS]
    for rel in tool.MANIFESTS:
        for entry in json.loads((REPO / rel).read_text())["files"]:
            files.append(entry["engine_path"])
    for rel in files:
        target = dst / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(REPO / rel, target)


class RefreshImportPinsTest(unittest.TestCase):
    def test_repo_pins_current(self):
        self.assertEqual(tool.run(REPO, False), [])

    def test_stale_detected_then_fixed_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            copy_tree(root)
            engine = root / "campaign_tool/records/gates/validate_findings.py"
            engine.write_bytes(engine.read_bytes() + b"\n# change\n")
            self.assertEqual(tool.main([], root), 1)
            stale = tool.run(root, False)
            self.assertTrue(any("validate_findings.py" in s for s in stale))
            self.assertTrue(any("records-gates-import.json" in s for s in stale))
            self.assertEqual(tool.main(["--fix"], root), 0)
            self.assertEqual(tool.run(root, False), [])
            self.assertEqual(tool.main([], root), 0)

    def test_unparseable_entry_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            copy_tree(root)
            path = root / tool.MANIFESTS[1]
            data = json.loads(path.read_text())
            entry = data["files"][0]
            data["files"][0] = {
                "engine_sha256": "0" * 64,
                "engine_path": entry["engine_path"],
            }
            path.write_text(json.dumps(data, indent=2))
            before = path.read_bytes()
            with self.assertRaises(SystemExit):
                tool.main(["--fix"], root)
            self.assertEqual(path.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
