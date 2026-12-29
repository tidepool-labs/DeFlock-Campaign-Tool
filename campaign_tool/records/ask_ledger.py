"""Read-only agency history for drafting. Never open raw mail, attachments or the approval journal.

The custodian's private transcript associates redaction-checked text with mail digests.
The live sync receipt is the coverage boundary. A partial CSV index is not a mailbox.
"""
import csv
import hashlib
import io
import os
import re
import stat
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from . import approval_queue as aq

MODEL = "ask-ledger.json"
# Daily mailbox poll warning in deploy/records-runtime/records-health.service.in.
# Includes the 25-hour fall-back day plus grace. The console export has its own age.
MAX_MAIL_AGE = timedelta(hours=26)
HEX = re.compile(r"[0-9a-f]{64}")
NUMBER = re.compile(r"(?m)^[ \t]*(?:\*\*)?(?:\(([0-9]{1,3})\)|([0-9]{1,3})[.):])(?:\*\*)?(?=[ \t\r\n]|$)[ \t]*")
AMBIGUOUS = re.compile(r"(?im)^[ \t]*(?:[-*•]\s*|item\s+|#{1,6}[ \t]+)?(?:\(\d+\)|\d+[.):–—-])(?=\s)|"
                       r"^[ \t]*(?:\d{1,3}[.)](?=[a-z])|[ivx]{1,6}[.)][ \t]+)|"
                       r"(?:^|[.?!;]\s+)(?:\(\d+\)|\d+[.)])\s+|(?<!\w)\(\d{1,3}\)\s+\w|"
                       r"(?<!\w)1[.)]\s+[^\n]*\s2[.)]\s+\w")
INLINE = re.compile(r"(?<!\S)([1-9][0-9]{0,2})[.)][ \t\r\n]+\w")
# A day after a month name ("identified on August 7. Please ...") ends a sentence, not an item.
MONTH_DAY = re.compile(r"(?i)\b(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec|january|february|march|april|"
                       r"june|july|august|september|october|november|december)\.?[ \t]+$")
QUOTE = re.compile(r"(?im)^(?:[ \t]*>|On [^\n]{1,400} wrote:|[- ]*Original Message[- ]*$|From: .+@|-- *$)")
UNREDACTED = re.compile(r"(?i)\b(?:https?://|www\.|password|access code|verification code|one-time code)"
                        r"|\S+@\S+|\b[a-z0-9_/-]{40,}\b")
STATUS = {"Material supplied": "produced", "No records stated": "no-records",
          "Withholding cited": "denied", "Statement or referral": "answered",
          "Response outstanding": "pending"}
TABLES = {
    "MESSAGE-INDEX.csv": "folder uidvalidity uid sha256",
    "REQUEST-ANSWERS.csv": "answer_id agency request round item subject answer_type anchor_id position",
    "RECEIVED-FILES.csv": "agency request record_id sha256 title unit count",
    "PAGE-LEDGER.csv": "agency request record_id sha256 page read facts unit pages_in_record",
}


def digest(value):
    return hashlib.sha256(aq._canon(value).encode()).hexdigest()


def require(ok):
    if not ok:
        raise ValueError("ask_evidence_invalid")


def numbered(body):
    """Keep the sender's numbers (not necessarily 1..n), line breaks and wording."""
    marks = list(NUMBER.finditer(body))
    require(len(marks) <= 200 and not AMBIGUOUS.search(NUMBER.sub("", body)))
    out = []
    for i, mark in enumerate(marks):
        number = mark[1] or mark[2]
        end = marks[i + 1].start() if i + 1 < len(marks) else len(body)
        text = body[mark.end():end].strip()
        require(text and not number.startswith("0") and (not out or int(number) == int(out[-1]["number"]) + 1))
        # Line-start items already delimit this slice; an inline number on a
        # continuation is just as ambiguous as one on the first line.
        next_number = str(int(number) + 1)
        require(all(m[1] != next_number or MONTH_DAY.search(text, 0, m.start()) for m in INLINE.finditer(text)))
        out.append({"number": number, "text": text})
    return out


def mailbox_time(stamp):
    """Use the register's calendar for both the displayed time and completed log days."""
    from .followup_clock import REGISTER_ZONE
    moment = datetime.fromisoformat(stamp)
    require(moment.tzinfo is not None)
    return moment.astimezone(REGISTER_ZONE)


def fresh(stamp, now=None):
    try:
        cutoff = datetime.fromisoformat(stamp)
        current = now or datetime.now(timezone.utc)
        return (cutoff.tzinfo is not None and current.tzinfo is not None and
                timedelta(0) <= current.astimezone(timezone.utc) - cutoff.astimezone(timezone.utc) <= MAX_MAIL_AGE)
    except (ValueError, TypeError, OverflowError):
        return False


