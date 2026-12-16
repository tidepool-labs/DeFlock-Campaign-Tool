"""Build contracts for the runner image. No Docker daemon or network required."""
from pathlib import Path
import re
import unittest


ROOT = Path(__file__).resolve().parents[2]
RECIPE = (ROOT / "runner/Dockerfile").read_text().splitlines()


class RunnerImageTests(unittest.TestCase):
    def test_base_is_pinned_by_digest(self):
        bases = [line for line in RECIPE if line.startswith("FROM ")]
        self.assertEqual(len(bases), 1)
        self.assertRegex(bases[0], r"^FROM mirror\.gcr\.io/library/python:3\.12-slim@sha256:[a-f0-9]{64} AS base$")

    def test_only_the_shared_hashed_wheels_are_installed(self):
        # test_flock_ocr_container already compares this lock to all runner pins.
        source = "container/flock-ocr/requirements.lock"
        self.assertTrue((ROOT / source).is_file())
        installs = [line for line in RECIPE if re.search(r"\bpip3?\s+install\b", line)]
        self.assertEqual(installs, ["RUN python3 -m pip install --require-hashes --only-binary=:all: -r requirements.lock"])
        self.assertLess(RECIPE.index(f"COPY {source} ./"), RECIPE.index(installs[0]))
