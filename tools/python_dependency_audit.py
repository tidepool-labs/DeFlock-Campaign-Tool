#!/usr/bin/env python3
"""Fail a PR that changes Python pins and adds a high or critical advisory.

Reads the exact ``name==version`` pins of the installed requirement files
(``requirements*.txt`` at the top level and the OCR image lock) on the base
(default HEAD^1, the first parent of the CI merge commit) and on HEAD, and
asks the public OSV API (https://osv.dev) which advisories affect them. Only
package names and versions are sent. The check fails when HEAD has a high or
critical advisory for a package that the base did not already have, so a
partial fix can still merge. An advisory without a GitHub severity counts as
blocking. PRs that change no pin file skip without a network call. It reads
files with git and imports nothing from the repo.

Usage:
  python3 tools/python_dependency_audit.py              # base HEAD^1
  python3 tools/python_dependency_audit.py --base REV

Exit 0 pass or skip, 1 new advisory, 2 audit unavailable (fails closed).
"""
import argparse
import fnmatch
import json
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request

OSV = "https://api.osv.dev/v1"
PIN_GLOBS = ("requirements*.txt", "container/flock-ocr/requirements.lock")
BLOCKING = {"HIGH", "CRITICAL"}
BATCH = 500
PIN = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)(?:\[[^\]]*\])?\s*==(?!=)\s*([^\s;\\]+)")


class Unavailable(Exception):
    """The audit cannot give a trustworthy answer."""


def normalize(name):
    return re.sub(r"[-_.]+", "-", name).lower()


def parse_pins(text):
    """Exact pins as {normalized name: {version}}; ranges, options and hashes are ignored."""
    pins = {}
    for line in text.splitlines():
        line = line.split("#", 1)[0].strip()
        match = PIN.match(line)
        if match:
            pins.setdefault(normalize(match.group(1)), set()).add(match.group(2))
    return pins


def git(repo, *args):
    return subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True)


def pin_files(repo, rev):
    res = git(repo, "ls-tree", "-r", "--name-only", rev)
    if res.returncode != 0:
        raise Unavailable(f"cannot list {rev}: {res.stderr.strip()}")
    return sorted(p for p in res.stdout.splitlines()
                  if p == PIN_GLOBS[1] or ("/" not in p and fnmatch.fnmatchcase(p, PIN_GLOBS[0])))


def pins_at(repo, rev):
    """{package: {version: [files]}} for every pin file at rev."""
    out = {}
    for path in pin_files(repo, rev):
        res = git(repo, "show", f"{rev}:{path}")
        if res.returncode != 0:
            raise Unavailable(f"cannot read {rev}:{path}")
        for name, versions in parse_pins(res.stdout).items():
            for version in versions:
                out.setdefault(name, {}).setdefault(version, []).append(path)
    return out


def _request(url, body=None):
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
    last = None
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.load(resp)
        except (urllib.error.URLError, TimeoutError, ValueError) as error:
            last = error
            if attempt < 2:
                time.sleep(2 * (attempt + 1))
    raise Unavailable(f"{url}: {last}")


def post_json(url, body):
    return _request(url, body)


def get_json(url):
    return _request(url)


def affected_ids(pins):
    """{(package, version): {advisory id}} from OSV querybatch."""
    pairs = sorted((name, version) for name, versions in pins.items() for version in versions)
    found = {}
    for start in range(0, len(pairs), BATCH):
        chunk = pairs[start:start + BATCH]
        queries = [{"package": {"name": n, "ecosystem": "PyPI"}, "version": v} for n, v in chunk]
        reply = post_json(f"{OSV}/querybatch", {"queries": queries})
        results = reply.get("results") if isinstance(reply, dict) else None
        if not isinstance(results, list) or len(results) != len(chunk):
            raise Unavailable("OSV querybatch returned an unexpected result list")
        for pair, result in zip(chunk, results):
            if not isinstance(result, dict) or result.get("next_page_token"):
                raise Unavailable(f"OSV result for {pair[0]} {pair[1]} is paged or malformed")
            found[pair] = result_ids(result, pair)
    return found


