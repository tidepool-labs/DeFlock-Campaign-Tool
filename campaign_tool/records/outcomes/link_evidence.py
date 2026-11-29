"""Evidence for tying untied received messages to requests: a read-only report (follow-ups plan, slice C1).

`records link-evidence` reads one run's outcomes/unmatched-messages.json and the ledger (read-only snapshot) and lists,
per untied message, the requests it could answer with three signals: the sender kind (a single agency's records portal,
a records-portal platform several agencies share, the campaign's own mailbox, other, or unknown), request references
found in the message's verified Subject, and whether the message date is on or after the request's submitted date.
A request submitted after the message is never a candidate. Each message gets one verdict: ONE_MATCH, SEVERAL or NONE,
with its basis ("reference" when a Subject reference decides it). Nothing is queued, linked, sent or written except the
owner-only --out file; the Subject text itself is never copied into the report.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
from pathlib import Path

from . import unmatched

SCHEMA = "records-link-evidence-v1"
RUN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
DAY = re.compile(r"\d{4}-\d{2}-\d{2}")


def _site(domain):
    """The platform a portal host or sender domain belongs to: its last two labels, or three when the second-to-last
    label is a short public-suffix part (ca.gov, co.uk, ca.us), so separate government domains never share a site."""
    labels = domain.split(".")
    return ".".join(labels[-3:] if len(labels) >= 3 and len(labels[-2]) <= 3 else labels[-2:])


def _under(domain, host):
    return domain == host or domain.endswith("." + host)


def sender_kind(domain, hosts, own_domains=()):
    """-> (kind, agency ids). ``hosts`` maps agency id -> portal host. ``agency_portal``: the sender is under exactly the
    portal host(s) of those agencies; ``records_portal``: the sender shares only the platform (last two labels) with
    those agencies' portal hosts, so it cannot tell agencies apart; ``own_mailbox``, ``other`` or ``unknown``."""
    if not domain:
        return "unknown", []
    if any(_under(domain, own) for own in own_domains):
        return "own_mailbox", []
    exact = sorted(a for a, host in hosts.items() if _under(domain, host))
    if exact:
        return "agency_portal", exact
    shared = sorted(a for a, host in hosts.items() if _site(host) == _site(domain))
    return ("records_portal", shared) if shared else ("other", [])


def _norm(text):
    return re.sub(r"[^a-z0-9]", "", text.lower())


def references(subject, ref):
    """True when a request's own reference is in the Subject: as a whole token (case-insensitive), or, for a reference
    with a digit and at least 5 letters/digits, as a Subject token equal to it once punctuation is ignored."""
    if not subject or not isinstance(ref, str) or not 3 <= len(ref) <= 40:
        return False
    if re.search(r"(?<!\w)" + re.escape(ref) + r"(?!\w)", subject, re.IGNORECASE):
        return True
    wanted = _norm(ref)
    if len(wanted) < 5 or not re.search(r"\d", wanted):
        return False
    return any(_norm(token) == wanted for token in re.findall(r"[A-Za-z0-9][A-Za-z0-9#/_.:-]*", subject))


def message_evidence(entry, requests, hosts, subject, own_domains=()):
    """Pure: one unmatched entry + every request row (id, agency_id, external_ref, submitted day) -> its evidence row."""
    day = entry.get("received_date") if isinstance(entry.get("received_date"), str) and DAY.fullmatch(entry["received_date"]) else None
    kind, agencies = sender_kind(entry.get("sender_domain"), hosts, own_domains)
    found, later = {}, 0
    for rid, agency, ref, submitted in requests:
        by_ref = references(subject, ref)
        by_sender = agency in agencies
        if not (by_ref or by_sender):
            continue
        submitted = submitted[:10] if isinstance(submitted, str) and DAY.fullmatch(submitted[:10]) else None
        if day and submitted and submitted > day:
            later += 1
            continue
        signals = (["reference in the subject"] if by_ref else []) + (["sender is %s" % kind.replace("_", " ")] if by_sender else [])
        found[rid] = {"request_id": rid, "agency_id": agency, "submitted_date": submitted, "reference": by_ref,
                      "dated_after_request": None if not (day and submitted) else True, "signals": signals}
    by_reference = [c for c in found.values() if c["reference"]]
    chosen = by_reference or list(found.values())
    chosen.sort(key=lambda c: (c["submitted_date"] or "", c["request_id"]), reverse=True)
    verdict = "NONE" if not chosen else "ONE_MATCH" if len(chosen) == 1 else "SEVERAL"
    basis = None if not chosen else "reference" if by_reference else kind
    return {"message_sha256": entry.get("message_sha256"), "received_date": day, "sender_domain": entry.get("sender_domain"),
            "sender_kind": kind, "verdict": verdict, "basis": basis, "candidates": chosen,
            "later_requests_excluded": later,
            "not_a_response_candidate": not chosen and kind in ("own_mailbox", "other")}