def judged_at(stamp, pinned):
    """The instant an export judges the mail check. It pins its own instant when it starts, so a check that ends while
    it runs is later than that instant and is judged at its own time. A stamp ahead of the clock stays out of date."""
    try:
        done = datetime.fromisoformat(stamp)
        if pinned < done <= datetime.now(timezone.utc):
            return done
    except (ValueError, TypeError):
        pass
    return pinned


def read(path, *, private=True, limit=16 << 20):
    parent = aq._open_chain(path.parent)
    try:
        if private:
            require(aq._private(os.fstat(parent), True))
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        try:
            info = os.fstat(fd)
            require(aq._private(info, False) if private else stat.S_ISREG(info.st_mode))
            data = aq._read_capped(fd, limit)
            require(len(data) <= limit)
            return data
        finally:
            os.close(fd)
    finally:
        os.close(parent)


def table(name, raw):
    rows = csv.DictReader(io.StringIO(raw.decode("utf-8-sig"), newline=""), strict=True)
    require(rows.fieldnames and len(set(rows.fieldnames)) == len(rows.fieldnames)
            and set(TABLES[name].split()) <= set(rows.fieldnames))
    result = list(rows)
    require(all(None not in r and None not in r.values() for r in result))
    return result


def _key(row):
    return row["folder"], str(row["uidvalidity"]), str(row["uid"])


def _receipts(sync, index):
    receipts = sync["message_receipts"]
    require(isinstance(receipts, list) and receipts and type(sync["messages"]) is int
            and len(receipts) == sync["messages"])
    folders = {r["folder"]: r for r in sync["folders"]}
    require(len(folders) == len(sync["folders"]) and {"Sent", "INBOX"} <= folders.keys())
    by_id = {_key(r): r["sha256"] for r in receipts}
    require(len(by_id) == len(receipts) and len({_key(r) for r in index}) == len(index))
    require(all(by_id.get(_key(r)) == r["sha256"] for r in index))
    require(all(HEX.fullmatch(sha) and v.isdecimal() and u.isdecimal() and int(u) > 0
                and v == str(folders[f]["uidvalidity"]) for (f, v, u), sha in by_id.items()))
    for folder, details in folders.items():
        require(sum(f == folder for f, _, _ in by_id) == details["messages"])
    return by_id


def _evidence(agencies, tables, aliases):
    """Only a read unit from the same file, agency and request can support a disposition."""
    names = {a["name"]: a for a in agencies.values()}
    require(len(names) == len(agencies))
    fingerprints = {name: [] for name in names}
    for table_name in ("REQUEST-ANSWERS.csv", "RECEIVED-FILES.csv", "PAGE-LEDGER.csv"):
        for row in tables[table_name]:
            fingerprints[row["agency"]].append(digest([table_name, row]))
    for name, hashes in fingerprints.items():
        names[name]["records"] = digest(sorted(hashes))
    files = {(r["agency"], r["request"], r["record_id"], r["sha256"]): r for r in tables["RECEIVED-FILES.csv"]}
    require(len(files) == len(tables["RECEIVED-FILES.csv"]))
    pages = {}
    read_units = {key: set() for key in files}
    incomplete = set()
    for row in tables["PAGE-LEDGER.csv"]:
        key = row["agency"], row["request"], row["record_id"], row["sha256"]
        file = files.get(key)
        agency = names[row["agency"]]
        if (not file or not HEX.fullmatch(row["sha256"]) or row["read"] != "yes" or not row["facts"].strip()
                or not row["unit"].strip() or row["unit"] != file["unit"] or row["pages_in_record"] != file["count"]
                or not re.fullmatch(r"[1-9][0-9]{0,6}", file["count"])
                or not re.fullmatch(r"[1-9][0-9]{0,6}", row["page"]) or int(row["page"]) > int(file["count"])
                or row["page"] in read_units[key]):
            incomplete.add(row["agency"])
            continue
        read_units[key].add(row["page"])
        cite = row["record_id"] + " p." + row["page"]
        request = aliases.get(row["agency"], {}).get(row["request"], row["request"])
        pages.setdefault((row["agency"], request, row["record_id"], row["page"]), []).append(cite)
        agency["held"].append({"cite": cite, "text": file["title"] + " " + row["facts"]})
    for key, units in read_units.items():
        if not units or str(len(units)) != files[key]["count"]:
            incomplete.add(key[0])
    for name in incomplete:
        names[name]["gaps"].append("Some files still need to be checked.")
    answers = {}
    for row in tables["REQUEST-ANSWERS.csv"]:
        agency = names[row["agency"]]
        cites = pages.get((row["agency"], row["request"], row["anchor_id"], row["position"]), [])
        status = STATUS.get(row["answer_type"], "unknown")
        verified = len(cites) == 1 and row.get("anchor_basis") not in ("Transcript", "Pending PDF")
        if not verified and (status != "pending" or row["anchor_id"]):
            status = "unknown"
        ref = row["answer_id"] + (" · " + cites[0] if verified else "")
        items = [row["item"]]
        span = re.fullmatch(r"([1-9]\d{0,2})\s*[-–]\s*([1-9]\d{0,2})", row["item"])
        if span and 0 < int(span[2]) - int(span[1]) < 200:
            items = [str(i) for i in range(int(span[1]), int(span[2]) + 1)]
            # A grouped response cannot establish a disposition for each member.
            if status != "pending":
                status = "unknown"
        for number in items:
            key = (row["agency"], row["request"], row["round"], number)
            answers.setdefault(key, []).append((status, ref))
        agency["subjects"].append({"cite": row["answer_id"], "text": row["subject"]})
    return answers


