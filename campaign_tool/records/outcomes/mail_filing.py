"""Assemble one private mail filing from approved placements, custody evidence and adopted mail.

No changes to original messages, ledger joins, approval decisions or the placement journal.
"""
from collections import Counter, defaultdict
import os
from pathlib import Path
import re
import sqlite3
import time

from .. import approval_queue as aq, ask_ledger, mail_drafts
from . import mail_routing as routing, mail_signals, received_items, unmatched


SYNC_WAIT = 45  # seconds; the mailbox sync runs every ten minutes and takes under fifteen


def _check(ok):
    if not ok:
        raise ValueError("mail_filing_invalid")


def _key(row):
    return row["folder"], str(row["uidvalidity"]), str(row["uid"])


def respect_holds(items, decisions):
    """An explicit no-tie outranks an older tie and a typed join, even if filing later fails."""
    for item in items:
        choice = decisions.get(item["original_sha256"])
        if choice is not None and not unmatched.is_tie(choice):
            item.update(agency_id=None, request_id=None, message_link_held=True)
            item.pop("filing", None)


def _cases(data):
    """Mail reviewed by the custodian can be split across offices. Never pick one by order."""
    reviewed = defaultdict(set)
    earlier = {}
    for office, agency in data["agencies"].items():
        for m in agency["messages"]:
            if m["type"] not in ("received", "sent", "sent context"):
                continue
            case = office, m["request"]
            reviewed[m["cite"]].add(case)
            if m["type"] == "sent":
                earlier[case] = min(m["date"], earlier.get(case, m["date"]))
    return reviewed, earlier


def _approved(data, queue, placements):
    from ..ask_gate import MAIL
    approved = {(r["id"], r["revision"]): r for r in queue if r["status"] == "approved"
                and not r.get("approval_unverified") and r["kind"] in MAIL}
    found = defaultdict(list)
    for placement in placements:
        sent = placement.get("sent_from_mail")
        row = approved.get((placement["queue_id"], placement["revision"]))
        if sent and row and placement["state"] in ("placed", "found_existing") and sent["folder"] == "Sent":
            office = ask_ledger.custodian(data, row)
            found["Sent:" + str(sent["uid"])].append((office, row, sent["at"]))
    return {key: rows[0] for key, rows in found.items() if len(rows) == 1}


def _same_recipient(row, headers):
    if row["kind"] != aq.CORRESPONDENCE:
        return True  # template mail uses the existing placement/thread proof
    value = row["evidence"]["envelope"]["to"]
    expected = routing.addresses(", ".join(value) if type(value) is list else value)
    return bool(expected) and expected == routing.addresses(headers.get("to"))


def _portal(filings, by_sha, assigned):
    """A new portal number belongs to an earlier letter only on a reviewed two-message crosswalk."""
    mapped, aliases, receipts = {}, {}, {}
    for fact in filings:
        _check(type(fact) is dict and set(fact) == {"sent", "receipt", "request_id", "duplicate_id"})
        letter, notice, ref = fact["sent"], fact["receipt"], fact["request_id"]
        sent, ack = by_sha[letter], by_sha[notice]
        case = assigned[letter]
        owner = routing._one(ack["reviewed"])
        _check(sent["sent"] and not ack["sent"] and not ack["blocked"] and owner and owner[0] == case[0]
               and letter not in mapped and ack["stamp"] >= sent["stamp"] and routing.REF.fullmatch(ref)
               and [n.casefold() for n in routing.REF.findall(ack["headers"]["subject"])] == [ref.casefold()]
               and owner[1] in (ref, case[1]))
        target = case[0], ref
        _check(target not in receipts)
        mapped[letter] = target
        receipts[target] = ack["day"]
        # An office's provisional filing name can be replaced, but never alias a prior numbered request.
        if owner == case and case != target:
            _check(not routing.REF.fullmatch(case[1]) and case not in aliases)
            aliases[case] = target
        duplicate = fact["duplicate_id"]
        if duplicate is not None:
            source = case[0], duplicate
            _check(routing.REF.fullmatch(duplicate) and source not in aliases and source != target
                   and any(not m["sent"] and m["reviewed"] == {source}
                           and duplicate in routing.REF.findall(m["headers"].get("subject", ""))
                           for m in by_sha.values()))
            aliases[source] = target
    _check(not aliases.keys() & receipts.keys())
    return mapped, aliases, receipts