def result_ids(result, pair):
    """Advisory ids of one querybatch result. OSV omits ``vulns`` when none apply; any other shape fails closed."""
    if "vulns" not in result:
        return set()
    vulns = result["vulns"]
    if not isinstance(vulns, list) or not all(
            isinstance(v, dict) and isinstance(v.get("id"), str) and v["id"] for v in vulns):
        raise Unavailable(f"OSV result for {pair[0]} {pair[1]} has a malformed vulns field")
    return {v["id"] for v in vulns}


def fetch_record(vid, cache):
    """The OSV record for vid; a reply whose fields this audit reads have the wrong type fails closed."""
    if vid not in cache:
        record = get_json(f"{OSV}/vulns/{vid}")
        aliases = record.get("aliases", []) if isinstance(record, dict) else None
        if not isinstance(record, dict) \
                or not isinstance(aliases, list) or not all(isinstance(a, str) for a in aliases) \
                or not isinstance(record.get("database_specific") or {}, dict):
            raise Unavailable(f"OSV record {vid} is malformed")
        cache[vid] = record
    return cache[vid]


def by_package(found):
    out = {}
    for (name, _version), ids in found.items():
        out.setdefault(name, set()).update(ids)
    return out


def severity(record, cache):
    """GitHub severity of the record or of its GHSA alias; None if neither has one."""
    for candidate in [record.get("id", "")] + sorted(record.get("aliases") or []):
        if not candidate.startswith("GHSA-"):
            continue
        rec = record if candidate == record.get("id") else fetch_record(candidate, cache)
        level = (rec.get("database_specific") or {}).get("severity")
        if level:
            return str(level).upper()
    return None


def new_blocking(base, head):
    """Blocking advisories on head pins that the same package did not have on base."""
    base_ids = by_package(affected_ids(base))
    head_found = affected_ids(head)
    head_ids = by_package(head_found)
    cache, rows = {}, []
    for (name, version), ids in sorted(head_found.items()):
        for vid in sorted(ids - base_ids.get(name, set())):
            record = fetch_record(vid, cache)
            if record.get("withdrawn"):
                continue
            aliases = set(record.get("aliases") or [])
            if aliases & base_ids.get(name, set()):
                continue  # Same advisory under another id was already on the base.
            if not vid.startswith("GHSA-") and any(a.startswith("GHSA-") for a in aliases & head_ids[name]):
                continue  # Reported once, under its GHSA id.
            level = severity(record, cache)
            if level is None or level in BLOCKING:
                files = ", ".join(sorted(set(head[name][version])))
                summary = (record.get("summary") or "").strip()
                rows.append(f"{level or 'UNRATED'} {vid} {name} {version} ({files}) {summary}".strip())
    return rows


def main(argv=None, repo="."):
    parser = argparse.ArgumentParser(description="Fail a PR that adds a high or critical Python advisory.")
    parser.add_argument("--base", default="HEAD^1")
    args = parser.parse_args(argv)
    try:
        diff = git(repo, "diff", "--quiet", args.base, "HEAD", "--",
                   *(f":(glob){g}" for g in PIN_GLOBS))
        if diff.returncode == 0:
            print(f"No Python pin change against {args.base}; dependency audit skipped.")
            return 0
        if diff.returncode != 1:
            raise Unavailable(f"git diff against {args.base} failed: {diff.stderr.strip()}")
        rows = new_blocking(pins_at(repo, args.base), pins_at(repo, "HEAD"))
    except Unavailable as error:
        print(f"::error::Python dependency audit unavailable, failing closed: {error}")
        return 2
    for row in rows:
        print(f"::error::New {row}")
    if rows:
        print(f"{len(rows)} high/critical or unrated advisor{'y' if len(rows) == 1 else 'ies'} added by this change.")
        return 1
    print(f"No new high/critical Python advisory against {args.base}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
