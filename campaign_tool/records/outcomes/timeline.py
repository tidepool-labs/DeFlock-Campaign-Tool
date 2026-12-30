"""Private per-run request timeline (REC-TL-1).

Merges, for every request in the same run's register, the register clocks, the run's received
items, the approval journal, the outbox receipts and operator-entered manual events into dated
events, a stage, a next action with an owner, labelled overdue marks and an extension-chain flag.

Read only: it sends, posts, approves and publishes nothing, writes no ledger or journal, and
reads no draft or message body (only ids, kinds, states and dates). Everything is data driven;
no agency, campaign or jurisdiction is named here. Overdue marks are arithmetic on our records,
never a legal finding. Output: run-outputs/<run_id>/outcomes/timeline.json (0700/0600), a derived
view recomputed per run and replaced atomically; nobody edits it by hand.

Manual events (append-only, read here, written by the console): ``<project>/manual-events.jsonl``,
one JSON object per line: ``{"event_id", "agency_id", "request_id", "type", "date", "summary",
"actor"}`` plus optional ``"new_date"`` (extension notices and promised dates) and ``"corrects"``
(an event_id earlier in the journal for the same request; both stay listed, the earlier one is
marked superseded when the correction takes effect).
"""
from __future__ import annotations

from datetime import date, datetime
from zoneinfo import ZoneInfo
import hashlib
import json
import os
import re
import sqlite3
import stat

from ..draft_templates import NEXT_STEP_KINDS
from .register import production_admission

SCHEMA = "records-timeline-v1"
MAX_INPUT_BYTES = 64 * 1024 * 1024
MAX_OUTPUT_BYTES = 64 * 1024 * 1024
MAX_MANUAL = 20000
OVERDUE_LABEL = "past the statutory date on our records; not a legal finding"
EXTENSION_LABEL = "extension total exceeds 14 days on our records"
EVENT_TYPES = ("sent", "acknowledged", "extension notice", "promised date", "determination", "production",
               "denial", "no records", "fee estimate", "our follow-up sent", "call", "portal check", "closed",
               "received", "draft", "hand note", "clarification requested")
# Stage ladder, lowest to highest; the stage is the highest one the evidence reaches.
STAGES = ("not_started", "drafted", "sent", "acknowledged", "extended", "determined", "produced", "denied",
          "no_records", "analysed", "follow_up_drafted", "follow_up_sent")
EVENT_STAGE = {"sent": "sent", "acknowledged": "acknowledged", "extension notice": "extended",
               "determination": "determined", "production": "produced", "denial": "denied",
               "no records": "no_records", "our follow-up sent": "follow_up_sent"}
COMPLETION_TYPES = frozenset({"closed", "determination", "production", "denial", "no records"})
ITEM_EVENT = {"response": "acknowledged", "extension": "extension notice", "denial": "denial",
              "fee": "fee estimate", "records": "production", "other": "received"}
FOLLOW_UP_KINDS = frozenset({"followup-missing-records", "appeal-denial", "reply-extension", "fee-reply", "followup-playbook"})
LIMITS = (
    "Private; REVIEW REQUIRED. Arithmetic on our records, not a legal finding.",
    "Overdue marks use the register clock (basis recorded_receipt or submission_proxy); receipt may be "
    "unverified and portal-only replies may be unseen.",
    "Stage is the furthest step the recorded events reach; it does not assess whether a response was complete.",
    "Nothing here sends, posts or approves anything; sending stays manual.",
)
_RUN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
_DAY = re.compile(r"\d{4}-\d{2}-\d{2}")


def _need(condition, code):
    if not condition:
        raise ValueError(code)


def _day(value):
    """Return a date from an ISO date or datetime string, else None."""
    if not isinstance(value, str) or not _DAY.match(value.strip()):
        return None
    try:
        return date.fromisoformat(value.strip()[:10])
    except ValueError:
        return None


def _iso(day):
    return day.isoformat() if day else None


