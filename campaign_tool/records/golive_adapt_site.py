"""Derive stage 17b evidence from an operator's offline site-page capture."""

import argparse
import hashlib
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

from ..content import SLUG, load_campaign_agencies
from .golive_evidence import validate


def records(check_tsv, agency_slugs, now, *, source_name="site-check.tsv"):
    """Return one live record from headerless TSV (UTF-8 bytes or text).

    The caller supplies the expected public slugs independently of the capture.
    The source name must be site-check-<site main SHA>.tsv (7–40 hex digits).
    Counts are encoded as code suffixes; receipt bytes are hashed verbatim.
    """
    if not re.fullmatch(r"site-check-[0-9a-fA-F]{7,40}\.tsv", source_name):
        raise ValueError("SITE_RELEASE_SHA_REQUIRED")
    raw = check_tsv.encode("utf-8") if isinstance(check_tsv, str) else check_tsv
    observed = {}
    for line, row in enumerate(raw.splitlines(), 1):
        fields = row.decode("utf-8", errors="surrogateescape").split("\t")
        if (len(fields) != 2 or not SLUG.fullmatch(fields[0])
                or not re.fullmatch(r"[1-5][0-9]{2}", fields[1])):
            raise ValueError(f"line {line}: expected slug and HTTP status")
        slug, status = fields
        if slug in observed:
            raise ValueError(f"line {line}: duplicate slug")
        observed[slug] = status

    expected = set()
    for slug in agency_slugs:
        if not isinstance(slug, str) or not SLUG.fullmatch(slug):
            raise ValueError("invalid expected agency slug")
        if slug in expected:
            raise ValueError("duplicate expected agency slug")
        expected.add(slug)
    if not expected:
        raise ValueError("campaign has no agency slugs")
    missing = len(expected - observed.keys())
    errors = sum(observed[slug] != "200" for slug in expected & observed.keys())
    codes = [f"{code}_{count}" for code, count in
             (("SITE_PAGE_MISSING", missing), ("SITE_PAGE_ERROR", errors)) if count]
    if now.utcoffset() is None:
        raise ValueError("timestamp must identify an instant")
    stamp = now.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    record = {
        "schema": "records-golive-evidence-v1", "stage": "17b", "kind": "live",
        "result": "fail" if codes else "pass", "recorded_at": stamp, "engine": None,
        "actor": "operator", "codes": codes,
        "source": {"schema": "records-site-page-check-v1",
                   "sha256": hashlib.sha256(raw).hexdigest(), "name": source_name},
    }
    validate(record)
    return record


WITHDRAWN = "SITE_RELEASE_WITHDRAWN"


def withdrawal(check_tsv, now, *, source_name):
    """Return the append-only stage 17b row that withdraws one recorded capture.

    It hashes the same capture bytes under the same release-named file as the
    recorded pass it retracts (for example a capture attributed to the wrong
    served release). golive_record accepts it once, and only while that pass
    is the newest 17b row; the pass itself stays in the history.
    """
    if not re.fullmatch(r"site-check-[0-9a-fA-F]{7,40}\.tsv", source_name):
        raise ValueError("SITE_RELEASE_SHA_REQUIRED")
    if now.utcoffset() is None:
        raise ValueError("timestamp must identify an instant")
    raw = check_tsv.encode("utf-8") if isinstance(check_tsv, str) else check_tsv
    stamp = now.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    record = {
        "schema": "records-golive-evidence-v1", "stage": "17b", "kind": "live",
        "result": "fail", "recorded_at": stamp, "engine": None, "actor": "operator", "codes": [WITHDRAWN],
        "source": {"schema": "records-site-page-check-v1",
                   "sha256": hashlib.sha256(raw).hexdigest(), "name": source_name},
    }
    validate(record)
    return record


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("check_tsv", type=Path, help="captured slug/status TSV named site-check-<site-main-sha>.tsv")
    parser.add_argument("campaign", type=Path, nargs="?",
                        help="campaign directory with its agency roster (not used with --withdraw)")
    parser.add_argument("--json", action="store_true", help="print a JSON array instead of TSV")
    parser.add_argument("--withdraw", action="store_true",
                        help="emit the row withdrawing this already-recorded capture (misattributed release)")
    args = parser.parse_args(argv)
    if (args.campaign is None) != args.withdraw:
        parser.error("give a campaign directory, or --withdraw without one")
    try:
        now = datetime.now(timezone.utc)
        agencies = None if args.withdraw else load_campaign_agencies(args.campaign, today=now.date())
        raw = args.check_tsv.read_bytes()
    except (OSError, ValueError, RecursionError):
        print("SITE_EVIDENCE_BAD_INPUT", file=sys.stderr)
        return 2
    try:
        if args.withdraw:
            row = withdrawal(raw, now, source_name=args.check_tsv.name)
        else:
            row = records(raw, (a["slug"] for a in agencies), now, source_name=args.check_tsv.name)
    except ValueError as exc:
        print(f"golive_adapt_site: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps([row]))
    else:
        print(row["stage"], row["kind"], row["result"], row["recorded_at"],
              row["source"]["schema"], ",".join(row["codes"]), sep="\t")
    return 0 if row["result"] == "pass" or args.withdraw else 2


if __name__ == "__main__":
    raise SystemExit(main())