def _split_reminder(row, office, headers, day, reviewed, earlier, registered):
    """A reviewed envelope split can preserve the parent office's request ID on the approved row.

    Use only a single earlier request of the actual custodian. Require its number in the approved
    subject and body and the identical Sent subject. Never copy the parent ID or open a case by guess.
    """
    if row["kind"] != aq.CORRESPONDENCE or not day:
        return None
    cases = {case for routes in reviewed.values() for case in routes if case[0] == office}
    cases.update(case for case in registered if case[0] == office)
    case = routing._one(cases)
    if not case or case not in earlier or earlier[case] >= day:
        return None
    ref = re.fullmatch(r"[A-Za-z]{2,8}-([0-9]{2,10})", case[1])
    subject = row["evidence"]["envelope"].get("subject")
    if not ref or not subject or subject != headers.get("subject"):
        return None
    number = ref[1]
    marker = r"#\s*" + number + r"(?=$|\s|[.,:;](?:\s|$))"
    if (not re.search(r"\b(?:PRR|CPRA|PRA|request)\s*" + marker, subject, re.I)
            or subject.count("#") != 1 or re.findall(r"\d{2,}", subject) != [number]
            or row["body"].count("#") != 1 or not re.search(marker, row["body"])):
        return None
    return case


def _prepare(active, data, queue, placements, messages, stamps, items, decisions, registered):
    reviewed, earlier = _cases(data)
    approved = _approved(data, queue, placements)
    counts = Counter(sha for (folder, _, _), sha in active.items() if folder in ("INBOX", "Sent"))
    mails, sent = [], {}
    for key, sha in active.items():
        folder, _, uid = key
        if folder not in ("INBOX", "Sent"):
            continue
        cite = f"{folder}:{uid}"
        routes = reviewed.get(cite, set())
        item = items.get(sha, {})
        existing = item.get("agency_id"), item.get("request_id")
        known = existing if all(existing) else None
        when = stamps.get(key)
        day = ask_ledger.mailbox_time(when).date().isoformat() if when else None
        msg = messages.get(key)
        if msg and msg["eml_sha256"] != sha:
            msg = None
        mail = dict(sha=sha, cite=cite, stamp=when, day=day, reviewed=routes, existing=known,
                    account=msg["account"] if msg else None, headers=routing.headers(msg) if msg else {},
                    sent=folder == "Sent", office=existing[0], item=item)
        mail["blocked"] = (counts[sha] != 1 or routing.AMBIGUOUS.intersection(item.get("diagnostics", ()))
                           or (sha in decisions and not unmatched.is_tie(decisions[sha])))
        if sha in data["non_case"] or decisions.get(sha, {}).get("request_id") == "not_a_response":
            continue
        if mail["sent"]:
            if not (cite in approved and item and msg and not mail["blocked"]):
                continue
            office, row, at = approved[cite]
            if routes:
                case = routing._one(routes)
            elif row["agency_id"] != office:
                case = _split_reminder(row, office, mail["headers"], day, reviewed, earlier, registered)
            else:
                case = office, row["request_id"]
            if (not case or case[0] != office or not when or when != at or not routing.IDENT.fullmatch(case[1])
                    or case[1] == "agency-wide" or not _same_recipient(row, mail["headers"])
                    or (known and case != known) or (mail["office"] and mail["office"] != office)):
                continue
            sent[sha] = case
            mail["draft_id"] = row["id"]
            mail["revision"] = row["revision"]
        mails.append(mail)
    absent = sorted(approved.keys() & {f"Sent:{k[2]}" for k in active if k[0] == "Sent"}
                    - {m["cite"] for m in mails if m["sent"]})
    return mails, sent, earlier, absent