def _correspondence_date(value):
    """Pacific calendar day for an instant; a date-only source stays date-only."""
    if not isinstance(value, str):
        return None
    try:
        if len(value) == 10:
            return date.fromisoformat(value).isoformat()
        instant = datetime.fromisoformat(value.replace('Z', '+00:00'))
        if instant.tzinfo is None or instant.utcoffset() is None:
            return None
        return instant.astimezone(ZoneInfo('America/Los_Angeles')).date().isoformat()
    except (ValueError, OverflowError):
        return None


def _canon(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False)


def register_sha256(register):
    """Digest of the canonical register document this timeline was derived from (binds every register field)."""
    return hashlib.sha256(_canon(register).encode("utf-8")).hexdigest()


# ---------------------------------------------------------------- pure merge

def _event(day, kind, summary, source, **extra):
    return {"date": _iso(day), "type": kind, "summary": summary, "source": source, **extra}


def _not_yet(event, today):
    """A completion or a correction dated after today: kept in history, without effect until its day."""
    return ((event["type"] in COMPLETION_TYPES or bool(event.get("corrects")))
            and (day := _day(event["date"])) is not None and day > today)


AGENCY_WIDE = "agency-wide"  # next_steps.AGENCY_WIDE: the queue label for a draft tied to no single request
AMBIGUOUS_IDENTITY = "Resolve the ambiguous request identity before following up"


def _matches(row, agency, request):
    return (agency == row.get("agency_key") and request is not None
            and request in (row.get("ledger_request_id"), row.get("request_id")))


def request_aliases(row):
    """Same-agency exact aliases; equal internal and external IDs count once per row."""
    return {(row.get("agency_key"), ref) for ref in (row.get("ledger_request_id"), row.get("request_id"))
            if isinstance(ref, str) and ref}


def ambiguous_request_aliases(rows):
    """An alias belongs to one register row, even when separate rows have equal values."""
    seen, ambiguous = set(), set()
    for row in rows:
        for alias in request_aliases(row):
            if alias in seen:
                ambiguous.add(alias)
            seen.add(alias)
    return ambiguous


def _extension_chain(clock, events):
    """Extension notices with their stated new dates, against the 14-day limit on our records."""
    notices = [e for e in events if e["type"] == "extension notice" and not e.get("superseded")]
    dates = sorted({d for e in notices for d in e.get("new_dates", []) if d})
    limit = _day(clock.get("extended_due"))
    latest = _day(dates[-1]) if dates else None
    exceeds = bool(limit and latest and latest > limit)
    return {"count": len(notices), "new_dates": dates, "latest": _iso(latest), "limit_14_day": _iso(limit),
            "exceeds_14_days": exceeds, "label": EXTENSION_LABEL if exceeds else None}


def _marks(row, today, events, closed):
    clock = row.get("deadline") or {}
    marks = []
    if closed:
        return marks
    state = clock.get("state")
    determined = any(e["type"] in ("determination", "production", "denial", "no records")
                     and not e.get("superseded") for e in events)
    if state == "past_due_reminder" and not determined:
        marks.append({"kind": "statutory_date_passed", "date": clock.get("due"), "basis": clock.get("basis"),
                      "label": OVERDUE_LABEL})
    elif state == "unknown":
        marks.append({"kind": "unknown", "date": None, "basis": clock.get("basis"),
                      "label": "no usable clock on our records; overdue status unknown"})
    finishing = [e for e in events if e["type"] in ("production", "denial", "no records")
                 and not e.get("superseded")]
    active_only = None
    if finishing:
        # An earlier installment can leave the explicit register promise outstanding,
        # but it must not revive other past promises.
        promise = row.get("promised") or {}
        active = _day(promise.get("date"))
        if (str(row.get("status", "")).casefold() != "partial" or promise.get("state") != "passed"
                or not active or any(e["type"] != "production" or not (day := _day(e["date"])) or day >= active
                                     for e in finishing)):
            return marks
        active_only = _iso(active)
    promised = sorted({d for e in events if e["type"] in ("promised date", "extension notice")
                       and not e.get("superseded") for d in e.get("new_dates", [])})
    passed = [d for d in promised if _day(d) and _day(d) < today and (active_only is None or d == active_only)]
    if passed and not any(_day(d) and _day(d) >= today for d in promised):
        marks.append({"kind": "promised_date_passed", "date": passed[-1], "basis": "agency_promised",
                      "label": OVERDUE_LABEL})
    return marks