def _message(agency, item, cite, kind, answers):
    day = date.fromisoformat(item["date"]).isoformat()
    text, request = item["text"], item["request"]
    require(all(isinstance(s, str) and s.strip() and not UNREDACTED.search(s) for s in (text, request, cite)))
    source = {"date": day, "request": request, "cite": cite}
    message = {**source, "type": kind, "text": text}
    agency["messages"].append(message)
    if kind == "received":
        return
    original = QUOTE.split(text, 1)[0]
    try:
        items = numbered(original)
    except ValueError:
        agency["gaps"].append(cite + " · ambiguous numbering")
        return
    # An office may also receive public comments. Retain them in the thread and
    # the review digest. The label can never remove a numbered item.
    if kind == "sent" and not items and item.get("context_only") is True:
        message["type"] = "sent context"
    for ask in items:
        key = (agency["name"], request, item.get("round"), ask["number"])
        results = answers.get(key, [])
        status = results[0][0] if len(results) == 1 else "unknown"
        agency["asks"].append({**source, **ask, "id": cite + "#" + ask["number"], "status": status,
                               "refs": [ref for _, ref in results]})


def build(sync, tables, catalog):
    """Join one immutable input set. Absence, conflicting evidence and unreviewed mail never mean NEW."""
    by_id = _receipts(sync, tables["MESSAGE-INDEX.csv"])
    healthy = sync["success"] is True and sync["in_progress"] is False and sync["failures"] == []
    agencies = {key: {"name": name, "asks": [], "messages": [], "subjects": [], "held": [], "gaps": []}
                for key, name in catalog["agencies"].items()}
    require(agencies and all(re.fullmatch("[a-z0-9-]+", k) and isinstance(a["name"], str)
                             and a["name"].strip() and not UNREDACTED.search(a["name"]) for k, a in agencies.items())
            and isinstance(catalog["covered"], list) and set(catalog["covered"]) <= agencies.keys()
            and isinstance(catalog["mail"], dict))
    answers = _evidence(agencies, tables, catalog.get("aliases", {}))
    unassigned = 0
    pending = catalog.get("unresolved", {})
    require(isinstance(pending, dict))
    identities = {key: [] for key in agencies}
    missing = {key: 0 for key in agencies}
    for (folder, validity, uid), sha in sorted(by_id.items(), key=lambda pair: (pair[0][0], int(pair[0][2]))):
        if folder not in ("Sent", "INBOX"):
            continue  # a saved or discarded draft is never a sent message
        routes = catalog["mail"].get(sha)
        if routes is None:
            unassigned += 1
            # The custodian can narrow uncertainty to the affected offices. A newly
            # arrived, as yet unclassified message has no safe narrower boundary.
            affected = pending.get(sha, list(agencies))
            require(isinstance(affected, list) and affected and set(affected) <= agencies.keys())
            for key in affected:
                missing[key] += 1
            continue
        require(isinstance(routes, list) and sha not in pending)  # [] is a reviewed non-case message
        for route in routes:
            identities[route["agency"]].append((folder, validity, uid, sha))
            kind = "sent" if folder == "Sent" else "received"
            _message(agencies[route["agency"]], route, f"{folder}:{uid}", kind, answers)
    for item in catalog.get("submissions", []):
        quoted, restated = item.get("quoted", False), item.get("restated", False)
        require(type(quoted) is bool and type(restated) is bool and not (quoted and restated))
        kind = "quoted" if quoted else "restated" if restated else "submitted"
        _message(agencies[item["agency"]], item, item["cite"], kind, answers)
    for key, agency in agencies.items():
        if missing[key]:
            agency["gaps"].append("Messages still to check for this office · %d" % missing[key])
        if key not in catalog["covered"]:
            agency["gaps"].append("Check this office’s full message history before drafting.")
        scope = {m["cite"]: m for m in agency["messages"]}
        require(len(scope) == len(agency["messages"]))
        for ask in agency["asks"]:
            decision = catalog.get("outcomes", {}).get(key, {}).get(ask["id"])
            if decision:
                reply = scope[decision["cite"]]
                require(reply["type"] == "received" and reply["date"] >= ask["date"]
                        and reply["request"] == ask["request"]
                        and decision["status"] in {*STATUS.values(), "closed", "unknown"})
                ask.update(status=decision["status"], refs=[decision["cite"]])
        agency["messages"].sort(key=lambda m: m["date"])
        agency["asks"].sort(key=lambda a: a["date"])
        for holding in catalog.get("holdings", {}).get(key, []):
            require(holding["text"].strip() and holding["cite"].strip()
                    and not UNREDACTED.search(holding["cite"]))
            agency["held"].append({"text": holding["text"], "cite": holding["cite"]})
        agency["coverage"] = digest([catalog.get("source_project_id"), key, identities[key], agency])
    return {"agencies": agencies, "healthy": healthy, "synced": sync["time_utc"], "unassigned": unassigned,
            "custodians": catalog.get("custodians", {}), "coverage": digest([sorted(by_id.items()), tables, catalog])}