def project(report, *, data, queue, placements, messages, stamps, decisions, registered, filings, signals):
    """Only new run outputs are enriched. Keep active inbox coverage even without an adopted item."""
    respect_holds(report["items"], decisions)
    items = {item["original_sha256"]: item for item in report["items"]}
    mails, approved, earlier, absent = _prepare(data["active"], data, queue, placements, messages, stamps,
                                               items, decisions, registered)
    by_sha = {m["sha"]: m for m in mails}
    current = [f for f in filings if f["sent"] in approved and f["receipt"] in by_sha]
    mapped, aliases, receipts = _portal(current, by_sha, approved)
    known = set(registered)
    letters = {}
    for sha, original in approved.items():
        m = by_sha[sha]
        case = mapped.get(sha, aliases.get(original, original))
        if case != original and m["existing"]:
            _check(case == m["existing"])
        day = min(m["day"], earlier.get(case, m["day"]))
        known.add(case)
        name = data["agencies"].get(case[0], {}).get("name") or case[0]
        row = letters.setdefault(case, dict(agency_id=case[0], agency=name, request_id=case[1], submitted_at=day,
                                            received_at=receipts.get(case), sources=[]))
        row["submitted_at"] = min(row["submitted_at"], day)
        row["sources"].append(dict(draft_id=m["draft_id"], revision=m["revision"], sent_at=m["stamp"],
                                   item_id=m["item"]["item_id"]))
        m.update(case=case, basis="placed_sent")
    index = routing.Index(known)
    for m in mails:
        if not m["sent"]:
            choice = routing._one(m["reviewed"])
            case = aliases.get(choice, choice)
            if m["existing"]:
                m.update(case=m["existing"], basis="existing")
            elif m["blocked"] or (m["office"] and case and m["office"] != case[0]):
                m.update(case=None, basis="held")
            elif case and case in known:
                m.update(case=case, basis="reviewed")
                if choice != case and routing.REF.fullmatch(choice[1]):
                    m["duplicate"] = choice[1]
            elif m["reviewed"]:
                m.update(case=None, basis="office_history")
            else:
                m.update(case=None, basis="unmatched")
        index.remember(m, m["case"])
    index.portals((m, m["case"]) for m in mails if m["case"] and not m["sent"])
    result = {"schema": "records-mail-filing-v1", "requests": list(letters.values()), "inbound": [], "history": [],
              "unregistered_sent": len(absent), "inactive_crosswalks": len(filings) - len(current)}
    for m in mails:
        item = m["item"]
        if m["basis"] == "unmatched" and item and m["stamp"]:
            m["case"], m["basis"] = index.resolve(m, m["office"])
            letter = letters.get(m["case"])
            if letter and m["day"] < letter["submitted_at"]:
                m["case"], m["basis"] = None, "before_request"
        case = m["case"]
        if not m["sent"]:
            ident = received_items.item_id(m["sha"])
            result["inbound"].append(dict(item_id=ident, received_at=m["stamp"], basis=m["basis"],
                                          agency_id=case[0] if case else None, request_id=case[1] if case else None))
            if (not item or m["basis"] == "office_history" or m["basis"] == "existing") and not m["blocked"]:
                # This is the redacted office timeline, including reviewed correspondence outside a request.
                for office, request in sorted(m["reviewed"]):
                    if m["existing"] and office == m["existing"][0]:
                        continue
                    ag = data["agencies"][office]
                    dates = {r["date"] for r in ag["messages"] if r["cite"] == m["cite"] and r["request"] == request}
                    _check(len(dates) == 1)
                    result["history"].append(dict(agency_id=office, agency=ag["name"], item_id=ident,
                                                  date=dates.pop(), conflict=bool(m["existing"])))
        if not case or not item:
            continue
        if not m["existing"] and m["basis"] in ("placed_sent", "reviewed"):
            item.update(agency_id=case[0], request_id=case[1])
        # Header hints can put a message on a private timeline and stop a reminder.
        # Never turn them into an approved item link for drafting or evidence packets.
        info = dict(basis=m["basis"], at=m["stamp"], agency_id=case[0], request_id=case[1])
        if m["sent"]:
            info.update(kind="sent", draft_id=m["draft_id"], revision=m["revision"])
        else:
            info["kind"] = mail_signals.classify(item, m["headers"], signals.get(m["sha"]))
            if m.get("duplicate"):
                info.update(duplicate=m["duplicate"])
        item["filing"] = info
    report["mail_filing"] = result


