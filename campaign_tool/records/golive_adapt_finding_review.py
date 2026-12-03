"""Derive stage 16 (findings lane) live evidence from one human-reviewed finding of a COPIED analysis root.

A finding counts only when the engine's own review machinery says it is releasable: ``finding_review.list_findings``
rebuilds the current finding from the run store, the bridge's packet gates report no hold (every cited fact checked by the
second reviewer, pages in range) and the hash-chained ``.analysis/finding-reviews.jsonl`` carries an approve whose SSH
signature over the exact finding payload verifies against the protected trust anchor (``approval.verify``). The caller
names the exact revision (``--finding-sha256``); a changed claim, topic, fact list or rule list is a different finding.

The evidence row binds finding id, exact revision digest, reviewer principal and decision time, the digest of the approve
journal line and of the journal tail, and every cited fact's immutable source locator (source sha256 + page).

Refusals (exit 2, no row): FINDING_EVIDENCE_SANDBOX (a rehearsal-sandbox marker on the root or an ancestor),
FINDING_INPUTS_UNAVAILABLE (unadmitted root, unreadable inputs or journal), FINDING_NOT_FOUND (no single current finding with
that id), FINDING_STALE (current revision differs from the named one), FINDING_UNREVIEWED (proposal only, or a stored
approve that no longer verifies), FINDING_REJECTED, FINDING_REVIEW_DEFERRED (trust anchor unavailable), FINDING_HELD (any
other packet gate, e.g. an unchecked fact), FINDING_SOURCE_UNBOUND (a cited fact without a source sha256 and page).

Read-only: nothing is approved, staged, written or published. A pass is machine-valid metadata that a signed human review
exists for these exact bytes; it is not a legal or factual conclusion. Output carries ids, digests and codes only, never
finding or record text.
"""

import argparse
import hashlib
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

from . import finding_review as fr, golive_evidence
from .run_stages import SANDBOX_MARKER

SCHEMA = "records-finding-review-binding-v1"
SANDBOX = "FINDING_EVIDENCE_SANDBOX"
UNAVAILABLE = "FINDING_INPUTS_UNAVAILABLE"
NOT_FOUND = "FINDING_NOT_FOUND"
STALE = "FINDING_STALE"
HELD = "FINDING_HELD"
SOURCE_UNBOUND = "FINDING_SOURCE_UNBOUND"
_STATE = {"unreviewed": "FINDING_UNREVIEWED", "rejected": "FINDING_REJECTED", "deferred": "FINDING_REVIEW_DEFERRED"}
_HEX64 = re.compile(r"[0-9a-f]{64}")


class Refused(ValueError):
    """The first refusal code; no evidence row is written."""


def _approve_line(root, agency, finding_id, digest, principal):
    """-> (approve entry, sha256 of its journal line, journal tail sha256) for the latest decision on this exact finding."""
    try:
        entries, tail = fr._read(root)
    except fr.FindingReviewError:
        raise Refused(UNAVAILABLE) from None
    for index in range(len(entries) - 1, -1, -1):
        entry = entries[index]
        if (entry["agency"], entry["finding_id"], entry["finding_sha256"]) == (agency, finding_id, digest):
            if entry["decision"] != "approve" or entry["principal"] != principal:
                raise Refused(UNAVAILABLE)  # the journal changed between the two reads
            line = entries[index + 1]["prev_line_sha256"] if index + 1 < len(entries) else tail
            return entry, line, tail
    raise Refused(UNAVAILABLE)


def assess(root, agency, finding_id, finding_sha256, now):
    """Return (row, counts) for one verified, human-approved, unheld finding at the named revision, else raise Refused."""
    now = (now if now.tzinfo else now.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)
    root = Path(root).resolve()
    if any((folder / SANDBOX_MARKER).exists() for folder in (root, *root.parents)):
        raise Refused(SANDBOX)
    if not isinstance(finding_sha256, str) or not _HEX64.fullmatch(finding_sha256):
        raise Refused(STALE)
    try:
        rows = [r for r in fr.list_findings(root, agency=agency) if r["finding_id"] == finding_id]
    except fr.FindingReviewError:
        raise Refused(UNAVAILABLE) from None
    if len(rows) != 1 or rows[0].get("finding_sha256") is None:
        raise Refused(NOT_FOUND)
    row = rows[0]
    if row["finding_sha256"] != finding_sha256:
        raise Refused(STALE)
    if row["review_state"] != "approved":
        raise Refused(_STATE.get(row["review_state"], _STATE["unreviewed"]))
    if row["hold_code"] is not None:
        raise Refused(HELD)
    sources = []
    for fact in row["facts"]:
        page = fact.get("page")
        if not _HEX64.fullmatch(str(fact.get("source_sha256"))) or not (isinstance(page, str) and page.isdigit()):
            raise Refused(SOURCE_UNBOUND)
        sources.append({"fact_id": fact["fact_id"], "source_sha256": fact["source_sha256"], "page": page})
    if not sources:
        raise Refused(SOURCE_UNBOUND)
    principal = fr.Reviews(root).state(agency, {"finding_id": finding_id, "topic": row["topic"], "claim": row["claim"],
                                                "fact_ids": row["fact_ids"], "rule_ids": row["rule_ids"]}).get("principal")
    if not principal:
        raise Refused(_STATE["unreviewed"])
    entry, line_sha, tail_sha = _approve_line(root, agency, finding_id, finding_sha256, principal)
    binding = {"schema": SCHEMA, "agency": agency, "finding_id": finding_id, "finding_sha256": finding_sha256,
               "decision": "approve", "reviewer": principal, "reviewed_at": entry["at"],
               "review_line_sha256": line_sha, "journal_tail_sha256": tail_sha, "sources": sources}
    digest = hashlib.sha256(json.dumps(binding, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
    evidence = {"schema": "records-golive-evidence-v1", "stage": "16", "kind": "live", "result": "pass",
                "recorded_at": now.isoformat(timespec="seconds").replace("+00:00", "Z"),
                "engine": None, "actor": "operator", "codes": [],
                "source": {"schema": SCHEMA, "sha256": digest, "name": fr.JOURNAL[-1]}}
    golive_evidence.validate(evidence)
    counts = {"agency": agency, "finding_id": finding_id, "finding_sha256": finding_sha256, "reviewer": principal,
              "reviewed_at": entry["at"], "sources": len(sources), "review_line_sha256": line_sha}
    return evidence, counts


def main(argv=None):
    parser = argparse.ArgumentParser(description="Derive stage 16 live evidence from one human-reviewed finding.",
                                     allow_abbrev=False)
    parser.add_argument("--root", type=Path, required=True, help="a COPY of the analysis root (with .analysis/)")
    parser.add_argument("--agency", required=True)
    parser.add_argument("--finding-id", required=True)
    parser.add_argument("--finding-sha256", required=True, help="the exact reviewed revision")
    parser.add_argument("--json", action="store_true", help="print a JSON array with the one evidence row")
    args = parser.parse_args(argv)
    try:
        row, counts = assess(args.root, args.agency, args.finding_id, args.finding_sha256, datetime.now(timezone.utc))
    except Refused as refused:
        print(refused.args[0], file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps([row]))
    else:
        print("16", "live", "pass", "-", *(f"{key}={value}" for key, value in counts.items()), sep="\t")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
