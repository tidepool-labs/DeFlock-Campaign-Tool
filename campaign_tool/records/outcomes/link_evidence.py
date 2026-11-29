"""Evidence for the pending message-to-request tie decisions: a read-only report (follow-ups plan, slice C1).

`records link-evidence` reads the PENDING "Tie this message to a request" decisions of the approval queue (read-only,
whatever run queued them; an approved or rejected tie is never listed) and the ledger (read-only snapshot) and lists,
per pending decision, the requests the message could answer with three signals: the sender kind (one agency's records
portal host, a portal host or known portal platform several agencies share, the campaign's own mailbox, other, or
unknown), request references found in the message's verified Subject (complete reference words only), and whether the
message date (the ledger's receipt time, same order as the received-items register) is on or after the request's
submitted date. A request submitted after the message is never a candidate.
Each decision gets one verdict: ONE_MATCH (exactly one request named by a Subject reference), ONE_CANDIDATE (exactly
one request, by sender alone), SEVERAL or NONE. No verdict is a confirmed tie: the person still chooses and signs each
tie in the console. Nothing is queued, linked, sent or written except the owner-only --out file; the Subject text
itself is never copied into the report.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
from pathlib import Path

from .. import approval_queue, draft_templates
from . import received_items, release_links, unmatched

SCHEMA = "records-link-evidence-v1"
DAY = re.compile(r"\d{4}-\d{2}-\d{2}")
OPENING, CLOSING = "#([{<\"'", ".,;:!?)]}>\"'"  # the only punctuation stripped from the ends of a Subject word
ASCII_REF = re.compile(r"[A-Za-z0-9#/_.:-]+")
PLATFORMS = release_links.PLATFORMS  # the verified portal-vendor list (data); never a guess from label counts


def _under(domain, host):
    return domain == host or domain.endswith("." + host)


def _platform(domain, platforms):
    return next((name for name, pattern in platforms if pattern.search(domain)), None)


def sender_kind(domain, hosts, own_domains=(), platforms=None):
    """-> (kind, agency ids). ``hosts`` maps agency id -> portal host. ``agency_portal``: the sender is under a portal
    host only one agency uses; ``records_portal``: the sender is under a portal host several agencies share, or on a
    known portal platform (``PLATFORMS``) those agencies' hosts are on, so it cannot tell agencies apart;
    ``own_mailbox``, ``other`` or ``unknown``."""
    platforms = PLATFORMS if platforms is None else platforms
    if not domain:
        return "unknown", []
    if any(_under(domain, own) for own in own_domains):
        return "own_mailbox", []
    matched = [host for host in hosts.values() if _under(domain, host)]
    if matched:
        closest = max(matched, key=len)
        agencies = sorted(a for a, host in hosts.items() if host == closest)
        return ("agency_portal" if len(agencies) == 1 else "records_portal"), agencies
    platform = _platform(domain, platforms)
    shared = sorted(a for a, host in hosts.items() if platform and _platform(host, platforms) == platform)
    return ("records_portal", shared) if shared else ("other", [])


def _norm(text):
    return re.sub(r"[^a-z0-9]", "", text.lower())


def _words(text):
    """Complete Subject words: whitespace-separated (any Unicode space), only the listed opening/closing punctuation
    stripped from the ends, lower-cased. A reference joined to anything else (R24-0117+02, R24-0117é) stays one word."""
    return [w for w in (part.lstrip(OPENING).rstrip(CLOSING).lower() for part in text.split()) if w]


def references(subject, ref):
    """True when a request's own reference is in the Subject as complete words (case-insensitive; never part of a
    longer reference such as R24-0117 inside R24-0117-02, R24-0117+02 or R24-0117é), or, for a reference with a digit
    and at least 5 letters/digits, as one plain-ASCII Subject word equal to it once punctuation is ignored."""
    if not subject or not isinstance(ref, str) or not 3 <= len(ref) <= 40:
        return False
    words, wanted = _words(subject), _words(ref)
    if wanted and any(words[i:i + len(wanted)] == wanted for i in range(len(words) - len(wanted) + 1)):
        return True
    flat = _norm(ref)
    if len(flat) < 5 or not re.search(r"\d", flat):
        return False
    return any(ASCII_REF.fullmatch(word) and _norm(word) == flat for word in words)


def message_evidence(entry, requests, hosts, subject, own_domains=(), platforms=None, exclude=None):
    """Pure: one pending decision (message_sha256, received_date, sender_domain) + every request row (id, agency_id,
    external_ref, submitted day) -> its evidence row. ``exclude`` is the request a re-tie decision replaces."""
    day = entry.get("received_date") if isinstance(entry.get("received_date"), str) and DAY.fullmatch(entry["received_date"]) else None
    kind, agencies = sender_kind(entry.get("sender_domain"), hosts, own_domains, platforms)
    found, later = {}, 0
    for rid, agency, ref, submitted in requests:
        if rid == exclude:
            continue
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
    if not chosen:
        verdict = "NONE"
    elif len(chosen) > 1:
        verdict = "SEVERAL"
    else:
        verdict = "ONE_MATCH" if by_reference else "ONE_CANDIDATE"
    basis = None if not chosen else "reference" if by_reference else kind
    return {"message_sha256": entry.get("message_sha256"), "received_date": day, "sender_domain": entry.get("sender_domain"),
            "sender_kind": kind, "verdict": verdict, "basis": basis, "candidates": chosen,
            "later_requests_excluded": later,
            "not_a_response_candidate": not chosen and kind in ("own_mailbox", "other")}


def pending_ties(project):
    """Read-only view of the pending message-tie decisions (any run; approved and rejected ones are left out)."""
    try:
        rows = approval_queue.load_queue(project)
    except approval_queue.ApprovalQueueError as error:
        raise ValueError("link_evidence_queue_" + error.code) from None
    return [r for r in rows if r["kind"] == draft_templates.MESSAGE_LINK and r["status"] == "pending"
            and isinstance(r.get("item_id"), str) and unmatched.HEX64.fullmatch(r["item_id"])]


def received_day(db, sha):
    """The message's receipt day from the ledger (read-only), in the received-items register's order: the earliest
    valid incoming mail time, else a unique parent message's mail time, else the earliest occurrence time. None when
    the ledger has no valid time (the date is then unknown and no request is left out by date)."""
    utc = received_items._utc
    times = [t for (v,) in db.execute("SELECT received_at FROM mail_messages WHERE eml_sha256=?", (sha,)) if (t := utc(v))]
    if not times:
        occurrences = db.execute("SELECT parent_occurrence_id, acquired_at FROM occurrences WHERE original_sha256=?",
                                 (sha,)).fetchall()
        parents = {p for (p,) in db.execute(
            "SELECT DISTINCT p.original_sha256 FROM occurrences o JOIN occurrences p ON p.id=o.parent_occurrence_id "
            "WHERE o.original_sha256=?", (sha,))}
        if len(parents) == 1:
            times = [t for (v,) in db.execute("SELECT received_at FROM mail_messages WHERE eml_sha256=?",
                                              (next(iter(parents)),)) if (t := utc(v))]
        if not times:
            times = [t for _parent, v in occurrences if (t := utc(v))]
    return min(times).date().isoformat() if times else None


def collect(db, ties, own_domains=(), platforms=None):
    """Read-only: ledger connection + pending tie rows -> records-link-evidence-v1 report."""
    hosts = {a: (h or "").strip().lower() for a, h in db.execute("SELECT id, portal_host FROM agencies").fetchall()
             if isinstance(h, str) and h.strip()}
    requests = db.execute("SELECT id, agency_id, external_ref, submitted_at FROM requests ORDER BY id").fetchall()
    rows = []
    for tie in ties:
        sha = tie["item_id"]
        replaces = (tie.get("evidence") or {}).get("replaces")
        entry = {"message_sha256": sha, "received_date": received_day(db, sha),
                 "sender_domain": unmatched._sender_domain(db, sha)}
        row = message_evidence(entry, requests, hosts, unmatched._subject(db, sha), own_domains, platforms,
                               exclude=replaces.get("request_id") if isinstance(replaces, dict) else None)
        row.update({"decision_id": tie["id"], "source_run_id": tie.get("source_run_id"),
                    "decision": "re-tie" if isinstance(replaces, dict) else "tie"})
        rows.append(row)
    rows.sort(key=lambda r: (r["message_sha256"], r["decision_id"]))
    counts = {v: sum(r["verdict"] == v for r in rows) for v in ("ONE_MATCH", "ONE_CANDIDATE", "SEVERAL", "NONE")}
    counts["not_a_response_candidate"] = sum(r["not_a_response_candidate"] for r in rows)
    return {"schema": SCHEMA, "source": "pending message-tie decisions", "review_required": True,
            "source_run_ids": sorted({str(r["source_run_id"]) for r in rows}), "counts": counts, "messages": rows}


def load(project, own_domains=(), platforms=None):
    from ..run_stages import LedgerBusy, snapshot_ro
    project = Path(os.path.abspath(project))
    ties = pending_ties(project)
    try:
        with snapshot_ro(project / "processing-v1" / "ledger.sqlite") as db:
            return collect(db, ties, own_domains, platforms)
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
                                     description="Evidence for the pending message-tie decisions. Read-only; links nothing.")
    parser.add_argument("--project", required=True)
    parser.add_argument("--out", required=True, help="new owner-only JSON file (refused if it exists)")
    parser.add_argument("--own-domain", action="append", default=[], help="the campaign's own mail domain (repeatable)")
    args = parser.parse_args(argv)
    try:
        report = load(args.project, tuple(d.strip().lower() for d in args.own_domain if d.strip()))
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
    print(json.dumps({"counts": report["counts"], "pending_decisions": len(report["messages"]),
                      "out": os.path.abspath(args.out)}, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
