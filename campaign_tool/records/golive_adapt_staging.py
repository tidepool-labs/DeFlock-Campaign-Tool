"""Derive stage 17 (packets to website staging) live evidence from one proposal published to staging.

The first real staging publish is the proof (G's LEAN PROOF, 12-10): no publish-then-withdraw drill is required, and
``publish.rollback`` stays the undo. A proposal counts only when the processing ledger's ``staging_journal`` and the real
staging target agree that it was published to STAGING under ``publish.publish``'s own approval check:

* a complete publish (or correct) journal row whose release manifest and content on disk match the journal bytes and whose
  ``authority`` block carries all four digests, with ``approved_content_sha256`` equal to the released ``content_sha256``;
* ``current.json`` equal to the newest complete journal row's ``after_current`` for that target, and either
  - the proposal still served: listed in ``proposals`` with that publish version and content digest, not in ``withdrawn``,
    and ``content/<id>.md`` holding exactly the released bytes; or
  - the proposal withdrawn by a LATER complete rollback row (action rollback, ``previous_version`` = that publish version,
    no content) whose release manifest matches the journal: absent from ``proposals``, listed in ``withdrawn`` with that
    rollback version, and no ``content/<id>.md``.

Refusals (exit 2, no row): STAGING_EVIDENCE_SANDBOX (a rehearsal-sandbox marker on the root, the staging target or an
ancestor), STAGING_INPUTS_UNAVAILABLE (unreadable ledger, journal table or files), STAGING_NOT_PUBLISHED (no complete publish
row), STAGING_AUTHORITY_UNBOUND, STAGING_RELEASE_CHANGED (release, current or served bytes differ from the journal),
STAGING_WITHDRAWAL_UNTESTED (a verified rollback, but current.json still serves the proposal).

Read-only: the ledger is opened read-only and only ``publish``'s reading helpers are used; nothing is approved, staged,
created, recovered or published. Output carries ids and digests only, never packet text or paths.
"""

import argparse
import hashlib
import json
import os
import re
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

from . import golive_evidence, publish
from .ledger import store
from .run import Root, RunError
from .run_stages import SANDBOX_MARKER

SCHEMA = "records-staging-readback-v1"
SANDBOX = "STAGING_EVIDENCE_SANDBOX"
UNAVAILABLE = "STAGING_INPUTS_UNAVAILABLE"
NOT_PUBLISHED = "STAGING_NOT_PUBLISHED"
AUTHORITY_UNBOUND = "STAGING_AUTHORITY_UNBOUND"
RELEASE_CHANGED = "STAGING_RELEASE_CHANGED"
WITHDRAWAL_UNTESTED = "STAGING_WITHDRAWAL_UNTESTED"
AUTHORITY_KEYS = ("approved_content_sha256", "manifest_sha256", "privacy_receipt_sha256", "independent_receipt_sha256")
_HEX64 = re.compile(r"[0-9a-f]{64}")
_PROPOSAL = re.compile(r"prop_[A-Za-z0-9_-]{1,123}")


class Refused(ValueError):
    """The first refusal code; no evidence row is written."""


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _manifest(raw):
    try:
        value = json.loads(raw)
    except (ValueError, TypeError):
        raise Refused(RELEASE_CHANGED) from None
    if not isinstance(value, dict):
        raise Refused(RELEASE_CHANGED)
    return value


def _released(con, target, proposal_id, version):
    """The release on disk must match its journal row (publish._history, read-only)."""
    try:
        return publish._history(con, target, proposal_id, version)
    except publish.PublishError:
        raise Refused(RELEASE_CHANGED) from None


def _read(path):
    try:
        return publish._read(path, optional=True)
    except (publish.PublishError, OSError):  # publish._read raises PermissionError and other OSErrors directly
        raise Refused(UNAVAILABLE) from None


def _journal(ledger, target, proposal_id):
    try:
        with store.ledger(ledger, readonly=True) as con:
            rows = [dict(r) for r in con.execute(
                "SELECT rowid AS seq, version, manifest, content, after_current FROM staging_journal "
                "WHERE target=? AND proposal_id=? AND state='complete' ORDER BY rowid", (str(target), proposal_id))]
            newest = con.execute("SELECT after_current FROM staging_journal WHERE target=? AND state='complete' "
                                 "ORDER BY rowid DESC LIMIT 1", (str(target),)).fetchone()
            pubs = [r for r in rows if _manifest(r["manifest"]).get("action") in ("publish", "correct")]
            if not pubs:
                raise Refused(NOT_PUBLISHED)
            pub = pubs[-1]
            manifest = _manifest(pub["manifest"])
            authority = manifest.get("authority")
            if (not isinstance(authority, dict) or set(authority) != set(AUTHORITY_KEYS)
                    or not all(isinstance(authority[k], str) and _HEX64.fullmatch(authority[k]) for k in AUTHORITY_KEYS)
                    or authority["approved_content_sha256"] != manifest.get("content_sha256")):
                raise Refused(AUTHORITY_UNBOUND)
            _released(con, target, proposal_id, pub["version"])
            withdrawal = ("rollback", pub["version"], None)
            rollback = next((r for r in rows if r["seq"] > pub["seq"] and r["content"] is None and withdrawal == tuple(
                _manifest(r["manifest"]).get(k) for k in ("action", "previous_version", "content_sha256"))), None)
            if rollback is not None:
                _released(con, target, proposal_id, rollback["version"])
    except Refused:
        raise
    except (OSError, ValueError, sqlite3.Error):
        raise Refused(UNAVAILABLE) from None
    return manifest, authority, pub["version"], rollback and rollback["version"], newest[0]


