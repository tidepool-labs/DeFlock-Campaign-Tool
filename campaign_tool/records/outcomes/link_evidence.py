"""Evidence for the pending message-to-request tie decisions: a read-only report (follow-ups plan, slice C1).

`records link-evidence` reads the PENDING "Tie this message to a request" decisions of the approval queue (read-only,
whatever run queued them; an approved or rejected tie is never listed) and the ledger (read-only snapshot) and lists,
per pending decision, the requests the message could answer with two signals only: the sender kind (one agency's
records portal host, a portal host or known portal platform several agencies share, an agency's contact mail domain
from the project's request tracker (read-only), the campaign's own mailbox, other, or unknown) and whether the message
date (the ledger's receipt time, same order as the received-items register) is on
or after the request's submitted date. A request submitted after the message is never a candidate.
The message Subject is not read: there is no reference-based match (checkpoint fallback after review).
Each decision gets one verdict: ONE_CANDIDATE (exactly one request, by sender and date), SEVERAL or NONE. No verdict
is a confirmed tie: the person still chooses and signs each tie in the console. Nothing is queued, linked, sent or
written except the owner-only --out file.
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import re
import sqlite3
import sys
from pathlib import Path

from .. import approval_queue, draft_templates
from . import received_items, register, release_links, unmatched

SCHEMA = "records-link-evidence-v1"
DAY = re.compile(r"\d{4}-\d{2}-\d{2}")
PLATFORMS = release_links.PLATFORMS  # the verified portal-vendor list (data); never a guess from label counts
TRACKER = "MASTER-REQUEST-TRACKER.csv"
CONTACT_COLUMN = {"contact": ("agency_contact", "agency contact", "agency email", "contact email")}
EMAIL = re.compile(r"(?<![\w.%+-])([A-Za-z0-9._%+-]+@([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+))(?![\w-]|\.[\w-])")
# A web link is dropped as a WHOLE whitespace-separated word before addresses are read: any word with / \ ? = & or a
# www. label. Commas and semicolons never split a word, so address-shaped text anywhere inside a link (a directory
# path, a query value) is never a contact; a word mixing a link and an address gives no contact at all.
LINK_WORD = re.compile(r"[/\\?=&]|(?:^|[^A-Za-z0-9-])www\.", re.IGNORECASE)
# Agency-controlled mail domains a domain-level signal may trust: .gov and .mil only (restricted to government
# bodies). Any other domain (a shared or free mail provider, a city .org, a university, any .us locality, which
# also holds businesses and private schools) counts only as the exact contact address the tracker lists.
TRUSTED_DOMAIN = re.compile(r"\.(?:gov|mil)$")


def _without_links(cell):
    return " ".join(word for word in cell.split() if not LINK_WORD.search(word))


def _under(domain, host):
    return domain == host or domain.endswith("." + host)


def _platform(domain, platforms):
    return next((name for name, pattern in platforms if pattern.search(domain)), None)


def _closest(domain, keys):
    matched = [key for key in keys if _under(domain, key)]
    return max(matched, key=len) if matched else None


def contact_domains(rows, agency_names):
    """Pure: tracker rows (``agency``, ``contact``) + ledger agency id -> name -> {key: {"agencies": the ledger agency
    ids with that contact, "not_in_ledger": how many of its tracker agencies the ledger does not know}}. A key is a
    whole contact mail address (``name@domain``, lowercased) or, for a trusted government domain only
    (``TRUSTED_DOMAIN``), that mail domain. Only mail addresses count: web links (and any address-shaped text inside
    them), phone numbers and other text are ignored. A contact several agencies list is shared by all of them."""
    ids_by_name = {}
    for agency_id, name in agency_names.items():
        if isinstance(name, str) and name.strip():
            ids_by_name.setdefault(name.strip().casefold(), set()).add(agency_id)
    names = {}
    for row in rows:
        agency = (row.get("agency") or "").casefold()
        for address, domain in EMAIL.findall(_without_links(row.get("contact") or "")):
            if not agency:
                continue
            names.setdefault(address.lower(), set()).add(agency)
            if TRUSTED_DOMAIN.search(domain.lower()):
                names.setdefault(domain.lower(), set()).add(agency)
    return {key: {"agencies": sorted(i for n in agencies for i in ids_by_name.get(n, ())),
                  "not_in_ledger": sum(n not in ids_by_name for n in agencies)}
            for key, agencies in names.items()}


def contact_match(domain, contacts, mailbox=None):
    """-> the tracker contact key the sender matches: its exact address first, else the closest trusted domain."""
    contacts = contacts or {}
    if mailbox and mailbox in contacts:
        return mailbox
    return _closest(domain or "", [key for key in contacts if "@" not in key])


def sender_kind(domain, hosts, own_domains=(), platforms=None, contacts=None, mailbox=None):
    """-> (kind, agency ids). ``hosts`` maps agency id -> portal host. ``agency_portal``: the sender is under a portal
    host only one agency uses; ``records_portal``: the sender is under a portal host several agencies share, or on a
    known portal platform (``PLATFORMS``) those agencies' hosts are on, so it cannot tell agencies apart;
    ``agency_mail``: the sender's whole address (``mailbox``) is a contact address from the request tracker, or the
    sender is under a trusted government contact domain (``contacts``, see ``contact_domains``; the closest domain
    wins, and its agencies may be none the ledger knows yet); ``own_mailbox``, ``other`` or ``unknown``."""
    platforms = PLATFORMS if platforms is None else platforms
    if not domain:
        return "unknown", []
    if any(_under(domain, own) for own in own_domains):
        return "own_mailbox", []
    closest = _closest(domain, hosts.values())
    if closest:
        agencies = sorted(a for a, host in hosts.items() if host == closest)
        return ("agency_portal" if len(agencies) == 1 else "records_portal"), agencies
    platform = _platform(domain, platforms)
    shared = sorted(a for a, host in hosts.items() if platform and _platform(host, platforms) == platform)
    if shared:
        return "records_portal", shared
    contact = contact_match(domain, contacts, mailbox)
    if contact:
        return "agency_mail", list((contacts or {})[contact]["agencies"])
    return "other", []


def message_evidence(entry, requests, hosts, own_domains=(), platforms=None, exclude=None, contacts=None):
    """Pure: one pending decision (message_sha256, received_date, sender_domain, optional sender_mailbox) + every
    request row (id, agency_id, submitted day) -> its evidence row, from the sender and the date only. ``exclude`` is
    the request a re-tie decision replaces."""
    day = entry.get("received_date") if isinstance(entry.get("received_date"), str) and DAY.fullmatch(entry["received_date"]) else None
    mailbox = entry.get("sender_mailbox")
    kind, agencies = sender_kind(entry.get("sender_domain"), hosts, own_domains, platforms, contacts, mailbox)
    chosen, later = [], 0
    for rid, agency, submitted in requests:
        if rid == exclude or agency not in agencies:
            continue
        submitted = submitted[:10] if isinstance(submitted, str) and DAY.fullmatch(submitted[:10]) else None
        if day and submitted and submitted > day:
            later += 1
            continue
        chosen.append({"request_id": rid, "agency_id": agency, "submitted_date": submitted,
                       "dated_after_request": None if not (day and submitted) else True,
                       "signals": ["sender is %s" % kind.replace("_", " ")]})
    chosen.sort(key=lambda c: (c["submitted_date"] or "", c["request_id"]), reverse=True)
    verdict = "NONE" if not chosen else "SEVERAL" if len(chosen) > 1 else "ONE_CANDIDATE"
    basis = kind if chosen else None
    contact = contact_match(entry.get("sender_domain"), contacts, mailbox) if kind == "agency_mail" else None
    return {"message_sha256": entry.get("message_sha256"), "received_date": day, "sender_domain": entry.get("sender_domain"),
            "sender_kind": kind, "verdict": verdict, "basis": basis, "candidates": chosen,
            "agency_mail_match": None if not contact else "address" if "@" in contact else "government_domain",
            "later_requests_excluded": later,
            "contact_agencies_not_in_ledger": contacts[contact]["not_in_ledger"] if contacts and contact else 0,
            "not_a_response_candidate": not chosen and kind in ("own_mailbox", "other")}


def pending_ties(project):
    """Read-only view of the pending message-tie decisions (any run; approved and rejected ones are left out)."""
    try:
        rows = approval_queue.load_queue(project)
    except approval_queue.ApprovalQueueError as error:
        raise ValueError("link_evidence_queue_" + error.code) from None
    return [r for r in rows if r["kind"] == draft_templates.MESSAGE_LINK and r["status"] == "pending"
            and isinstance(r.get("item_id"), str) and unmatched.HEX64.fullmatch(r["item_id"])]


def received_day(db, sha, mail_times=None):
    """The message's receipt day from the ledger (read-only), in the received-items register's order: the earliest
    valid incoming mail time, else a unique parent message's mail time, else the earliest occurrence time. None when
    the ledger has no valid time (the date is then unknown and no request is left out by date). ``mail_times`` is
    received_items.mail_received_times (AGE-894: with the project, a verified receipt's declared time counts too);
    without it only the canonical mail rows are read."""
    utc = received_items._utc
    mail = received_items.mail_received_times(db) if mail_times is None else mail_times
    times = list(mail.get(sha, []))
    if not times:
        occurrences = db.execute("SELECT parent_occurrence_id, acquired_at FROM occurrences WHERE original_sha256=?",
                                 (sha,)).fetchall()
        parents = {p for (p,) in db.execute(
            "SELECT DISTINCT p.original_sha256 FROM occurrences o JOIN occurrences p ON p.id=o.parent_occurrence_id "
            "WHERE o.original_sha256=?", (sha,))}
        if len(parents) == 1:
            times = list(mail.get(next(iter(parents)), []))
        if not times:
            times = [t for _parent, v in occurrences if (t := utc(v))]
    return min(times).date().isoformat() if times else None


def collect(db, ties, own_domains=(), platforms=None, tracker_rows=(), tracker_state="not_read", processing=None):
    """Read-only: ledger connection + pending tie rows (+ the request tracker's rows for the agency contact domains) ->
    records-link-evidence-v1 report. ``processing`` (the project's processing-v1) lets a mail's receipt day come from
    its verified export receipt when the canonical row has none (AGE-894)."""
    agency_rows = db.execute("SELECT id, name, portal_host FROM agencies").fetchall()
    hosts = {a: h.strip().lower() for a, _name, h in agency_rows if isinstance(h, str) and h.strip()}
    contacts = contact_domains(tracker_rows, {a: name for a, name, _h in agency_rows})
    requests = db.execute("SELECT id, agency_id, submitted_at FROM requests ORDER BY id").fetchall()
    mail_times = received_items.mail_received_times(db, processing) if ties else {}
    rows = []
    for tie in ties:
        sha = tie["item_id"]
        replaces = (tie.get("evidence") or {}).get("replaces")
        entry = {"message_sha256": sha, "received_date": received_day(db, sha, mail_times),
                 "sender_domain": unmatched._sender_domain(db, sha), "sender_mailbox": unmatched._sender_mailbox(db, sha)}
        row = message_evidence(entry, requests, hosts, own_domains, platforms,
                               exclude=replaces.get("request_id") if isinstance(replaces, dict) else None,
                               contacts=contacts)
        row.update({"decision_id": tie["id"], "source_run_id": tie.get("source_run_id"),
                    "decision": "re-tie" if isinstance(replaces, dict) else "tie"})
        rows.append(row)
    rows.sort(key=lambda r: (r["message_sha256"], r["decision_id"]))
    counts = {v: sum(r["verdict"] == v for r in rows) for v in ("ONE_CANDIDATE", "SEVERAL", "NONE")}
    counts["not_a_response_candidate"] = sum(r["not_a_response_candidate"] for r in rows)
    counts["agency_mail"] = sum(r["sender_kind"] == "agency_mail" for r in rows)
    return {"schema": SCHEMA, "source": "pending message-tie decisions", "review_required": True,
            "tracker": tracker_state, "contact_domains": sum("@" not in key for key in contacts),
            "contact_addresses": sum("@" in key for key in contacts),
            "source_run_ids": sorted({str(r["source_run_id"]) for r in rows}), "counts": counts, "messages": rows}


def read_contacts(project):
    """The project's request tracker (read-only, the register's reader) -> (rows with agency + contact, state).
    Missing tracker -> no contact domains (state ``missing``; ``no_contact_column`` when it has no agency or contact
    column); an unreadable or malformed one is refused."""
    try:
        rows, gaps = register.read_tracker(project / TRACKER, extra=CONTACT_COLUMN)
    except (ValueError, OSError, csv.Error):
        raise ValueError("link_evidence_tracker_invalid") from None
    if "tracker_missing" in gaps:
        return [], "missing"
    if "tracker_column_missing:agency" in gaps or "tracker_column_missing:contact" in gaps:
        return [], "no_contact_column"
    return rows, "read"


def load(project, own_domains=(), platforms=None):
    from ..run_stages import LedgerBusy, snapshot_ro
    project = Path(os.path.abspath(project))
    ties = pending_ties(project)
    tracker_rows, tracker_state = read_contacts(project)
    try:
        with snapshot_ro(project / "processing-v1" / "ledger.sqlite") as db:
            return collect(db, ties, own_domains, platforms, tracker_rows, tracker_state,
                           processing=project / "processing-v1")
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