def _next_action(row, stage, drafts, closed, marks):
    if closed:
        return {"owner": "none", "action": "nothing: recorded closed"}

    def order(d):
        return (str(d.get("draft_kind")), str(d.get("draft_id")))
    pending = sorted((d for d in drafts if d["status"] == "pending"), key=order)
    approved = sorted((d for d in drafts if d["status"] == "approved"), key=order)
    if pending:
        return {"owner": "G", "action": f"approve, edit or reject the pending {pending[0]['draft_kind']} draft"}
    if approved:
        return {"owner": "G", "action": f"send the approved {approved[0]['draft_kind']} draft yourself "
                                        "(sending stays manual)"}
    action = row.get("next_action")
    if action == "clarify":
        return {"owner": "coordinator", "action": "resolve missing or conflicting scope, identity or dates"}
    if action == "follow up":
        return {"owner": "coordinator", "action": "draft a cited follow-up for review"}
    if action == "record answer":
        return {"owner": "coordinator", "action": row.get("action_reason") or
                "an agency reply arrived; record the determination, extension or production before any reminder"}
    if action == "nothing":
        return {"owner": "none", "action": "nothing: recorded complete"}
    if any(m["kind"] == "unknown" for m in marks):
        return {"owner": "coordinator", "action": "establish the clock for this request"}
    return {"owner": "agency", "action": "wait for the agency; the determination period is running"}