def assess(root, staging, proposal_id, now):
    """Return (row, counts) for one proposal published to ``staging`` (served or withdrawn), else raise Refused."""
    now = (now if now.tzinfo else now.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)
    root = Path(os.path.abspath(root))
    target = Path(os.path.abspath(staging))  # publish journals str(abspath) of the staging target
    try:
        sandboxed = any((folder / SANDBOX_MARKER).exists() for base in (root, target) for folder in (base, *base.parents))
    except OSError:
        raise Refused(UNAVAILABLE) from None
    if sandboxed:
        raise Refused(SANDBOX)
    if not isinstance(proposal_id, str) or not _PROPOSAL.fullmatch(proposal_id):
        raise Refused(UNAVAILABLE)
    try:
        ledger = Root(root).ledger
    except RunError:  # a symlinked root
        raise Refused(UNAVAILABLE) from None
    manifest, authority, publish_version, rollback_version, newest = _journal(ledger, target, proposal_id)
    current_raw = _read(target / "current.json")
    if current_raw is None or current_raw != newest:
        raise Refused(RELEASE_CHANGED)
    try:
        current = json.loads(current_raw)
    except ValueError:
        raise Refused(RELEASE_CHANGED) from None
    if not isinstance(current, dict):
        raise Refused(RELEASE_CHANGED)
    content_sha256 = manifest["content_sha256"]
    served, withdrawn = (table.get(proposal_id) if isinstance(table := current.get(key), dict) else None
                         for key in ("proposals", "withdrawn"))
    actual = _read(target / "content" / (proposal_id + ".md"))
    if rollback_version is None:
        if (not isinstance(served, dict) or served.get("version") != publish_version
                or served.get("content_sha256") != content_sha256 or withdrawn is not None
                or actual is None or _sha(actual) != content_sha256):
            raise Refused(RELEASE_CHANGED)
    elif served is not None or not isinstance(withdrawn, dict) or withdrawn.get("version") != rollback_version \
            or actual is not None:
        raise Refused(WITHDRAWAL_UNTESTED)
    binding = {"proposal_id": proposal_id, "target_sha256": _sha(str(target).encode("utf-8")),
               "publish_version": publish_version, "content_sha256": content_sha256, "authority": authority,
               "rollback_version": rollback_version, "current_sha256": _sha(current_raw)}
    digest = _sha(json.dumps(binding, sort_keys=True, separators=(",", ":")).encode("utf-8"))
    evidence = {"schema": "records-golive-evidence-v1", "stage": "17", "kind": "live", "result": "pass",
                "recorded_at": now.isoformat(timespec="seconds").replace("+00:00", "Z"),
                "engine": None, "actor": "operator", "codes": [],
                "source": {"schema": SCHEMA, "sha256": digest, "name": "current.json"}}
    golive_evidence.validate(evidence)
    counts = {"proposal_id": proposal_id, "publish_version": publish_version, "rollback_version": rollback_version,
              "content_sha256": content_sha256}
    return evidence, counts


def main(argv=None):
    parser = argparse.ArgumentParser(description="Derive stage 17 live evidence from one proposal published to staging.",
                                     allow_abbrev=False)
    parser.add_argument("--root", type=Path, required=True, help="the processing root (with ledger.sqlite)")
    parser.add_argument("--staging", type=Path, required=True, help="the staging target the proposal was published to")
    parser.add_argument("--proposal", required=True)
    parser.add_argument("--json", action="store_true", help="print a JSON array with the one evidence row")
    args = parser.parse_args(argv)
    try:
        row, counts = assess(args.root, args.staging, args.proposal, datetime.now(timezone.utc))
    except Refused as refused:
        print(refused.args[0], file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps([row]))
    else:
        print("17", "live", "pass", "-", *(f"{key}={value}" for key, value in counts.items()), sep="\t")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