def collect(db, report, own_domains=()):
    """Read-only: ledger connection + a records-unmatched-v1 report -> records-link-evidence-v1 report."""
    hosts = {a: (h or "").strip().lower() for a, h in db.execute("SELECT id, portal_host FROM agencies").fetchall()
             if isinstance(h, str) and h.strip()}
    requests = db.execute("SELECT id, agency_id, external_ref, submitted_at FROM requests ORDER BY id").fetchall()
    rows = [message_evidence(e, requests, hosts, unmatched._subject(db, e.get("message_sha256")), own_domains)
            for e in report["messages"]]
    counts = {v: sum(r["verdict"] == v for r in rows) for v in ("ONE_MATCH", "SEVERAL", "NONE")}
    counts["not_a_response_candidate"] = sum(r["not_a_response_candidate"] for r in rows)
    return {"schema": SCHEMA, "run_id": report.get("run_id"), "review_required": True, "counts": counts, "messages": rows}


def load(project, run_id, own_domains=()):
    if not (isinstance(run_id, str) and RUN_ID.fullmatch(run_id)):
        raise ValueError("link_evidence_run_id")
    from ..run_stages import LedgerBusy, snapshot_ro
    project = Path(os.path.abspath(project))
    outcomes = project / "run-outputs" / run_id / "outcomes"
    for part in (project / "run-outputs", outcomes.parent, outcomes):
        if part.is_symlink() or (part.exists() and not part.is_dir()):
            raise ValueError("link_evidence_source_unsafe")
    source = outcomes / "unmatched-messages.json"
    try:
        present = unmatched._regular(source)
    except ValueError:
        raise ValueError("link_evidence_source_unsafe") from None
    if present is None:
        raise ValueError("link_evidence_source_missing")
    try:
        report = json.loads(source.read_bytes())
    except (ValueError, UnicodeError):
        raise ValueError("link_evidence_source_invalid") from None
    if not (isinstance(report, dict) and report.get("schema") == unmatched.SCHEMA and report.get("run_id") == run_id
            and isinstance(report.get("messages"), list) and all(isinstance(e, dict) for e in report["messages"])):
        raise ValueError("link_evidence_source_invalid")
    try:
        with snapshot_ro(project / "processing-v1" / "ledger.sqlite") as db:
            return collect(db, report, own_domains)
    except LedgerBusy:
        raise ValueError("link_evidence_ledger_busy") from None
    except sqlite3.Error:
        raise ValueError("link_evidence_ledger_missing") from None


def write_new(path, report):
    """Write the report to a NEW owner-only file (never follows or replaces anything)."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        stream.write(json.dumps(report, sort_keys=True, indent=1) + "\n")


def main(argv=None):
    parser = argparse.ArgumentParser(prog="records link-evidence",
                                     description="Evidence for tying untied messages to requests. Read-only; links nothing.")
    parser.add_argument("--project", required=True)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--out", required=True, help="new owner-only JSON file (refused if it exists)")
    parser.add_argument("--own-domain", action="append", default=[], help="the campaign's own mail domain (repeatable)")
    args = parser.parse_args(argv)
    try:
        report = load(args.project, args.run_id, tuple(d.strip().lower() for d in args.own_domain if d.strip()))
        write_new(args.out, report)
    except FileExistsError:
        print("records link-evidence: refused out_exists", file=sys.stderr)
        return 2
    except OSError:
        print("records link-evidence: refused out_unwritable", file=sys.stderr)
        return 2
    except ValueError as error:
        print("records link-evidence: refused " + str(error), file=sys.stderr)
        return 2
    print(json.dumps({"run_id": report["run_id"], "counts": report["counts"], "out": os.path.abspath(args.out)}, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