def build_timeline(register, received, drafts, outbox, manual, *, run_id):
    """Pure merge. Inputs are already-parsed documents; unmatched events are counted, never dropped."""
    today = _day(register.get("as_of"))
    _need(today is not None, "timeline_register_as_of")
    requests, matched = [], set()
    rows = register.get("requests", [])
    ambiguous = ambiguous_request_aliases(rows)
    items = list((received or {}).get("items", []))
    from . import mail_views
    mailed = {(i["filing"]["draft_id"], i["filing"]["revision"]): (i["agency_id"], i["request_id"])
              for i in items if i.get("filing", {}).get("kind") == "sent"}

    def binds(row, agency, request):
        return _matches(row, agency, request) and (agency, request) not in ambiguous

    for row in rows:
        agency, request = row.get("agency_key"), row.get("ledger_request_id")
        events, draft_rows = [], []
        clock = row.get("deadline") or {}
        if clock.get("determination_at"):
            events.append(_event(_day(clock["determination_at"]), "determination",
                                 "determination recorded in the register", {"kind": "register", "request": row.get("request_id")}))
        issues = list(row.get("issues", []))
        identity_hold = not ambiguous.isdisjoint(request_aliases(row))
        if identity_hold:
            issues.append(AMBIGUOUS_IDENTITY)
        produced, issue = production_admission(row.get("production_at"), today, _day(row.get("request_date")))
        if issue and issue not in issues:
            issues.append(issue)
        if produced:
            events.append(_event(produced, "production", "production recorded in the register",
                                 {"kind": "register", "request": row.get("request_id")}))
        if clock.get("extension_recorded"):
            events.append(_event(_day(clock.get("extended_due")), "extension notice",
                                 "extension recorded in the register (no notice date held)",
                                 {"kind": "register", "request": row.get("request_id")},
                                 new_dates=[], undated=True))
        promise = row.get("promised") or {}
        if promise.get("state") in ("passed", "due_today", "upcoming") and _day(promise.get("date")):
            events.append(_event(_day(promise["date"]), "promised date", "promised date recorded in the register",
                                 {"kind": "register", "request": row.get("request_id")},
                                 new_dates=[_iso(_day(promise["date"]))]))
        for it in items:
            if not binds(row, *mail_views.identity(it)):
                continue
            matched.add(("item", it.get("item_id")))
            label = it.get("filing", {}).get("kind")
            # Auto-replies and portal notices can quote dates such as a return from leave.
            # Only substantive items keep the normal stated-date path below.
            if label in mail_views.WORDS and not (label == "records" and it.get("kind") == "records"):
                events.append(mail_views.event(it, row))
                continue
            kind = ITEM_EVENT.get(it.get("kind"), "received")
            stated = sorted({d["date"] for d in it.get("deadlines", []) if isinstance(d, dict) and d.get("date")})
            extra = {"new_dates": stated} if kind == "extension notice" else {}
            when = (it.get("filing") or {}).get("at") or it.get("received_at")
            if label:
                extra.update(mail_kind=label, mail_at=when)
            events.append(_event(_day(_correspondence_date(when) if label else when), kind, f"received {it.get('kind')} item",
                                 {"kind": "received_item", "item_id": it.get("item_id")},
                                 analysed=it.get("comparison_status") not in (None, "unresolved"),
                                 correspondence_date=_correspondence_date(when), **extra))
            if kind != "extension notice":
                for d in stated:
                    events.append(_event(_day(d), "promised date", "date stated by the agency in a received item",
                                         {"kind": "received_item", "item_id": it.get("item_id")}, new_dates=[d]))
        for d in drafts:
            placed = mailed.get((d.get("id"), d.get("revision")))
            if placed:
                if binds(row, *placed):
                    matched.add(("draft", d["id"]))
                    events.append(_event(_day(_correspondence_date(d.get("created_at"))), "draft",
                                         "draft sent from mail", {"kind": "approval_journal", "draft_id": d["id"]},
                                         draft_kind=d["kind"], draft_status="sent"))
                continue
            # Only next-step drafts use the queue's agency-wide label; for other kinds it is a literal request ID.
            if not (binds(row, d.get("agency_id"), d.get("request_id"))
                    or (d.get("agency_id") == agency and d.get("request_id") == AGENCY_WIDE
                        and d.get("kind") in NEXT_STEP_KINDS)):
                continue
            matched.add(("draft", d.get("id")))
            if not (d.get("approval_evidence") or {}).get("send"):  # that one is letter_send.py's: no step says "send it yourself"
                draft_rows.append({"draft_id": d.get("id"), "draft_kind": d.get("kind"), "status": d.get("status")})
            events.append(_event(_day(d.get("created_at")), "draft", f"{d.get('kind')} draft {d.get('status')}",
                                 {"kind": "approval_journal", "draft_id": d.get("id")},
                                 draft_kind=d.get("kind"), draft_status=d.get("status")))
        for o in outbox:
            if not binds(row, o.get("agency_id"), o.get("request_id")) or o.get("state") != "sent":
                continue
            matched.add(("outbox", o.get("idempotency_key")))
            followup = o.get("kind") == "send_followup"
            events.append(_event(_day(o.get("sent_at")), "our follow-up sent" if followup else "sent",
                                 "follow-up sent" if followup else "request sent",
                                 {"kind": "outbox_receipt", "key": o.get("idempotency_key"),
                                  "message_id": o.get("message_id")},
                                 correspondence_date=_correspondence_date(o.get("sent_at"))))
        manual_by_id = {}
        for m in manual:
            if not binds(row, m.get("agency_id"), m.get("request_id")):
                continue
            event_id, corrects = m.get("event_id"), m.get("corrects")
            matched.add(("manual", event_id))
            new = [m["new_date"]] if _day(m.get("new_date")) else []
            event = _event(_day(m.get("date")), m["type"], m.get("summary") or m["type"],
                           {"kind": "manual", "event_id": event_id, "actor": m.get("actor")},
                           new_dates=new, superseded=False, corrects=corrects)
            # A future completion or correction stays in the journal but changes nothing yet.
            if corrects and corrects in manual_by_id and not _not_yet(event, today):
                manual_by_id[corrects]["superseded"] = True
            manual_by_id[event_id] = event
            events.append(event)
        # A mailbox follow-up can prove the latest contact without being the original submission.
        # Keep the register's original day on the board when no dated Sent event already covers it.
        if (any(e.get("mail_kind") == "followup" for e in events) and _day(row.get("submitted_at"))
                and not any(e["type"] == "sent" and e["date"] and not e.get("superseded") and not _not_yet(e, today)
                            for e in events)):
            events.append(_event(_day(row["submitted_at"]), "sent", "earlier request submitted",
                                 {"kind": "register", "request": row.get("request_id")}))
        events = [e for e in events if e["date"] or e["type"] == "extension notice"]
        events.sort(key=lambda e: (e["date"] or "9999", e["type"], json.dumps(e["source"], sort_keys=True)))
        # Keep future completions and corrections in history, not in the current stage, marks or action.
        # Promise dates still describe obligations ahead, not events that completed the request.
        live = [e for e in events if not e.get("superseded") and not _not_yet(e, today)]
        closed = any(e["type"] == "closed" for e in live) or str(row.get("status", "")).casefold() in (
            "complete", "completed", "closed", "withdrawn", "fulfilled")
        reached = {"not_started"}
        for e in live:
            if e["type"] in EVENT_STAGE:
                reached.add(EVENT_STAGE[e["type"]])
            if e["type"] == "draft" and e.get("draft_status") != "rejected":
                reached.add("follow_up_drafted" if e.get("draft_kind") in FOLLOW_UP_KINDS else "drafted")
            if e.get("analysed"):
                reached.add("analysed")
        stage = max(reached, key=STAGES.index)
        chain = _extension_chain(clock, live)
        marks = _marks(row, today, live, closed)
        requests.append({
            "agency_key": agency, "agency": row.get("agency"), "request_id": row.get("request_id"),
            "ledger_request_id": request, "stage": stage, "closed": closed,
            "clocks": {k: clock.get(k) for k in ("basis", "state", "base_due", "extended_due", "due",
                                                  "recorded_due", "determination_at")},
            "extension_chain": chain,
            "overdue_marks": marks,
            "next_action": ({"owner": "coordinator", "action": AMBIGUOUS_IDENTITY} if identity_hold else
                            mail_views.action(row, live, _next_action(row, stage, draft_rows, closed, marks))),
            "issues": issues,
            "events": [{k: v for k, v in e.items() if k not in ("analysed", "undated")} for e in events]})
    unmatched = {kind: sum(1 for t, key in (
        [("item", i.get("item_id")) for i in items] + [("draft", d.get("id")) for d in drafts]
        + [("outbox", o.get("idempotency_key")) for o in outbox if o.get("state") == "sent"]
        + [("manual", m.get("event_id")) for m in manual]) if t == kind and (t, key) not in matched)
                 for kind in ("item", "draft", "outbox", "manual")}
    return {"schema": SCHEMA, "run_id": run_id, "as_of": register["as_of"], "register_sha256": register_sha256(register),
            "visibility": "private", "review_required": True, "requests": requests, "request_count": len(requests),
            "unmatched": unmatched, "limits": list(LIMITS),
            **({"agency_mail": mail_views.inbox(received["mail_filing"], requests, drafts)}
               if (received or {}).get("mail_filing") else {})}