def directory(project):
    root = Path(project).absolute()
    return root.with_name(root.name + "-draft-evidence")


def load(project, *, mail=False):
    """The records owner supplies the restricted sibling directory. Never write the project."""
    evidence = directory(project)
    history = Path(project) / "mail-history"
    raw = read(history / "SYNC-STATUS.json", private=False)
    sync = aq._strict_load(raw, "ask_sync")
    catalog = aq._strict_load(read(evidence / "correspondence.json"), "ask_catalog")
    require(catalog["source_project_id"] == aq._project_id(project))
    tables = {name: table(name, read(evidence / name)) for name in TABLES}
    data = build(sync, tables, catalog)
    if mail:
        # Never derive reviewed exclusions from the absence of a transcript.
        data["active"] = _receipts(sync, tables["MESSAGE-INDEX.csv"])
        data["non_case"] = {sha for sha, routes in catalog["mail"].items() if routes == []}
    require(raw == read(history / "SYNC-STATUS.json", private=False))
    return data


def custodian(data, row):
    """An approved split of a shared request is specific to this draft and envelope."""
    require(isinstance(data["custodians"], dict))
    if row["id"] not in data["custodians"]:
        return row["agency_id"]
    choice = data["custodians"][row["id"]]
    envelope = row["evidence"]["envelope"]
    require(isinstance(envelope, dict) and envelope and choice["envelope"] == digest(envelope)
            and choice["agency"] in data["agencies"])
    return choice["agency"]


def display_office(data, row):
    """Use the same recipient for the ledger, calendar and deadline. Never rewrite the signed row."""
    if data is None:
        return row["agency_id"], None
    try:
        key = custodian(data, row)
        return key, data["agencies"][key]["name"]
    except ERRORS:
        return "", "Unconfirmed office"


def mail_context(source, rows):
    """One evidence read for the custodian, the drafts ready to decide and why each other pending letter waits."""
    from . import ask_gate, console_page_asks
    drafts = [r for r in rows if r["kind"] in ask_gate.MAIL]
    data = source.ask_history() if drafts else None
    ready = {r["id"] for r in drafts if r["status"] == "pending" and ask_gate.eligible(data, r)}
    return {"mail_offices": {r["id"]: display_office(data, r) for r in drafts} if data else {},
            "ready_mail": ready,
            "held_mail": {r["id"]: console_page_asks.why_held(data, r) for r in drafts
                          if r["status"] == "pending" and r["id"] not in ready}}


def gaps(data, key, now=None):
    if not data or key not in data["agencies"]:
        return ["Agency correspondence is missing"]
    problems = list(data["agencies"][key]["gaps"])
    if data["healthy"] is not True or not fresh(data["synced"], now):
        problems.append("The mailbox check is incomplete or out of date.")
    return problems


ERRORS = (aq.ApprovalQueueError, OSError, ValueError, TypeError, KeyError, AttributeError, csv.Error, OverflowError)


def model(project, now=None):
    """Private console export. No message headers, file text, receipt table or paths."""
    from . import ask_gate
    try:
        data = ask_gate.evaluated(project, now=now)
        if "strategy" in data:
            data["strategy"].pop("lessons", None)
            for claims in data["strategy"].get("claims", {}).values():
                for claim in claims.values():
                    claim.pop("evidence", None)
            for entries in data["strategy"].get("vendors", {}).values():
                for vendor in entries:
                    vendor.pop("evidence", None)
        for agency in data["agencies"].values():
            del agency["held"], agency["subjects"]
        return data
    except ERRORS:
        return {"state": "unavailable", "code": "ask_evidence_unavailable"}
