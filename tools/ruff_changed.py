#!/usr/bin/env python3
"""Run ruff F401/F841/E9 on the Python files a change touches (AGE-2156 item 2).

Two-dot tree diff (no merge-base, works in a shallow PR checkout
whose HEAD is the merge commit). Only files added/changed against the base are checked, so old debt elsewhere
never blocks a PR. Needs `ruff` on PATH (CI installs a pinned version).

Usage: python3 tools/ruff_changed.py [BASE_REF]   # default origin/main
"""
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
RULES = "F401,F841,E9"


def changed_python(base, repo=REPO):
    out = subprocess.run(
        ["git", "diff", "--name-only", "--diff-filter=ACMR", base, "HEAD", "--", "*.py"],
        cwd=repo, capture_output=True, text=True, check=True,
    ).stdout
    return [f for f in out.splitlines() if f.endswith(".py") and (repo / f).is_file()]


def main(argv, repo=REPO):
    base = argv[1] if len(argv) > 1 else "origin/main"
    files = changed_python(base, repo)
    if not files:
        print("ruff_changed: no changed Python files")
        return 0
    cmd = ["ruff", "check", "--select", RULES, "--isolated", *files]
    return subprocess.run(cmd, cwd=repo).returncode


if __name__ == "__main__":
    sys.exit(main(sys.argv))