# ---------------------------------------------------------------- IO

def _read_bytes(path):
    info = path.lstat()
    _need(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size <= MAX_INPUT_BYTES,
          "timeline_input_file")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as stream:
        raw = stream.read(MAX_INPUT_BYTES + 1)
    _need(len(raw) <= MAX_INPUT_BYTES, "timeline_input_file")
    return raw


def _loads(raw):
    def unique(pairs):
        out = {}
        for key, value in pairs:
            _need(key not in out, "timeline_duplicate_key")
            out[key] = value
        return out
    try:
        return json.loads(raw, object_pairs_hook=unique)
    except (json.JSONDecodeError, UnicodeError, RecursionError):
        raise ValueError("timeline_input_json") from None


def read_manual_events(path):
    """Valid manual events in file order. A malformed or unknown-type line refuses the whole file."""
    try:
        raw = _read_bytes(path)
    except FileNotFoundError:
        return []
    out, seen = [], set()
    for line in raw.decode("utf-8").splitlines():
        if not line.strip():
            continue
        event = _loads(line.encode("utf-8"))
        _need(type(event) is dict and event.get("type") in EVENT_TYPES and _day(event.get("date"))
              and isinstance(event.get("actor"), str) and event["actor"].strip()
              and isinstance(event.get("event_id"), str) and event["event_id"] not in seen
              and isinstance(event.get("agency_id"), str) and isinstance(event.get("request_id"), str),
              "timeline_manual_event")
        seen.add(event["event_id"])
        out.append({k: event[k] for k in ("event_id", "agency_id", "request_id", "type", "date", "actor")}
                    | {k: event[k] for k in ("summary", "new_date", "corrects") if isinstance(event.get(k), str)})
        _need(len(out) <= MAX_MANUAL, "timeline_manual_event")
    return out


