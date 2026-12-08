#!/usr/bin/env python3
"""Diff the declared required checks against what GitHub enforces on main.

.github/required-checks.json is a declared list; branch protection is what is
enforced. Nothing kept them in step (audit 12-08: 34 declared, 14 enforced).
This read-only tool prints the drift. It changes nothing.

Usage:
  python3 tools/check_required_checks.py                      # live, via gh api
  python3 tools/check_required_checks.py --protection FILE    # saved API JSON
  python3 tools/check_required_checks.py --strict             # exit 1 on drift
"""
import argparse
import json
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
DECLARED = REPO / ".github" / "required-checks.json"
API = "repos/tidepool-labs/DeFlock-Campaign-Tool/branches/main/protection/required_status_checks"


def declared_contexts(path=DECLARED):
    data = json.loads(Path(path).read_text())
    return {c["context"] for c in data["required_checks"]}


def enforced_contexts(data):
    contexts = set(data.get("contexts") or [])
    contexts.update(c["context"] for c in data.get("checks") or [])
    return contexts


def diff(declared, enforced):
    return {
        "declared_not_enforced": sorted(declared - enforced),
        "enforced_not_declared": sorted(enforced - declared),
    }


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--protection", help="saved required_status_checks JSON (default: gh api)")
    ap.add_argument("--declared", default=str(DECLARED))
    ap.add_argument("--strict", action="store_true", help="exit 1 when the sets differ")
    args = ap.parse_args(argv)
    if args.protection:
        raw = Path(args.protection).read_text()
    else:
        raw = subprocess.run(["gh", "api", API], check=True, capture_output=True, text=True).stdout
    result = diff(declared_contexts(args.declared), enforced_contexts(json.loads(raw)))
    for key, names in result.items():
        print(f"{key} ({len(names)}):")
        for name in names:
            print(f"  {name}")
    drift = any(result.values())
    return 1 if drift and args.strict else 0


if __name__ == "__main__":
    sys.exit(main())
