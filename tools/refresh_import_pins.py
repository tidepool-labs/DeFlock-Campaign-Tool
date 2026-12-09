#!/usr/bin/env python3
"""Check or refresh import-manifest engine pins and scanner approvals.

Replaces the manual "Import-manifest pin refresh checklist" in AGENTS.md.
Check mode (default) exits 1 and names each stale pin; --fix rewrites, in order:
1. each manifest entry's engine_sha256 from the final bytes of its engine_path file,
2. the whole-file digest of each manifest in APPROVED_MANIFESTS of
   tools/check_secret_report.py (the adjacent 16-char literal block).
Only those digests change; source_sha256/schema_sha256 are never touched.

Usage:
  python3 tools/refresh_import_pins.py         # report stale pins
  python3 tools/refresh_import_pins.py --fix   # rewrite them
"""
import argparse
import hashlib
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCANNER = "tools/check_secret_report.py"
MANIFESTS = ("docs/records-intake-import.json", "docs/records-gates-import.json")
ENTRY = re.compile(
    r'("engine_path": "([^"]+)",\s*"engine_sha256": ")([a-f0-9]{64})(")'
)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def refresh_manifest(root, rel, fix):
    path = root / rel
    text = path.read_text(encoding="utf-8")
    stale = []

    def sub(match):
        engine = root / match.group(2)
        new = sha(engine.read_bytes())
        if new != match.group(3):
            stale.append(f"{rel}: engine_sha256 for {match.group(2)}")
        return match.group(1) + new + match.group(4)

    new_text, count = ENTRY.subn(sub, text)
    entries = json.loads(text)["files"]
    if count != len(entries):
        raise SystemExit(
            f"{rel}: updated {count} of {len(entries)} manifest entries; "
            "expected engine_path then engine_sha256 on adjacent keys"
        )
    json.loads(new_text)
    if fix and new_text != text:
        path.write_bytes(new_text.encode("utf-8"))
    return stale


def approval_block(rel, digest):
    parts = [digest[i:i + 16] for i in range(0, 64, 16)]
    lines = "".join(f"        '{p}'  # pragma: allowlist secret\n" for p in parts)
    return f"    '{rel}': (\n{lines}    ),\n"


def refresh_scanner(root, fix):
    path = root / SCANNER
    text = path.read_text(encoding="utf-8")
    stale = []
    for rel in MANIFESTS:
        digest = sha((root / rel).read_bytes())
        pattern = re.compile(
            r"    '" + re.escape(rel) + r"': \(\n(?:        '[a-f0-9]{16}'  # pragma: allowlist secret\n){4}    \),\n"
        )
        found = pattern.search(text)
        if not found:
            raise SystemExit(f"{SCANNER}: no approval block for {rel}")
        block = approval_block(rel, digest)
        if found.group(0) != block:
            stale.append(f"{SCANNER}: APPROVED_MANIFESTS {rel}")
            text = text[:found.start()] + block + text[found.end():]
    if fix and stale:
        path.write_bytes(text.encode("utf-8"))
    return stale


def run(root, fix):
    stale = []
    for rel in MANIFESTS:
        stale += refresh_manifest(root, rel, fix)
    stale += refresh_scanner(root, fix)
    return stale


def main(argv=None, root=ROOT):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--fix", action="store_true", help="rewrite stale pins")
    args = parser.parse_args(argv)
    stale = run(Path(root), args.fix)
    for item in stale:
        print(("fixed: " if args.fix else "STALE: ") + item)
    if not stale:
        print("import pins current")
    return 0 if args.fix or not stale else 1


if __name__ == "__main__":
    sys.exit(main())