def read_outbox_receipts(path):
    """Sent rows only, metadata only (no draft body): a missing journal means no receipts."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return []
    _need(stat.S_ISREG(info.st_mode) and not path.is_symlink(), "timeline_outbox_file")
    db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        rows = db.execute("SELECT idempotency_key, kind, request_id, agency_id, sent_at, provider_receipt "
                          "FROM outbox WHERE state='sent' ORDER BY idempotency_key").fetchall()
    finally:
        db.close()
    out = []
    for key, kind, request, agency, sent_at, receipt in rows:
        try:
            message_id = json.loads(receipt or "{}").get("provider_message_id")
        except (ValueError, AttributeError):
            message_id = None
        out.append({"idempotency_key": key, "kind": kind, "request_id": request, "agency_id": agency,
                    "sent_at": sent_at, "state": "sent",
                    "message_id": message_id if isinstance(message_id, str) else None})
    return out


def write_run_timeline(project, run_id):
    """Outputs-stage hook, after the register and received items exist.

    Missing register: nothing written. A missing received-items file or approval journal counts as
    empty. The file is replaced atomically because it is a recomputed view of append-only inputs.
    """
    from .. import approval_queue
    from . import received_items as _ri
    try:
        _need(_RUN_ID.fullmatch(run_id) is not None, "timeline_run_id")
        project = _ri._safe_dir(project)
        run_dir = _ri._safe_dir(project / "run-outputs" / run_id)
        outcomes = _ri._safe_dir(run_dir / "outcomes")
        try:
            register = _loads(_read_bytes(run_dir / "CURRENT-REQUEST-REGISTER.json"))
        except FileNotFoundError:
            return {"requests": [], "skipped": "inputs_missing"}
        try:
            received = _loads(_read_bytes(outcomes / "received-items.json"))
        except FileNotFoundError:
            received = {"items": []}
        _need(type(register) is dict and type(register.get("requests")) is list and type(received) is dict
              and type(received.get("items")) is list, "timeline_input_shape")
        drafts = approval_queue.load_queue(project)
        outbox = read_outbox_receipts(project / "outbox" / "outbox.sqlite")
        manual = read_manual_events(project / "manual-events.jsonl")
        report = build_timeline(register, received, drafts, outbox, manual, run_id=run_id)
        encoded = (_canon(report) + "\n").encode("utf-8")
        _need(len(encoded) <= MAX_OUTPUT_BYTES, "timeline_output_bound")
        outcomes.mkdir(mode=0o700, exist_ok=True)
        os.chmod(outcomes, 0o700)
        target = outcomes / "timeline.json"
        if os.path.lexists(target):
            _need(stat.S_ISREG(target.lstat().st_mode) and not target.is_symlink(), "timeline_target_invalid")
        temporary = outcomes / ".timeline.json.tmp"
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, target)
        return report
    except (ValueError, sqlite3.Error, approval_queue.ApprovalQueueError, UnicodeError) as error:
        raise OSError("TIMELINE_UNAVAILABLE") from error