def snapshot(project_dir):
    """Current inbox boundary for both run and health. A missing catalog supplies no exclusions."""
    project_dir = Path(project_dir)
    if os.path.lexists(ask_ledger.directory(project_dir) / "correspondence.json"):
        data = ask_ledger.load(project_dir, mail=True)
        _check(data["healthy"])
    else:
        raw = ask_ledger.read(project_dir / "mail-history" / "SYNC-STATUS.json", private=False)
        sync = aq._strict_load(raw, "mail_sync")
        _check(sync["success"] is True and sync["in_progress"] is False and sync["failures"] == [])
        data = dict(agencies={}, custodians={}, non_case=set(), active=ask_ledger._receipts(sync, []),
                    synced=sync["time_utc"])
    stamps = {}
    for r in mail_drafts._receipts(project_dir):
        key = _key(r)
        if key in data["active"] and r["original_eml"]["sha256"] == data["active"][key]:
            when = mail_drafts._filed(r)
            if when:
                stamp = mail_drafts._stamp(when)
                _check(stamps.setdefault(key, stamp) == stamp)
    return data, stamps


def enrich(project_dir, db, report, signals, decisions):
    data, stamps = snapshot(project_dir)
    source = ask_ledger.directory(project_dir) / "mail-filings.json"
    if not os.path.lexists(source):
        filings = []
    else:
        raw = ask_ledger.read(source, limit=1 << 20)
        doc = aq._strict_load(raw, "mail_filing_invalid")
        _check(set(doc) == {"schema", "source_project_id", "filings"} and doc["schema"] == "records-mail-filings-v1"
               and doc["source_project_id"] == aq._project_id(project_dir) and type(doc["filings"]) is list
               and len(doc["filings"]) <= 500)
        filings = doc["filings"]
    queue = aq.load_queue(project_dir)
    placements = mail_drafts.sent_from_mail(project_dir, mail_drafts.placements(project_dir), queue=queue)
    rows = received_items._rows(db, "SELECT account,folder,uidvalidity,uid,eml_sha256,headers,message_id FROM mail_messages")
    messages = {_key(row): row for row in rows}
    _check(len(messages) == len(rows))
    known = {(r[0], name) for r in received_items._rows(db, "SELECT agency_id,id,external_ref FROM requests")
             for name in r[1:] if name}
    project(report, data=data, queue=queue, placements=placements, messages=messages, stamps=stamps,
            decisions=decisions, registered=known, filings=filings, signals=signals)


ERRORS = ask_ledger.ERRORS + (sqlite3.Error, RecursionError, IndexError, mail_drafts.MailDraftError)


def _syncing(project_dir):
    """The sync replaces its status file atomically and marks it in progress until the inventory is complete."""
    try:
        raw = ask_ledger.read(Path(project_dir) / "mail-history" / "SYNC-STATUS.json", private=False)
        return aq._strict_load(raw, "mail_sync")["in_progress"] is True
    except ERRORS:
        return False


def after_sync(project_dir, read):
    """Retry a read only while the mailbox sync is running, for a bounded time. Any other error is final."""
    deadline = time.monotonic() + SYNC_WAIT
    while True:
        # The sync can also finish between a failed read and the second look.
        running = _syncing(project_dir)
        try:
            return read()
        except ERRORS:
            if time.monotonic() >= deadline or not (running or _syncing(project_dir)):
                raise
        time.sleep(1)


def attach(project_dir, db, report, signals, decisions):
    """One coherent projection or a visible error. A corrupt input cannot partially alter later drafting."""
    if not os.path.lexists(Path(project_dir) / "mail-history" / "SYNC-STATUS.json"):
        return

    def read():
        candidate = {"items": [dict(item) for item in report["items"]]}
        enrich(project_dir, db, candidate, signals, decisions)
        return candidate

    try:
        _check("message_links_invalid" not in report["diagnostics"])
        candidate = after_sync(project_dir, read)
    except ERRORS:
        report["diagnostics"].append("mail_filing_unavailable")
        report["mail_filing"] = {"error": "filing_unavailable"}
    else:
        report.update(candidate)
