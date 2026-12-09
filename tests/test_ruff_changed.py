import importlib.util
import shutil
import subprocess
import tempfile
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
        g = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com"]
        with tempfile.TemporaryDirectory() as d:
            repo = Path(d)
            (repo / "a.py").write_text("x = 1\n")
            for a in (["init", "-b", "main"], ["add", "."], ["commit", "-m", "c"]):
                subprocess.run([*g, *a], cwd=repo, check=True, capture_output=True)
            self.assertEqual(tool.changed_python("HEAD", repo), [])

    @unittest.skipUnless(shutil.which("ruff"), "ruff not installed")
    def test_shallow_clone_flags_changed_file_only(self):
        g = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com"]
        with tempfile.TemporaryDirectory() as d:
            src, clone = Path(d) / "src", Path(d) / "clone"
            src.mkdir()
            run = lambda *a, cwd=src: subprocess.run(a, cwd=cwd, check=True, capture_output=True)
            run(*g, "init", "-b", "main")
            (src / "old.py").write_text("import os\n")
            run(*g, "add", ".")
            run(*g, "commit", "-m", "base")
            run(*g, "checkout", "-b", "pr")
            (src / "new.py").write_text("import sys\n")
            run(*g, "add", ".")
            run(*g, "commit", "-m", "pr")
            run("git", "clone", "--depth=1", "--branch", "pr", f"file://{src}", str(clone), cwd=d)
            run("git", "fetch", "--no-tags", "--depth=1", "origin", "+main:refs/remotes/origin/main", cwd=clone)
            self.assertEqual(tool.changed_python("origin/main", clone), ["new.py"])
            self.assertNotEqual(tool.main(["x", "origin/main"], clone), 0)

    @unittest.skipUnless(shutil.which("ruff"), "ruff not installed")
    def test_base_advancing_after_merge_snapshot_is_excluded(self):
        g = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com"]
        with tempfile.TemporaryDirectory() as d:
            src, clone = Path(d) / "src", Path(d) / "clone"
            src.mkdir()
            run = lambda *a, cwd=src: subprocess.run(a, cwd=cwd, check=True, capture_output=True)
            run(*g, "init", "-b", "main")
            (src / "old.py").write_text("import os\n")
            run(*g, "add", ".")
            run(*g, "commit", "-m", "base")
            run(*g, "checkout", "-b", "pr")
            (src / "new.py").write_text("x = 1\n")
            run(*g, "add", ".")
            run(*g, "commit", "-m", "pr")
            run(*g, "checkout", "-b", "merge", "main")
            (src / "mid.py").write_text("x = 2\n")
            run(*g, "add", ".")
            run(*g, "commit", "-m", "main moves")
            run(*g, "merge", "--no-ff", "-m", "merge", "pr")
            run(*g, "checkout", "main")
            (src / "mid.py").write_text("x = 2\n")
            (src / "debt.py").write_text("import json\n")
            run(*g, "add", ".")
            run(*g, "commit", "-m", "main advances after snapshot")
            run("git", "clone", "--depth=2", "--branch", "merge", f"file://{src}", str(clone), cwd=d)
            run("git", "fetch", "--no-tags", "--depth=1", "origin", "+main:refs/remotes/origin/main", cwd=clone)
            self.assertEqual(tool.changed_python("origin/main", clone), ["new.py"])
            self.assertEqual(tool.main(["x", "origin/main"], clone), 0)


if __name__ == "__main__":
    unittest.main()
