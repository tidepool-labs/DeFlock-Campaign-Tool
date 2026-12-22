"""Admin console Screens A and B: the Board across agencies and one agency's timeline (REC-CON-1).

Read-only view over one run's ``outcomes/timeline.json`` (REC-TL-1), with the tier-1 line from the response
items (REC-ITEM-1) and release-link expiry (REC-LINK-1). Each source fails alone and is named unavailable;
nothing is created, fetched, sent, approved or published. Agencies, requests and clocks are data read from
those files; nothing here is specific to one campaign. Overdue marks are the labelled arithmetic from the
timeline, never a legal finding.

  records panel  ->  GET /board[?filter=overdue|waiting|ours|closed]   (Screen A)
                     GET /agency?agency=ID                              (Screen B)
"""
import hashlib
import json
import os
import re
import urllib.parse
from datetime import date, datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from .. import law
from . import campaign_config, agency_retention, deadline_calc, denial_log, followup_clock
from . import console_documents as cd
from .outcomes import release_links as _rl
from .outcomes import timeline as _tl
from .outcomes.reading import esc
from . import console_layout, console_followups
from . import console_page_comparison as _pc, console_page_facts as _pf

FILTERS = {"all": "All", "overdue": "Past due", "waiting": "Waiting for them", "ours": "Waiting for us",
           "closed": "Closed"}
OURS = ("G", "coordinator")
CONTACT_SOURCES = ("received_item", "outbox_receipt", "sent_mail", "manual")
# Drafts are ours; a promised date is a date the agency stated, not a contact on that day.
NOT_CONTACT = ("draft", "promised date", "hand note")
EXPIRING_DAYS = 14
RETENTION_FILE = "agency-retention.csv"  # per campaign: <project>/agency-retention.csv, never the repo's pilot copy
RETENTION_ABSENT = "No statements yet on how long agencies keep data."
READING_LABEL = "Some rows were read by a computer and still need a person to check them. Not a legal finding."
# AGE-3184 live census 12-15: the agency page read "No reviewed comparison input is installed; every row is unknown".
# #2453 review: it says only the fact, never how many checks it leaves not known (the counts line above says that).
NO_FACTS = "No checked agency facts were supplied yet."
CHECKED_WORDS = {"VERIFIED-ORIGINAL": "checked against the original", "UNVERIFIED": "not checked against the original"}
# CON-HOME-2's clock-basis vocabulary: a recorded receipt is dated, a submission proxy is inferred.
BASIS_WORD = {"recorded_receipt": "DATED", "submission_proxy": "INFERRED"}
LABEL = "Private; review required. Overdue marks are arithmetic on our records, not a legal finding."
COMPUTED_LEGEND = ("COMPUTED = date arithmetic from the law package (Gov. Code § 7922.535), not a legal finding. "
                   "UNVERIFIED = dates could not be verified against the law package and register.")
# Only the California package has its citation here; any other package is named by its id.
OTHER_LEGEND = ("COMPUTED = date arithmetic from the law package (%s), not a legal finding. "
                "UNVERIFIED = dates could not be verified against the law package and register.")


def _str_or_none(value):
    return value is None or type(value) is str


def _event_ok(e):
    if type(e) is not dict or type(e.get("type")) is not str:
        return False
    if not all(_str_or_none(e.get(k)) for k in ("date", "summary", "draft_status", "draft_kind")):
        return False
    if not (e.get("source") is None or type(e.get("source")) is dict):
        return False
    dates = e.get("new_dates")
    return dates is None or (type(dates) is list and all(type(d) is str for d in dates))


def _mark_ok(m):
    return (type(m) is dict and all(_str_or_none(m.get(k)) for k in ("kind", "date", "basis"))
            and type(m.get("label")) is str)


def _request_ok(r):
    if type(r) is not dict or not all(_str_or_none(r.get(k)) for k in (
            "agency_key", "agency", "request_id", "ledger_request_id", "stage")):
        return False
    for key in ("clocks", "extension_chain"):
        if not (r.get(key) is None or type(r.get(key)) is dict):
            return False
    if not _str_or_none((r.get("clocks") or {}).get("basis")):
        return False
    dates = (r.get("extension_chain") or {}).get("new_dates")
    if not (dates is None or (type(dates) is list and all(type(d) is str for d in dates))):
        return False
    if not (r.get("issues") is None or type(r.get("issues")) is list):
        return False
    action = r.get("next_action")
    return (type(r.get("events")) is list and all(_event_ok(e) for e in r["events"])
            and type(r.get("overdue_marks")) is list and all(_mark_ok(m) for m in r["overdue_marks"])
            and type(action) is dict and _str_or_none(action.get("owner")) and _str_or_none(action.get("action")))


def _agency_mail_ok(mail):
    if type(mail) is not dict:
        return False
    if mail == {"error": "filing_unavailable"}:
        return True
    if any(type(mail.get(k)) is not int or mail[k] < 0 for k in ("total", "unregistered_sent", "inactive_crosswalks")):
        return False
    for key, fields in (("history", ["date", "agency_id", "agency"]), ("unmatched", ["basis"])):
        if type(mail.get(key)) is not list:
            return False
        for row in mail[key]:
            if (type(row) is not dict or not all(type(row.get(f)) is str for f in [*fields, "item_id"])
                    or not re.fullmatch("[0-9a-f]{64}", row["item_id"])):
                return False
            if key == "unmatched":
                choice = row.get("decision")
                if "received_at" not in row or not _str_or_none(row["received_at"]):
                    return False
                if choice is not None and (type(choice) is not str or not re.fullmatch("[0-9a-f]{64}", choice)):
                    return False
    return True


def _timeline_ok(doc):
    """The fields Screens A and B consume have the expected types; a bad timeline degrades alone."""
    return (type(doc.get("requests")) is list and all(_request_ok(r) for r in doc["requests"])
            and ("agency_mail" not in doc or _agency_mail_ok(doc["agency_mail"])))


# The mail steps (outcomes/mail_views.STEPS) that only wait for the agency. The other steps ask our team for work.
AGENCY_STEPS = ("auto_reply", "submission", "acknowledgement", "sent", "followup")


def _agency_moves(requests):
    """The timeline gives every step a letter sets to the coordinator, "Watch for a reply to the sent letter." too, so
    a request we wrote to and wait on counted as the team's and "Waiting for them" stayed empty (AGE-6489). Every
    console page reads requests through ``load``, so each page and count names the same side. A step for G stays."""
    from .outcomes.mail_views import STEPS
    waits = {STEPS[key] for key in AGENCY_STEPS}
    for r in requests:
        if r["next_action"].get("owner") == "coordinator" and r["next_action"].get("action") in waits:
            r["next_action"] = dict(r["next_action"], owner="agency")


def _campaign(project, source):
    """The project's names and law. None: a copy holds a campaign.json that is refused, so they are not known."""
    try:
        return campaign_config.load(project)
    except ValueError:
        if not getattr(source, "snapshot", False):
            raise
        return None


def load(project, run_id, source=None):
    """Timeline plus the sources Screen A summarises. Each key is {'state','doc'|'code'}."""
    run_dir = cd._check_run(project, run_id)
    timeline = cd._read(run_dir / "outcomes" / "timeline.json", _tl.SCHEMA)
    doc = timeline.get("doc")
    if doc is not None and (doc.get("run_id") != run_id or not _timeline_ok(doc)):
        timeline = {"state": "unavailable", "code": "run_mismatch" if doc.get("run_id") != run_id else "shape_invalid"}
    elif doc is not None:
        _agency_moves(doc["requests"])
    model = cd.load(project, run_id, pages=False)
    return {"run_id": run_id, "timeline": timeline, "links": model["links"], "tiers": model["tiers"],
            "refusals": denial_log.load(project, run_id, source), "retention": load_retention(project),
            "deadlines": computed_dates(project, run_id), "campaign": _campaign(project, source),
            "received": model["received"], "proposals": model["proposals"],
            "aliases": model.get("aliases", {"state": "absent"})}


def load_retention(project):
    """``<project>/agency-retention.csv``: {'state': 'absent'} when missing, else {'state': 'ok', rows, problems}.

    The validator refuses symlinked, non-regular and oversized files as a ``file`` problem. Per-project inputs:
    ``agency-retention.csv`` has the header of ``agency_retention.HEADER``; the pilot's reviewed copy is
    ``data/slo-pilot/agency-retention.csv`` in the repository and is not read here.
    """
    path = Path(project) / RETENTION_FILE
    try:
        os.lstat(path)
    except FileNotFoundError:
        return {"state": "absent"}
    except OSError:
        pass  # present but unreadable: the validator reports it as a file problem
    rows, problems = agency_retention.load(path)
    return {"state": "ok", "rows": rows, "problems": problems}


def computed_dates(project, run_id):
    """Read the same run's register through the cited calculator; never infer verification."""
    try:
        register = followup_clock.read_register(project, run_id)
        package = law.load_package("us-ca")
        digest = hashlib.sha256(law.package_path("us-ca").read_bytes()).hexdigest()
        rows = deadline_calc.deadlines(register, package, digest)
        return {(r["agency_key"], r["request_id"]): r for r in rows}
    except (OSError, ValueError, KeyError, TypeError, AttributeError, StopIteration, OverflowError):
        return {}


def computed_clock(model, row, name, value):
    calculated = model.get("deadlines", {}).get((row.get("agency_key"), row.get("request_id")), {})
    entry = calculated.get(name, {})
    basis = entry.get("label", "UNVERIFIED") if entry.get("date") == value else "UNVERIFIED"
    source = ("Gov. Code § 7922.535 via law package " + entry["package"].rsplit(" ", 1)[-1][:12]
              if entry.get("package") else "Gov. Code § 7922.535; law package unavailable")
    received = calculated.get("received", {})
    own = (row.get("clocks") or {}).get("basis")  # no calculator row: keep how the register's own clock was started
    start = ("from recorded receipt" if received.get("note") == "recorded receipt" or (not received and own == "recorded_receipt") else
             "from send date; receipt not recorded" if received.get("date") or (not received and own == "submission_proxy")
             else "receipt/send date not recorded")
    return basis, source, start


def sources(model):
    keys = ("timeline", "links", "tiers", "received") + (("aliases",) if model["aliases"]["state"] != "absent" else ())
    return {k: ({"state": "ok"} if model[k]["state"] == "ok" else dict(model[k])) for k in keys}


def _requests(model):
    return (model["timeline"].get("doc") or {}).get("requests", [])


def _day(value):
    return _tl._day(value)


def _tier1(model, row):
    for req in (model["tiers"].get("doc") or {}).get("requests", []):
        if req.get("agency_key") == row.get("agency_key") and req.get("request_id") in (
                row.get("request_id"), row.get("ledger_request_id")):
            return req["logs_and_audits"]["line"]
    return "not available"


# item_tiers.logs_audits states, in words G uses.
LOGS_STATE_WORDS = {"produced": "received", "open": "not all received", "not rated": "not checked yet",
                    "not asked": "not asked for"}


def _logs_words(line):
    """'logs: open; audits: not asked' -> 'Logs not all received; audits not asked for'. Both the same -> one phrase.
    A line in another shape is shown as it is rather than guessed at."""
    m = re.fullmatch(r"logs: ([a-z ]+); audits: ([a-z ]+)", line or "")
    if not m or not set(m.groups()) <= set(LOGS_STATE_WORDS):
        return line
    logs, audits = (LOGS_STATE_WORDS[s] for s in m.groups())
    if logs == audits:
        return "Both " + logs
    return "Logs %s; audits %s" % (logs, audits)


def _live(row):
    return [e for e in row["events"] if not e.get("superseded")]


def _last_contact(row, today):
    days = [_day(e.get("date")) for e in _live(row)
            if (e.get("source") or {}).get("kind") in CONTACT_SOURCES and e.get("type") not in NOT_CONTACT]
    days = [d for d in days if d and d <= today]
    return (today - max(days)).days if days else None


def _promised(row):
    dates = sorted({d for e in _live(row) if e["type"] == "promised date" for d in e.get("new_dates") or [] if d})
    return dates[-1] if dates else None


def _sent(row):
    """The day the request itself was first sent, from the timeline's 'sent' events; None when none is dated."""
    days = [_day(e.get("date")) for e in _live(row) if e["type"] == "sent"]
    days = [d for d in days if d]
    return min(days) if days else None


def _received(model, row):
    """Received items for this request, agencies matched through the alias map; None when the list is unavailable."""
    if model.get("received", {}).get("state") != "ok":
        return None
    from .outcomes.mail_views import identity
    return sum(1 for i in cd._items(model) if (i.get("filing") or {}).get("kind") != "sent"
               for office, ref in [identity(i)] if cd._key(model, office) == row.get("agency_key")
               and ref is not None and ref in (row.get("request_id"), row.get("ledger_request_id")))


def office_names(requests):
    """{agency key: the name its first named request on the list gives}, display only.

    AGE-3184 census 12-17: the request list names one office two ways (request 1 "City of Grover Beach / Grover
    Beach Police Department", request 2 "Grover Beach"), so the Agencies list said "Open City of Grover Beach / ..."
    and "Open Grover Beach" for the same office, and What happened, Drafts and Questions said "Grover Beach" while
    Home said the long name. Every page now names an office as its agency page heading (render_agency) and Home
    already do: by its first named request on the list. Checks that read each request's own name are unchanged."""
    names = {}
    for r in requests:
        if isinstance(r.get("agency_key"), str) and isinstance(r.get("agency"), str) and r["agency"].strip():
            names.setdefault(r["agency_key"], r["agency"])
    return names


def board_rows(model, today):
    rows = []
    names = office_names(_requests(model))
    for r in _requests(model):
        owner = r["next_action"].get("owner")
        rows.append({
            "agency_key": r.get("agency_key"),
            "agency": names.get(r.get("agency_key")) or r.get("agency") or r.get("agency_key"),
            "request_id": r.get("request_id"), "tier1": _tier1(model, r), "stage": r.get("stage"),
            "ledger_request_id": r.get("ledger_request_id"), "received": _received(model, r),
            "last_contact_days": _last_contact(r, today), "due": (r.get("clocks") or {}).get("due"),
            "basis": (r.get("clocks") or {}).get("basis"), "promised": _promised(r),
            "answered": (r.get("clocks") or {}).get("state") == "determined",  # so its answer date is not ahead
            "overdue": [m["label"] for m in r["overdue_marks"] if m.get("kind") != "unknown"],
            "late_kinds": [m.get("kind") for m in r["overdue_marks"] if m.get("kind") != "unknown"],
            "late_since": min((d for d in (_day(m.get("date")) for m in r["overdue_marks"] if m.get("kind") != "unknown")
                               if d and d <= today), default=None),
            "clock_unknown": any(m.get("kind") == "unknown" for m in r["overdue_marks"]),
            "next_action": r["next_action"].get("action"), "owner": owner, "closed": bool(r.get("closed")),
            "sent": _sent(r)})
    # needs action first: overdue, then ball in our court, then waiting on agency, then closed
    rows.sort(key=lambda x: (x["closed"], not x["overdue"], x["owner"] not in OURS, x["agency_key"] or "",
                             x["request_id"] or ""))
    return rows


def keep(row, which):
    if which == "overdue":
        return bool(row["overdue"]) and not row["closed"]
    if which == "waiting":
        return row["owner"] == "agency" and not row["closed"]
    if which == "ours":
        return row["owner"] in OURS and not row["closed"]
    if which == "closed":
        return row["closed"]
    return True


def links_expiring(model, today):
    out = 0
    for link in (model["links"].get("doc") or {}).get("links", []):
        try:
            _, days = _rl.status(link, datetime(today.year, today.month, today.day, tzinfo=timezone.utc),
                                 warn_days=EXPIRING_DAYS)
        except (ValueError, KeyError, TypeError):
            continue
        if days is not None and 0 <= days <= EXPIRING_DAYS:
            out += 1
    return out


def counters(model, rows, today):
    return {"requests": len(rows), "overdue": sum(1 for r in rows if r["overdue"] and not r["closed"]),
            "links_expiring_14d": links_expiring(model, today) if model["links"]["state"] == "ok" else None}


# ---- Screen B -----------------------------------------------------------------------------------------

def agency_view(model, agency):
    """Requests of one agency with clocks, stage ladder, marks, next action and events oldest first."""
    out = []
    for r in _requests(model):
        if r.get("agency_key") != agency:
            continue
        clocks = r.get("clocks") or {}
        live = _live(r)
        promised = sorted({d for e in live if e["type"] == "promised date" for d in e.get("new_dates") or [] if d})
        asks = []
        for req in (model["tiers"].get("doc") or {}).get("requests", []):
            if req.get("agency_key") == agency and req.get("request_id") in (r.get("request_id"), r.get("ledger_request_id")):
                asks = [{k: a.get(k) for k in ("ask_id", "tier", "tier_name", "state", "text")} for a in req["asks"]]
        out.append({"request_id": r.get("request_id"), "agency": r.get("agency") or agency, "stage": r.get("stage"),
                    "closed": bool(r.get("closed")), "clocks": clocks, "promised": promised,
                    "extension_chain": r.get("extension_chain") or {}, "overdue_marks": r["overdue_marks"],
                    "next_action": r["next_action"], "events": r["events"], "asks": asks,
                    "ledger_request_id": r.get("ledger_request_id"), "sent": _sent(r),
                    "issues": r.get("issues") or []})
    return out


def request_numbers(views):
    """{request reference: its number on the agency page}, for both the tracker and ledger references."""
    numbers = {}
    for number, v in enumerate(views, 1):
        for key in (v["request_id"], v.get("ledger_request_id")):
            if key:
                numbers.setdefault(key, number)
    return numbers


def agencies(model):
    return sorted({r.get("agency_key") for r in _requests(model) if isinstance(r.get("agency_key"), str)})


# ---- rendering ---------------------------------------------------------------------------------------

def _campaign_note(model):
    c = model.get("campaign")
    if c is None and "campaign" in model:
        return ["<p>%s</p>" % esc("The campaign settings could not be read, so the campaign's name and law are not known.")]
    if c is None or c.campaign_id is None:
        return []
    note = "Campaign: %s (%s)." % (c.display_name, c.campaign_id)
    if c.records_mailbox_label:
        note += " Records mailbox: %s." % c.records_mailbox_label
    return ["<p>%s</p>" % esc(note)]


def _legend(model):
    c = model.get("campaign")
    if c is None or c.law_package == campaign_config.DEFAULT_LAW_PACKAGE:
        return COMPUTED_LEGEND
    return OTHER_LEGEND % c.law_package


# AGE-3184 census 12-16 (main f50439c9): "About this data" on Agencies, an agency's page, Calendar and What happened
# opened with "Run run_..., Private; review required. Overdue marks are arithmetic ..." and the code legend "COMPUTED =
# ... UNVERIFIED = ...", codes those pages show only inside Technical details. The box now says the limit in Home's
# words; the run, the legend and any raw marks stay for checking, folded under Technical details.
DATES_NOTE = ("Due dates and days past due come from our records and the public records law. They are not a legal "
              "finding. Nothing is sent or published from this page.")


def about_dates(model, plain="", tech=""):
    """The "About this data" box of a page that shows due dates. plain: more trusted HTML for G (escaped); tech:
    trusted HTML kept for checking, after the run and the code legend."""
    return console_layout.run_details("<p>%s</p>%s%s" % (esc(DATES_NOTE), plain, _tech("Technical details", (
        "<p>Run %s. %s</p>%s" % (esc(model["run_id"]), esc(_legend(model)), tech)))))


def _missing_notes(model):
    """Plain names of the sources that could not be loaded, and their detailed notes for the details box."""
    missing = {k: s for k, s in sources(model).items() if s["state"] != "ok"}
    notes = [console_layout.unavailable_note(*console_layout.plain([k]), s.get("code")) for k, s in missing.items()]
    return console_layout.plain(missing), notes


def _documents_href(agency):
    """Screen C accepts only plain ids; tracker keys with spaces or slashes link to its all-agencies page."""
    if type(agency) is str and cd.AGENCY.fullmatch(agency):
        return "/documents?agency=" + urllib.parse.quote(agency, safe="")
    return "/documents"


def _received_cell(r):
    if r["received"] is None:
        return "Not known"
    if not r["received"]:
        return "None yet"
    return '<a href="%s">%d %s</a>' % (esc(_documents_href(r["agency_key"])), r["received"],
                                       "file" if r["received"] == 1 else "files")


def _ago(days):
    return "No contact yet" if days is None else ("Today" if days == 0 else "%d days ago" % days)


def _count(n, one, many):
    return "%d %s" % (n, one if n == 1 else many)


# Plain words for the timeline's stage and next-action vocabulary (outcomes/timeline.py).
STAGE_WORDS = {"not_started": "Not sent yet", "drafted": "Request written", "sent": "Request sent",
               "acknowledged": "They confirmed it", "extended": "They took more time", "determined": "They answered",
               "produced": "Records arrived", "denied": "They refused", "no_records": "They have no records",
               "analysed": "Records checked", "follow_up_drafted": "Follow-up written",
               "follow_up_sent": "Follow-up sent"}
STEP_WORDS = {"nothing: recorded closed": "Nothing to do. This request is closed.",
              "nothing: recorded complete": "Nothing to do. This request is done.",
              "resolve missing or conflicting scope, identity or dates": "The team checks the request, agency and dates.",
              "draft a cited follow-up for review": "The team writes a follow-up for you to review.",
              "establish the clock for this request": "The team works out when the answer is due.",
              "wait for the agency; the determination period is running": "Wait for their answer."}
DUE_BASIS = {"recorded_receipt": "counted from the day they got it",
             "submission_proxy": "estimated from the request date on our list"}
# AGE-3184 census 12-16 + #2520 review: an estimate is counted from the request date on our list (the register's
# submitted date, outcomes/register.deadline), never from a sent event, so it never claims "the day we sent it": rows
# with no dated send said so, and a dated send on another day would name the wrong start.
_REVIEW = re.compile(r"approve, edit or reject the pending (\S+) draft")


def plain_step(action, owner):
    """One short sentence for a timeline next action; free text the timeline copied from a tracker is not shown."""
    from .console_home import PLAIN_KINDS
    from .outcomes.mail_views import STEPS
    if action in STEPS.values():
        return action
    review = _REVIEW.fullmatch(action or "")
    if review:
        kind = PLAIN_KINDS.get(review.group(1))
        return "Review the draft: %s." % kind if kind else "Review the draft."
    if (action or "").startswith("send the approved "):
        return "Send the approved letter from your own email."
    if action in STEP_WORDS:
        return STEP_WORDS[action]
    if owner == "coordinator":
        return "The team records the agency's reply."
    return "Open the agency to see the next step."


def _due(row):
    day = _day(row["due"])
    if day is None:
        return "Not known"
    return "%s (%s)" % (console_layout.day(day), DUE_BASIS.get(row["basis"], "start date not known"))


def _late_days(row, today):
    """Days past due as Home counts them (from the earliest passed day), or None when not past due, undated,
    passed today, or no today is given (AGE-3184)."""
    since = row.get("late_since")
    days = (today - since).days if row.get("overdue") and since and today else 0
    return days if days > 0 else None


def _status(row, today=None):
    if row["closed"]:
        return "Closed"
    if row["overdue"]:
        days = _late_days(row, today)
        # AGE-3184 census 12-16: seven rows each read "Past due" while Home's cards said 128, 104, 61 and 29 days.
        return '<strong class="overdue">%s</strong>' % (
            "%d day%s past due" % (days, "" if days == 1 else "s") if days else "Past due")
    if row["owner"] == "G":
        return "Waiting for you"
    if row["owner"] == "coordinator":
        return "Waiting for the team"
    if row["answered"]:  # they answered once and we wrote again: the old answer date says nothing about this reply
        return "Waiting for them"
    if row["clock_unknown"]:
        return "Due date not known"
    day = _day(row["due"])
    return "Due " + esc(console_layout.day(day)) if day else "Waiting for them"


def _agency_href(row):
    return "/agency?agency=" + urllib.parse.quote(row["agency_key"] or "", safe="")


def _name(row):
    """The agency's display name without a tracker prefix."""
    name = (row["agency"] or "").strip()
    if name.casefold().startswith("tracker:"):
        name = name.split(":", 1)[1].strip()
    return name or row["agency_key"] or "Unnamed agency"


def _unsent(row):
    """True only when nothing says the request went out: no send event, no due date and no past-due mark. A request
    the timeline still has as not started or written can carry a due date or a past-due mark from the tracker; it
    was sent, so it must never read "Not sent yet" (live census 12-15: "Not sent yet · Past due", which invites
    sending it again). Reads a board row ("due", "overdue") or an agency view ("clocks", "overdue_marks")."""
    late = row.get("overdue") or [m for m in row.get("overdue_marks") or [] if m.get("kind") != "unknown"]
    due = row.get("due") or (row.get("clocks") or {}).get("due")
    return row.get("stage") in ("not_started", "drafted") and not row.get("sent") and not late and not due


def _stage_words(row):
    """Where the request stands, in words. "Not sent yet" only when nothing says it went out (see _unsent). A sent
    request whose clock starts at the request date on our list (basis submission_proxy) reads "Request sent": its
    days past due and answer date are counted from that date (AGE-3184 census of main b39fa6f1: "Sent, date not
    known" beside "130 days past due"). Reads a board row ("basis") or an agency view ("clocks")."""
    if row.get("stage") == "not_started" and not _unsent(row):
        basis = row.get("basis") or (row.get("clocks") or {}).get("basis")
        return STAGE_WORDS["sent"] if basis == "submission_proxy" else "Sent, date not known"
    return STAGE_WORDS.get(row.get("stage"), "Not known")


def _sent_words(row):
    """The request named by the day it was sent, never by its reference code."""
    if row.get("sent"):
        return "Sent " + console_layout.day(row["sent"])
    return "Not sent yet" if _unsent(row) else "Sent date not known"


def _reference_box(*references):
    """The request's reference codes, kept for checking in a collapsed box the copy check skips."""
    refs = [r for r in dict.fromkeys(references) if r]
    return _tech("Technical details", "<p>Request reference %s</p>" % esc(" / ".join(refs))) if refs else ""


def _board_item(row, number=None, today=None):
    """number: the request's number on its agency's page, when the agency has more than one request (AGE-3184
    census 12-15 22:00: two rows both read "Morro Bay Police Department · Waiting for the team", with nothing to
    tell them apart; the agency page names them "request 1" and "request 2")."""
    fields = [("Where it stands", esc(_stage_words(row))),
              ("Next step", esc(plain_step(row["next_action"], row["owner"]))),
              ("Answer due", esc(_due(row)))]
    if row["promised"]:
        day = _day(row["promised"])
        fields.append(("They promised", esc(console_layout.day(day) if day else row["promised"])))
    fields += [("Last contact", esc(_ago(row["last_contact_days"]))), ("Records received", _received_cell(row))]
    # AGE-3184 live census 12-15: 15 of 18 rows said "Logs and audits: Not known" and 3 said "logs: not asked; audits:
    # not asked". Not known is left out (it is not a "none"); a known state reads in words.
    if row["tier1"] != "not available":
        fields.append(("Logs and audits", esc(_logs_words(row["tier1"]))))
    sent = _sent_words(row)
    # AGE-3184 live census 12-15: 17 of 18 rows on the Agencies list began "Sent date not known · ". Said on every
    # row it tells G nothing, so the list line leaves it out; "Sent Aug 24" and "Not sent yet" stay. The row's own
    # box (Where it stands) and the agency page still say what is known about the sending.
    shown = "" if sent == "Sent date not known" else esc(sent) + " · "
    return ('<details><summary>%s<span>%s%s</span></summary><section aria-label="%s, request %s">'
            '<dl>%s</dl><p><a href="%s">Open %s</a></p>%s</section></details>' % (
                esc(_name(row)) + (" · request %d" % number if number else ""), shown, _status(row, today),
                esc(_name(row)), esc(sent[0].lower() + sent[1:]),
                "".join("<dt>%s</dt><dd>%s</dd>" % (label, value) for label, value in fields),
                esc(_agency_href(row)), esc(_name(row)), _reference_box(row.get("request_id"), row.get("ledger_request_id"))))


def _late_text(row):
    """Say which date passed. A missed promise after an answer must not read as 'has not answered'.
    The request is named by the day it was sent; its reference code stays in the technical box."""
    kinds = row.get("late_kinds") or ()
    if "statutory_date_passed" in kinds:
        text = "%s has not answered in time." % _name(row)
    elif "promised_date_passed" in kinds:
        text = "The date %s gave has passed." % _name(row)
    else:
        text = "A date we recorded for %s has passed." % _name(row)
    if row.get("sent"):
        text += " You sent the request on %s." % console_layout.day(row["sent"])
    return text


def _board_task(rows, today=None):
    """The one thing to do on this page: open the agency that needs attention first. Among past-due requests that is
    the one whose date passed first (AGE-3184 census 12-16: the box opened Atascadero, 104 days past due, because
    its name sorts first, while Home's Agencies past due led with the Highway Patrol at 128 days). A row with no
    readable passed date comes after the dated ones; a tie keeps the list's order. The heading says how many days,
    counted as Home counts them (from the earliest passed day); with no readable day, or no today, just "Past due"."""
    open_rows = [r for r in rows if not r["closed"]]
    if not rows:
        return '<section class="task"><h2>Nothing yet</h2><p>No requests are recorded.</p></section>'
    if not open_rows:
        return '<section class="task"><h2>All done</h2><p>Every request is closed.</p></section>'
    late = [r for r in open_rows if r["overdue"]]
    first = min(late, key=lambda r: (r.get("late_since") is None, r.get("late_since") or date.max), default=None)
    top = first or next((r for r in open_rows if r["owner"] == "G"), None) or open_rows[0]
    if top["overdue"]:
        days = _late_days(top, today)
        label = "%d day%s past due" % (days, "" if days == 1 else "s") if days else "Past due"
        text = _late_text(top)
    elif top["owner"] in OURS:
        label = "Next for you" if top["owner"] == "G" else "Next for the team"
        text = "%s: %s" % (_name(top), plain_step(top["next_action"], top["owner"]))
    else:
        waiting = sum(1 for r in open_rows if r["owner"] == "agency")
        return ('<section class="task"><h2>Nothing needs you</h2><p>%s for an answer.</p></section>'
                % esc(_count(waiting, "request waits", "requests wait")))
    return '<section class="task"><h2>%s</h2><p>%s</p><a class="task-primary" href="%s">Open %s</a></section>' % (
        esc(label), esc(text), esc(_agency_href(top)), esc(_name(top)))


ROWS_STYLE = """
.requests>details>summary{display:grid;grid-template-columns:1fr auto;align-items:center;gap:.12rem .65rem;
    padding:.85rem 0;list-style:none}
.requests>details>summary::-webkit-details-marker{display:none}
.requests>details>summary::after{content:"+";grid-column:2;grid-row:1/3;font-size:1.4rem;line-height:1}
.requests>details[open]>summary::after{content:"−"}
.requests summary span{grid-column:1;font-size:.92rem;font-weight:500;color:var(--muted)}
.requests summary .overdue{font-weight:650}
.requests>details>section{padding:0 0 1rem}
"""
BOARD_STYLE = ROWS_STYLE + """
.board-filters{display:flex;flex-wrap:wrap;gap:.35rem;margin:1rem 0}
.board-filters a,.board-filters strong{display:inline-flex;align-items:center;min-height:44px;padding:.35rem .8rem;
    border:1px solid var(--line);border-radius:999px;margin:0;font-weight:600;text-decoration:none}
.board-filters strong{background:var(--ink);color:var(--cream)}
.counts{font-weight:650}
.requests dl{display:grid;grid-template-columns:minmax(0,9rem) minmax(0,1fr);gap:.25rem .75rem;margin:0 0 .5rem}
.requests dt{color:var(--muted)}.requests dd{margin:0}
"""


def render_board(model, today, which="all"):
    out = [console_layout.start("Agencies", "Agencies", task=True, page_style=BOARD_STYLE), "<h1>Agencies</h1>",
           '<p class="purpose">See which offices owe you records, and open the one that needs you.</p>']
    missing, notes = _missing_notes(model)
    if model["timeline"]["state"] != "ok":
        out.append('<p class="diag" role="status">We could not load the request list, so no requests are shown.</p>')
    else:
        rows = board_rows(model, today)
        c = counters(model, rows, today)
        out.append(_board_task(rows, today))
        links = c["links_expiring_14d"]
        counts = [_count(c["requests"], "request", "requests"), "%d past due" % c["overdue"]]
        # AGE-3184 census 12-16: this line said "1 draft to review" while Home said "2 drafts to review". It counted
        # drafts in the records run's timeline (as of the last records update), not the approval list Home and
        # Approve read now. Drafts are counted once, where G approves them; this page is about what offices owe.
        if links is None:
            counts.append("download links not known")
        elif links:
            counts.append(_count(links, "download link ends", "download links end") + " within %d days" % EXPIRING_DAYS)
        out.append('<p class="counts" role="status">%s</p>' % esc(" · ".join(counts)))
        if missing:
            out.append('<p class="diag" role="status">We could not load %s, so some numbers show as not known.</p>'
                       % esc(", ".join(missing)))
        out.append('<nav class="board-filters" aria-label="Show">%s</nav>' % " ".join(
            ('<strong aria-current="page">%s</strong>' % esc(t)) if k == which else
            '<a href="/board?filter=%s">%s</a>' % (k, esc(t)) for k, t in FILTERS.items()))
        shown = [r for r in rows if keep(r, which)]
        # AGE-3184 census 12-16: past-due rows came in name order (104, 128, 29, 128 ... days) while the box and
        # Home's Agencies past due lead with the longest. Open past-due rows go longest first, by the box's own rule
        # (earliest passed day; undated after dated; a tie keeps the list's order); every other row keeps its place.
        late = [r for r in shown if r["overdue"] and not r["closed"]]
        late.sort(key=lambda r: (r.get("late_since") is None, r.get("late_since") or date.max))
        late_ids = {id(r) for r in late}
        if late:
            at = next(i for i, r in enumerate(shown) if id(r) in late_ids)
            rest = [r for r in shown if id(r) not in late_ids]
            shown = rest[:at] + late + rest[at:]
        if not shown:
            out.append("<p>No requests to show here.</p>")
        else:
            from .console_calendar import _request_numbers  # imported here: console_calendar imports this module
            numbers = _request_numbers(model)
            out.append('<section class="task-list requests"><h2>Requests</h2>')
            out.extend(_board_item(r, numbers.get((r["agency_key"], r["request_id"]))
                                   or numbers.get((r["agency_key"], r["ledger_request_id"])), today) for r in shown)
            out.append("</section>")
    out.append(about_dates(model, "".join(_campaign_note(model)) + "".join("<p>%s</p>" % esc(note) for note in notes)))
    return "\n".join(out + ["</main></body></html>"]) + "\n"


AGENCY_STYLE = """
.agency-links{display:flex;flex-wrap:wrap;column-gap:1.2rem}
.agency-links a{display:inline-flex;align-items:center;font-weight:600}
""" + ROWS_STYLE + """
.requests section details{border-block-start:1px solid var(--line);font-size:.93rem}
.requests section details[open]{padding-bottom:.75rem}
.requests .events{padding:0;list-style:none}
.events li{border-left:3px solid var(--mint);padding-left:.85rem;margin:.85rem 0}
.events li span{display:block}
.requests h3{font-size:1rem;margin:1rem 0 .35rem}
.requests ol,.requests ul{padding-left:1.3rem}
.requests table{font-size:.9rem}
.requests .muted{font-size:.9rem}
.agency-records button{background:var(--paper);color:var(--ink);border:1px solid var(--line)}
.agency-records button:hover{background:var(--mint)}
"""


def agency_title(name, agency):
    """Keep raw tracker keys and digests out of the page heading."""
    name = (name or "").strip()
    if name.casefold().startswith("tracker:"):
        name = name.split(":", 1)[1].strip()
    if (not name or re.search(r"\b[0-9a-fA-F]{12,}\b", name)
            or (name == agency and cd.AGENCY.fullmatch(name))):
        return "Agency requests"
    return name


def _in_drafts(source, rows, send_config):
    """This office's approved letters Home names under "Check your Drafts folder": Home's own reader
    (console_home.in_drafts_model, over this office's rows), so the two pages never disagree. None when the console
    can send (Home's send cards cover those). Unreadable copies or results give none, so the page keeps its "check
    first" words and never claims a letter waits."""
    from . import console_calendar, console_home
    from .admin_panel import DRAFT_ID
    state = console_home.in_drafts_model(
        {"queue": {"state": "ok", "rows": rows}, "sends": console_calendar.sends_model(source, send_config)}, source)
    if state["state"] != "ok":
        return []
    return [r["id"] for r in state["rows"] if DRAFT_ID.fullmatch(r["id"])]


def _agency_draft(project, source, model, agency, send_config=None):
    """Return one eligible draft, a history destination, or None for an unreadable queue."""
    from . import console_home, console_oversight, console_page_approve
    from .admin_panel import DRAFT_ID

    try:
        state = console_oversight._load_queue(project, source)
        if state["state"] != "ok":
            return None
        queue = state["rows"]
        offices = state.get("mail_offices", {})
        if not isinstance(offices, dict):
            return None
        rows, filed = [], []
        for row in queue:
            # Shared requests can have a resolved office different from the
            # filing agency. An explicitly unconfirmed office matches neither.
            key, _ = offices.get(row["id"], (row["agency_id"], None))
            if key == agency:
                rows.append(row)
            if row["agency_id"] == agency:
                filed.append(row)
        today = datetime.now(ZoneInfo("America/Los_Angeles")).date()
        pending = console_page_approve.pending(
            rows, dict(model, mail_offices=offices, ready_mail=state.get("ready_mail", ())), today)
        if not pending:
            # Draft history filters by the filing agency and rejects a filter
            # absent from the queue. Link to the filtered list only when it
            # shows exactly this office's drafts; otherwise show them all.
            if rows and [r["id"] for r in rows] == [r["id"] for r in filed]:
                found = {"history": "/drafts?" + urllib.parse.urlencode({"agency": agency})}
            else:
                found = {"history": "/drafts"}
            letters = _in_drafts(source, rows, send_config)
            if letters:
                found["in_drafts"] = letters
            return found
        row = pending[0]
        # Approve resolves an id across the whole queue. Never deep-link an
        # ambiguous id, even if only one of its entries is for this agency.
        if not DRAFT_ID.fullmatch(row["id"]) or sum(r["id"] == row["id"] for r in queue) != 1:
            return None
        # AGE-3184 census of main 12-18 (throwaway copy, GET only): the agency box read "Next for you / Letter /
        # Review draft", a bare kind name over the button. pending() lists only drafts ready for G (held ones are
        # not in it), so the box says so in a sentence, and the button uses Home's words for the same letter.
        kind = console_home.PLAIN_KINDS.get(row["kind"])
        description = ("A letter is ready for you to approve." if row["kind"] == "correspondence-draft" else
                       "A draft is ready for you to approve: %s." % kind if kind else
                       "A draft is ready for you to approve.")
        return {"id": row["id"], "request": row["request_id"], "description": description}
    except console_page_approve.ERRORS:
        return None


def _agency_next(model, views):
    draft = model.get("agency_draft")
    link = ""
    if draft and "id" in draft:
        label = "Next for you"
        matches = [n for n, view in enumerate(views, 1)
                   if draft.get("request") and draft["request"] in (view["request_id"], view["ledger_request_id"])]
        if len(views) > 1 and len(matches) == 1:
            label += " · Request %d" % matches[0]
        action = draft["description"]
        link = '<a class="task-primary" href="/approve?id=%s">Review and approve</a>' % esc(draft["id"])
    elif draft is None:
        label, action = "Draft status unavailable", "We could not check the drafts. Open Approve before you act."
        link = '<a class="task-primary" href="/approve">Open Approve</a>'
    elif draft.get("in_drafts"):
        # AGE-3184 census 12-17 and 12-18 (throwaway copy, GET only): Cal Poly's page said "A draft appears in the
        # timeline. Check its latest status first." while Home said "1 approved letter may still be in your Drafts
        # folder. If it is, send it from your email." and named Cal Poly. The box uses Home's words.
        letters = draft["in_drafts"]
        label = "Next for you"
        action = ("An approved letter may still be in your Drafts folder. If it is, send it from your email."
                  if len(letters) == 1 else
                  "%d approved letters may still be in your Drafts folder. Send any that are still there from your "
                  "email." % len(letters))
        link = '<a class="task-primary" href="/review?id=%s">%s</a>' % (
            esc(letters[0]), "Open the letter" if len(letters) == 1 else "Open the first letter")
    elif any(v["next_action"].get("owner") == "G" for v in views):
        # A timeline may predate a decision, an edit, or a delivery. Never turn
        # an old instruction into a second approval or a prompt to send again.
        # AGE-3184 census of main 12-18 (throwaway copy, GET only): this read "A draft appears in the timeline. Check
        # its latest status first." on the Sheriff's page, whose request still said "Review the draft" for a reply
        # nothing offers to approve. Plain words: what is true now, and what to check before acting.
        label, action = "Next for you", ("Nothing to approve now. The request below may show an older step, so check "
                                         "the draft history first.")
        link = '<a class="task-primary" href="%s">Check draft history</a>' % esc(draft.get("history", "/drafts"))
    else:
        active = [v["next_action"] for v in views if not v["closed"]]
        team = next((a for a in active if a.get("owner") == "coordinator"), None)
        if team:
            # AGE-3184 census 12-16: the box read "Next for the coordinator / Prepare a follow-up with sources for
            # review." while the Agencies list says "Waiting for the team" and "The team writes a follow-up for you to
            # review." for the same request. One name for the team and the same step words as the Agencies list.
            label = "Next for the team"
            action = plain_step(team.get("action"), "coordinator")
        elif any(a.get("owner") == "agency" for a in active):
            label, action = "Waiting for the agency", "Check the deadlines below while you wait for a reply."
        elif not active:
            label, action = "Requests closed", "No open requests for this agency."
        else:
            label, action = "Next step", "Check the request details for any outstanding work."
    return '<section class="task"><h2>%s</h2><p>%s</p>%s</section>' % (esc(label), esc(action), link)


def _request_summary(view, number, today=None, only=False):
    """A request's one-line title. only: the agency has this one request, so the title is where it stands without
    "Request 1" (AGE-3184 census of main 12-17: the Highway Patrol's page listed "Requests / Open a request ... /
    Request 1 · Sent, date not known" for its only request; the Agencies list and Documents name no number then)."""
    stage = view["stage"]
    due = _day(view["clocks"].get("due"))
    passed = [m for m in view["overdue_marks"] if m.get("kind") and m["kind"] != "unknown"]
    if view["closed"]:
        status = "Closed"
    elif passed:
        # AGE-3184 census 12-16: the Agencies list and Home said "129 days past due" for the Highway Patrol; its own
        # page said "Past due on our records". The days are counted as there (_late_days, from the earliest passed
        # day); with no readable day, or no today, just "Past due". The page's legal note stays where it is.
        since = min((d for d in (_day(m.get("date")) for m in passed) if d and today and d <= today), default=None)
        days = _late_days({"overdue": True, "late_since": since}, today)
        status = '<strong class="overdue">%s</strong>' % (
            "%d day%s past due" % (days, "" if days == 1 else "s") if days else "Past due")
    elif view["clocks"].get("state") == "determined":
        status = "They answered"
    elif view["overdue_marks"] or due is None or view["clocks"].get("state") == "unknown":
        status = "Due date unknown"
    else:
        status = "Estimated due date " + esc(console_layout.day(due))
    title = "Request %d" % number
    if stage in STAGE_WORDS:
        title = _stage_words(view) if only else title + " · " + _stage_words(view)
    elif only:
        title = "The request"
    return '<summary>%s<span>%s</span></summary>' % (esc(title), status)


# Plain words for the timeline's event types (outcomes/timeline.py EVENT_TYPES) and draft states.
EVENT_WORDS = {"sent": "Request sent", "acknowledged": "They confirmed they got it",
               "extension notice": "They said they need more time", "promised date": "They gave a date to reply by",
               "determination": "They answered", "production": "Records arrived", "denial": "They refused",
               "no records": "They said they have no records", "fee estimate": "They asked for a fee",
               "our follow-up sent": "Follow-up sent", "call": "Phone call", "portal check": "Portal checked",
               "closed": "Closed", "received": "Something arrived from them", "draft": "Draft",
               "hand note": "Note", "clarification requested": "They asked us to clarify"}
DRAFT_STATES = {"pending": "not decided at the last update", "approved": "approved", "rejected": "turned down",
                # AGE-3184 census of main 12-16: a sent draft's row is dated the day it was written, so "Draft sent"
                # on Dec 12 sat two days before "We sent the request" on Dec 14. The row says what that day was.
                "sent": "written, then sent"}
MARK_WORDS = {"statutory_date_passed": "The legal deadline passed on %s.",
              "promised_date_passed": "The date they promised, %s, has passed."}


def mark_words(m):
    """One passed date in words. A legal deadline counted from the request date on our list (no recorded receipt) is
    an estimate and says so, in the Agencies list's and Home's words (AGE-3184 census of main af90c9b8: the agency page
    and What happened said "The legal deadline passed on Aug 10, 2026." where Home said "Past due since Aug 10
    (estimated from the request date on our list)")."""
    line = MARK_WORDS.get(m.get("kind"), "A deadline passed on %s.") % _date(m.get("date"))
    if m.get("kind") == "statutory_date_passed" and m.get("basis") == "submission_proxy":
        line = line[:-1] + " (%s)." % DUE_BASIS["submission_proxy"]
    return line


def _date(value):
    day = _day(value)
    return console_layout.day(day) if day else "date not known"


def _mail_words(e):
    """A filed email's plain words, without the request's reference number. AGE-3184 census 12-16: What happened and
    the agency page read "They acknowledged receipt for 26-325", "We sent the request for P003160-121526" and "Separate
    portal entry 26-326 duplicates request 26-325." under a row that already names the agency and request; the
    reference stays in the request's Technical details. The line reporting a second portal entry keeps that entry's
    own number (the one thing G may need to ask the office about it); the line saying the portal closed it does not
    repeat it. Same checks as mail_views.summary: None for an unknown kind."""
    from .outcomes import mail_routing
    from .outcomes.mail_views import WORDS, summary

    if summary(e) is None:
        return None
    kind, ref, duplicate = e["mail_kind"], e.get("reference"), e.get("duplicate")
    if (isinstance(ref, str) and mail_routing.NUMBER.fullmatch(ref)
            and isinstance(duplicate, str) and mail_routing.REF.fullmatch(duplicate)):
        if kind == "duplicate_closed":
            return "The portal closed a second entry for this request."
        return "A second portal entry, number %s, repeats this request." % duplicate
    return WORDS[kind]


def event_words(e):
    """What happened, in plain words (not escaped). Free text is shown only when a person wrote it."""
    from .console_home import PLAIN_KINDS
    what = _mail_words(e) or EVENT_WORDS.get(e["type"], "Event")
    source = e.get("source") or {}
    if e["type"] == "draft":
        kind = PLAIN_KINDS.get(e.get("draft_kind"))
        # AGE-3184 live census 12-15: "Draft: Letter, rejected". What happened to the draft comes first, in the
        # console's words ("turned down", as on a letter's page), then its kind; "Draft" stays, so an action kind such
        # as "Reply to an extension" never reads as something the agency did.
        what = "Draft %s%s" % (DRAFT_STATES.get(e.get("draft_status"), "status not known"), ": " + kind if kind else "")
        # AGE-3184 census of main 6678b5a6 (12-18, throwaway copy, GET only): What happened read "Draft written, then
        # sent: Letter" 9 times on its first two pages. A letter says its kind where the noun is ("Draft letter
        # written, then sent"); other kinds keep the line above, so an action kind still never reads as the agency's.
        if kind == "Letter":
            what = "Draft letter %s" % DRAFT_STATES.get(e.get("draft_status"), "status not known")
    elif source.get("kind") == "manual" and e.get("summary") and e["summary"] != e["type"]:
        what += ": " + e["summary"]
    if _register_notice(e):
        # The tracker holds no date for their notice; its date is our own count of the latest reply date with the
        # extra time, never a new due date the agency gave (RETURN #2286). Shown on the agency page and Timeline.
        day = _day(e.get("date"))
        what += (". By our count, the latest reply date with the extra time is %s" % console_layout.day(day) if day
                 else ". We could not count the latest reply date")
    if e.get("superseded"):
        what += " (replaced by a correction)"
    return what


def _register_notice(e):
    return e["type"] == "extension notice" and (e.get("source") or {}).get("kind") == "register"


def _event_lines(events, docs_href):
    """The events as list items, where the same dated line in a row is said once with how many times.

    AGE-3184 live 12-15: one agency's history read "Oct 29, 2026 Something arrived from them From their documents"
    19 times in a row. Only lines that read exactly the same join; a line with no date, a date we cannot read or an
    unknown notice date never joins, nor does a note a person added (its words would read as one thing done twice),
    and "Where each event came from" still lists every event on its own."""
    runs = []
    for e in events:
        line = _event_line(e, docs_href)
        joins = (_day(e.get("date")) is not None and not _register_notice(e)
                 and (e.get("source") or {}).get("kind") != "manual")
        if joins and runs and runs[-1][1] == line:
            runs[-1][2] += 1
        else:
            runs.append([e, line, 1])
    return [line if times == 1 else _event_line(e, docs_href, times) for e, line, times in runs]


def _event_line(e, docs_href, times=1):
    """One event in plain words: when, what (with how many times, when more than once), and where we learned it."""
    # A no-break space keeps "21 times" together on a phone line.
    what = event_words(e) + (", %d\u00a0times" % times if times > 1 else "")
    when = "Notice date not known" if _register_notice(e) else _date(e.get("date")) if e.get("date") else "No date"
    source = e.get("source") or {}
    kind = source.get("kind")
    if kind == "outbox_receipt" and source.get("message_id"):
        mid = str(source["message_id"])
        where = 'our <a href="mid:%s">sent email</a>' % esc(urllib.parse.quote(mid.strip("<>"), safe="@"))
    elif kind == "sent_mail":
        where = "our Sent folder"
    elif kind == "received_item":
        where = 'their <a href="%s">documents</a>' % esc(docs_href)
    elif kind == "manual":
        # Read after "From": "From a note added by <address>", never "From added by hand by ..." (AGE-3184).
        where = "a note added by %s" % esc(console_layout.person(source.get("actor")) or "someone")
    elif kind == "approval_journal":
        where = "the draft list"
    elif kind == "register":
        where = "our request tracker"
    else:
        where = "another record"
    return '<li><strong>%s</strong><span>%s</span><span class="muted">From %s</span></li>' % (esc(when), esc(what), where)


def _plain_marks(v):
    """What a past-due or unknown clock means, in one sentence each; the raw marks stay in the dates box. Two passed
    dates share one "Past due." line and one caveat (AGE-3184: each thing said once)."""
    out, passed = [], []
    for m in v["overdue_marks"]:
        if not m.get("kind") or m["kind"] == "unknown":
            line = '<p class="clock-unknown">We do not know when their answer is due.</p>'
            if line not in out:
                out.append(line)
        else:
            line = mark_words(m)
            if line not in passed:
                passed.append(line)
    if passed:
        out.insert(0, '<p class="overdue"><strong>Past due.</strong> %s This is from our records, not a legal '
                      'finding.</p>' % esc(" ".join(passed)))
    if v["extension_chain"].get("exceeds_14_days"):
        out.append('<p class="overdue"><strong>Their extensions add up to more than 14 days</strong> (on our records).</p>')
    return out


def _tech(summary, body):
    """A collapsed box for the internal details kept for checking; the copy check skips it."""
    return '<details class="tech"><summary>%s</summary>%s</details>' % (esc(summary), body)


def render_agency(model, agency, request=None, today=None):
    """``request`` (its tracker or ledger reference, from Home's links) opens that one request; each request's
    block has the id ``request-<number>`` in the order shown here. ``today`` counts days past due as the Agencies
    list does; without it a request past due says just "Past due"."""
    views = agency_view(model, agency)
    name = agency_title(next((r["agency"] for r in _requests(model)
                              if r.get("agency_key") == agency and r.get("agency")), None), agency)
    out = [console_layout.start(name, "Agencies", task=True, page_style=AGENCY_STYLE),
           "<h1>%s</h1>" % esc(name), '<p class="purpose">Check requests, deadlines and replies.</p>']
    # A valid tracker slug may not yet be in the documents index. Match the
    # same agency and alias checks as /documents before offering a filter.
    docs_href = _documents_href(agency) if cd._key(model, agency) in cd.agencies(model) else "/documents"
    top = ""
    if model["timeline"]["state"] != "ok":
        out.append('<p class="diag" role="status">We could not load this agency\'s requests, so the next step is not '
                   'known.</p>')
    elif not views:
        out.append("<p>No requests for this agency yet.</p>")
    else:
        top = _agency_next(model, views)
        out.append(top)
    missing = {k: state for k, state in sources(model).items() if state["state"] != "ok"}
    if missing.keys() - {"timeline"}:
        unavailable = console_layout.plain(k for k in missing if k != "timeline")
        out.append('<p class="diag" role="status">We could not load %s. Check the original records before acting.</p>'
                   % esc(", ".join(unavailable)))
    out.append('<nav class="agency-links" aria-label="Related pages"><a href="%s">%s</a>'
               '<a href="/next-steps">Next steps</a></nav>' % (
                   esc(docs_href), "All documents" if docs_href == "/documents" else "Documents"))
    only = len(views) == 1
    if views:
        out.append('<section class="task-list requests"><h2>%s</h2><p class="muted">%s</p>' % (
            ("The request", "Open it to check the dates and sources.") if only
            else ("Requests", "Open a request to check the dates and sources.")))
    for number, v in enumerate(views, 1):
        c = v["clocks"]
        reference = v["request_id"] or v.get("ledger_request_id")
        chosen = request is not None and request in (v["request_id"], v.get("ledger_request_id"))
        out.append('<details id="request-%d"%s>' % (number, " open" if chosen else "")
                   + _request_summary(v, number, today, only))
        # AGE-3184 live census 12-15: an open request read "Request 1 · Sent, date not known", then "Sent date not
        # known.", then "Where it stands: Sent, date not known". The title already says where it stands, so the box
        # repeats neither; a known sent day ("Sent Aug 24, 2026.") stays, and a stage the title cannot name keeps
        # both lines.
        named = v["stage"] in STAGE_WORDS
        sent = '<p class="muted">%s.</p>' % esc(_sent_words(v)) if v.get("sent") or not named else ""
        out.append('<section aria-label="Request %d">%s' % (number, sent))
        stands = "" if named else "<dt>Where it stands</dt><dd>%s%s</dd>" % (
            esc(_stage_words(v)), " (closed)" if v["closed"] else "")
        # AGE-3184 census 12-16: an agency with one request said its next step twice in a row ("Next for the team /
        # The team writes a follow-up for you to review." in the box at the top, then "Next step / The team writes a
        # follow-up for you to review." in the request). With one request and the same words at the top, the request
        # does not say it again; with several requests, or different words, it does.
        step = plain_step(v["next_action"].get("action"), v["next_action"].get("owner"))
        said = len(views) == 1 and "<p>%s</p>" % esc(step) in top
        head = stands + ("" if said else "<dt>Next step</dt><dd>%s</dd>" % esc(step))
        if head or v["promised"]:
            out.append("<dl>%s" % head)
            if v["promised"]:
                out.append("<dt>They promised to reply by</dt><dd><strong>%s</strong></dd>" % esc(
                    ", ".join(_date(d) for d in v["promised"])))
            out.append("</dl>")
        out.extend(_plain_marks(v))
        chain = v["extension_chain"]
        dates = ['<p>Check these dates against the original notice before acting.</p>'
                 '<ul><li>Starting point: %s</li><li>Extension date from the notice or register: %s</li>'
                 '<li>Current statutory due date: %s</li></ul>' % (
                     esc(c.get("basis") or "unknown"),
                     esc(", ".join(chain.get("new_dates") or []) or c.get("extended_due") or "none recorded"),
                     esc(c.get("due") or "unknown"))]
        if chain.get("exceeds_14_days"):
            dates.append("<p>%s</p>" % esc(chain.get("label") or _tl.EXTENSION_LABEL))
        for name, key, title in (("determination_due", "base_due", "Determination due"),
                                 ("extension_limit", "extended_due", "Extension limit")):
            basis, source, start = computed_clock(model, {**v, "agency_key": agency}, name, c.get(key))
            dates.append("<p>%s: %s (%s; %s). %s.</p>" % (
                title, esc(c.get(key) or "unknown"), basis, esc(start), esc(source)))
        calculated = model.get("deadlines", {}).get((agency, v["request_id"]), {}).get("determination_due", {})
        digest = calculated.get("package", "unavailable").rsplit(" ", 1)[-1][:12]
        dates.append("<p>Dates computed from Gov. Code § 7922.535 (law package %s); provisional, not a legal finding.</p>" % esc(digest))
        for m in v["overdue_marks"]:
            if not m.get("kind") or m["kind"] == "unknown":
                dates.append('<p class="clock-unknown">Clock unknown: %s</p>' % esc(m.get("label") or "no statutory date is recorded"))
                continue
            dates.append('<p class="overdue"><strong>OVERDUE</strong> %s: %s%s</p>' % (
                esc(m.get("kind")), esc(m.get("label")), esc(" (%s, basis %s)" % (m["date"], m.get("basis")) if m.get("date") else "")))
        # AGE-3184 census 12-16: each request showed three more boxes after the plain lines above ("How we estimated
        # the dates", "What the last report said", "Where each event came from"), all of them the engine's own words
        # kept for checking. They are one "Technical details" box at the end of the request now, as on other pages;
        # every line in them is unchanged.
        tech = ["<h3>How we estimated the dates</h3>" + "".join(dates)]
        ladder = " &rarr; ".join(("<strong>%s</strong>" % esc(s)) if s == v["stage"] else esc(s) for s in _tl.STAGES)
        tech.append(
            "<h3>What the last report said</h3>"
            "<p>This report may predate a decision. Check the current draft before acting.</p>"
            "<p>Request reference %s</p>"
            "<h4>Stage</h4><p>%s%s</p><h4>Next action</h4><p>%s: %s</p>%s" % (
                esc(" / ".join(dict.fromkeys(r for r in (v["request_id"], v.get("ledger_request_id")) if r))
                    or "unavailable"),
                ladder, " (closed)" if v["closed"] else "", esc(v["next_action"].get("owner")),
                esc(v["next_action"].get("action")),
                console_followups.render(model.get("followups"), agency, v["request_id"],
                                         ledger_request_id=v.get("ledger_request_id"), request_number=number)))
        if v["asks"]:
            out.append("<details><summary>What we asked for</summary><ul>%s</ul>%s</details>" % ("".join(
                "<li>%s <span class=\"muted\">· %s</span></li>" % (esc((a["text"] or "No wording on file")[:200]),
                                                                  esc(console_layout.words(a["state"]) or "Not known"))
                for a in v["asks"]), _tech("Technical details", "<ul>%s</ul>" % "".join(
                    "<li>tier %s %s &mdash; %s</li>" % (esc(a["tier"] or "-"), esc(a["tier_name"] or ""), esc(a["state"]))
                    for a in v["asks"]))))
        out.append("<h3>What happened, oldest first</h3>")
        if not v["events"]:
            out.append("<p>Nothing recorded yet.</p>")
        else:
            out.append('<ol class="events" role="list">%s</ol>' % "".join(_event_lines(v["events"], docs_href)))
            tech.append("<h3>Where each event came from</h3><ol>%s</ol>" % "".join(
                "<li>%s · %s: %s · %s</li>" % (esc(e.get("date") or "undated"), esc(e["type"]), esc(e.get("summary") or ""),
                                              _source(e.get("source") or {}, docs_href))
                for e in v["events"]))
        out.append(_tech("Technical details", "".join(tech)))
        if reference:
            query = urllib.parse.urlencode({"agency": agency, "request": reference})
            out.append('<p><a href="/manual-event?%s">Add a call or note</a></p>' % esc(query))
        out.append("</section></details>")
    if views:
        out.append("</section>")
    out.append('<div class="task-list agency-records"><h2>Agency records</h2>')
    if "message_links" in model:
        out.append('<details><summary>Check which emails belong to each request</summary>')
        out.extend(_tie_section(model, agency))
        out.append('</details>')
    out.append('<details><summary>Refusals and data retention</summary>')
    out.extend(_agency_sections(model, agency))
    out.append('</details>')
    if "facts_policy" in model:
        out.append('<details><summary>Fact sheets and policy comparison</summary>')
        out.append(_facts_policy_section(model["facts_policy"], agency))
        out.append('</details>')
    out.append('</div>')
    notes = [console_layout.unavailable_note(*console_layout.plain([key]), state.get("code"))
             for key, state in missing.items()]
    out.append(about_dates(model, "".join(_campaign_note(model)) + "".join("<p>%s</p>" % esc(note) for note in notes),
                           "<p>Agency reference %s</p>" % esc(agency)))
    return "\n".join(out + ["</main></body></html>"]) + "\n"


def facts_policy(options):
    """Both DF1117L readers over the pinned run; each half fails alone as None (shown 'unknown')."""
    halves = []
    for reader in (_pf.load_facts, _pc.load_comparison):
        try:
            loaded = reader(options["project"], options["run_id"])
            halves.append(loaded["report"] if loaded.get("state") == "ok" else None)
        except Exception:
            halves.append(None)
    return {"facts": halves[0], "comparison": halves[1]}


def _facts_policy_section(summary, agency):
    """Each half's name is its link, then what it holds in words (AGE-3184 census 12-16: the names were said twice, as
    labels and again as a row of links, and a count of zero was read out: "0 met, 0 missing, 15 not known")."""
    absent = "none yet for this agency"
    facts, comparison = summary["facts"], summary["comparison"]
    if facts is None:
        fact_line = "could not be loaded"
    else:
        sheet = next((a for a in facts["agencies"] if a["agency_id"] == agency), None)
        answered = 0 if sheet is None else sum(1 for f in sheet["fields"].values() if f["statements"])
        fact_line = absent if sheet is None else (
            "%d of %d questions answered from the records" % (answered, len(sheet["fields"])) if answered
            else "none of the %d questions answered from the records yet" % len(sheet["fields"]))
    lines = []
    if comparison is None:
        policy_line = "could not be loaded"
    else:
        found = _pc.counts([r for r in comparison["rows"] if r["agency_id"] == agency]).get(agency)
        words = {"meets": "%d met", "gap": "%d missing", "unknown": "%d not known"}
        policy_line = absent if found is None else ", ".join(
            words.get(k, k + " %d") % found[k] for k in _pc.STATUSES if found[k]) or absent
        if comparison["input_status"] == "fact_sheets_missing":
            lines.append("<p>%s</p>" % esc(NO_FACTS))
    link = urllib.parse.quote(agency, safe="")
    return ('<section aria-label="Facts and policy"><h2>Facts and policy</h2><p><a href="%s">Fact sheets</a>: %s</p>'
            '<p><a href="%s">Policy comparison</a>: %s</p>%s</section>' % (
                esc("/facts?agency=" + link), esc(fact_line), esc("/comparison?agency=" + link), esc(policy_line),
                "".join(lines)))


def tie_links(handler):
    """The current message ties for the agency page: {'state': 'ok', links, token, age} or {'state': 'unavailable', code}.
    ``token`` is None (no control) for a read-only export; ``age`` labels an exported snapshot. Read-only."""
    from . import approval_queue
    source = handler.options["source"]
    try:
        links = source.message_links()
    except (approval_queue.ApprovalQueueError, OSError, ValueError, KeyError, TypeError) as error:
        return {"state": "unavailable", "code": getattr(error, "code", "message_links_unavailable")}
    pin = handler.pin
    return {"state": "ok", "links": links, "token": handler.csrf_token(),
            "age": None if pin is None else "export taken %s" % pin.exported_at}


def _tie_section(model, agency):
    """Each email matched to this agency's requests, with a "Wrong request" button. Nothing when the model carries no
    match data. The email fingerprints stay in a collapsed technical box."""
    ties = model.get("message_links")
    if ties is None:
        return []
    out = ["<section><h2>Which request each email belongs to</h2>"]
    if ties["state"] != "ok":
        code = ties.get("code")
        refresh = " Ask the operator to refresh the console copy." if code == "message_links_missing" else ""
        out.append('<p class="diag" role="status">We could not load which email belongs to which request.%s Nothing can '
                   'be corrected here until then.</p>%s</section>' % (refresh, _tech("Technical details", "<p>%s</p>" % esc(code))))
        return out
    ours = {key for r in _requests(model) if r.get("agency_key") == agency for key in (r.get("ledger_request_id"), r.get("request_id"))}
    rows = sorted((sha, link) for sha, link in ties["links"].items() if link["request_id"] in ours)
    if ties["age"]:
        out.append("<p>This is a saved copy. Fixes made here do not change the history above.</p>")
    if not rows:
        out.append("<p>No email from them is matched to a request yet.</p>%s</section>" % (
            _tech("Technical details", "<p>%s</p>" % esc(ties["age"])) if ties["age"] else ""))
        return out
    out.append("<ul>")
    numbers = request_numbers(agency_view(model, agency))
    for number, (sha, link) in enumerate(rows, 1):
        if ties["token"] is None:
            control = "<p>Read-only: fixes cannot be made from this saved copy.</p>"
        else:
            control = ('<form method="post" action="/message-links/relink"><input type="hidden" name="csrf_token" value="%s">'
                       '<input type="hidden" name="message_sha256" value="%s"><input type="hidden" name="supersedes" value="%s">'
                       '<button type="submit">Wrong request</button></form>' % (esc(ties["token"]), esc(sha), esc(link["line_sha256"])))
        number_on_page = numbers.get(link["request_id"])
        where = "request %d" % number_on_page if number_on_page else "one of their requests"
        out.append("<li><p>Email %d is on %s.</p>%s</li>" % (number, where, control))
    out.append("</ul><p>Pressing Wrong request asks for a fix. Nothing changes until the fix is approved, and then only "
               "from the next update.</p>")
    out.append(_tech("Technical details", "%s<ul>%s</ul>" % (
        "<p>%s</p>" % esc(ties["age"]) if ties["age"] else "", "".join(
            "<li>Email %d: message %s, agency %s, request reference %s</li>" % (
                n, esc(sha[:12]), esc(link["agency_id"]), esc(link["request_id"]))
            for n, (sha, link) in enumerate(rows, 1)))))
    out.append("</section>")
    return out


def _agency_sections(model, agency):
    out = ["<section><h2>Refusals</h2>"]
    refusals = model.get("refusals", {"state": "unavailable", "code": "not_loaded"})
    rows = [r for r in refusals.get("entries", []) if r["agency_key"] == agency]
    if refusals["state"] != "available":
        out.append("<p>We could not load their refusals.</p>%s" % _tech(
            "Technical details", "<p>%s</p>" % esc(console_layout.coded_note("Refusals", refusals.get("code")))))
    elif not rows:
        out.append("<p>No refusals on our records.</p>")
    else:
        out.append("<table><caption>Refusals</caption><tr><th>Date</th><th>Request</th><th>What we asked for</th>"
                   "<th>What they said</th><th>The law they cited (we have not checked it)</th><th>Our reply</th></tr>")
        numbers = request_numbers(agency_view(model, agency))
        references = []
        for r in rows:
            words = r.get("agency_words") or {}
            away = "Not available here" if r.get("agency_words_note") == denial_log.NOT_HERE else None
            quote = words.get("quote", away or "no quote found")
            if words.get("page") is not None:
                quote += " (page %s)" % words["page"]
            reply = {"drafted": "Draft ready", "approved": "Approved", "sent": "Sent", "not_known": "Not known here",
                     "rejected": "Turned down"}.get(r["reply"], "Not drafted")  # the button G pressed (AGE-3184)
            reply = esc(reply)
            if r["reply"] == "drafted" and r.get("queue_id"):
                reply += ' - <a href="/review?id=%s">Review</a>' % esc(urllib.parse.quote(r["queue_id"], safe=""))
            number_on_page = numbers.get(r["request_id"])
            references.append(r["request_id"])
            cells = [esc("%s (the day we got it)" % _date(r["date"]) if r.get("date") else "Date not known"),
                     "Request %d" % number_on_page if number_on_page else "Not matched",
                     esc("%s: %s" % ("Item %s" % r["item_no"] if r.get("item_no") else "Whole request", r.get("item_text") or "")),
                     esc(quote), esc("; ".join(r["agency_citation"]["text"]) or away or "None found"), reply]
            out.append("<tr>%s</tr>" % "".join("<td>%s</td>" % c for c in cells))
        out.append("</table>")
        out.append(_tech("Technical details", "<ol>%s</ol>" % "".join(
            "<li>Refusal %d: request reference %s</li>" % (n, esc(ref or "none")) for n, ref in enumerate(references, 1))))
        out.append("<p>%s</p>" % esc(READING_LABEL))
    # AGE-3184 live census 12-15: "Some rows were read by a computer ..." stood under "No refusals on our records."
    # and again under "No statements yet ...": a caveat about rows where no row is shown. It now follows a shown list.
    out.extend(["</section>", "<section><h2>Retention</h2>"])
    state = model.get("retention", {"state": "absent"})
    if state.get("state") != "ok":
        out.append("<p>%s</p></section>" % esc(RETENTION_ABSENT))
        return out
    retention, problems = state["rows"], state["problems"]
    selected = agency_retention.summary(retention, agency)
    if problems:
        out.append("<p>We found %d problem%s in the retention list; anything it affects is not shown.</p>" % (
            len(problems), "" if len(problems) == 1 else "s"))
    if selected:
        out.append("<table><caption>What they say they keep</caption><tr><th>System</th><th>Company</th><th>Data</th>"
                   "<th>How long</th><th>Where it says so</th><th>How sure</th></tr>")
        sources = []
        for group in selected.values():
            for r in group:
                where = "%s, page %s" % (console_layout.words(r["source_kind"]), r["page"])
                cells = [esc(c) for c in (r["system"], r["vendor"], console_layout.words(r["data_layer"]),
                                          r["stated_period"])]
                digest = str(r.get("doc_sha256") or "").lower()
                if re.fullmatch(r"[0-9a-f]{64}", digest):
                    # Two documents of one kind can share a page number: link the exact one.
                    cells.append('<a href="/document?id=%s">%s</a>' % (digest[:12], esc(where)))
                    sources.append("<li>%s, %s: %s</li>" % (esc(r["system"]), esc(where), esc(digest)))
                else:
                    cells.append(esc(where))
                cells.append(esc("%s, %s" % (console_layout.words(r["confidence"]),
                                             CHECKED_WORDS.get(r["checked"], "not checked"))))
                out.append("<tr>%s</tr>" % "".join("<td>%s</td>" % c for c in cells))
        out.append("</table>")
        if sources:
            out.append(_tech("Which document each line comes from", "<ul>%s</ul>" % "".join(sources)))
    out.extend("<p>%s</p>" % _plain_compare(line, retention) for line in agency_retention.compare(retention, agency))
    if selected:  # the caveat is about the rows shown; "No retention statement on file." has none
        out.append("<p>%s</p>" % esc(READING_LABEL))
    out.append("</section>")
    return out


SOURCE_REF = re.compile(r"\(([0-9a-fA-F]{64}) p\.(\d+)\)")
CODE_WORD = re.compile(r"\b[a-z]+(?:_[a-z]+)+\b")


def _plain_compare(line, rows):
    """agency_retention.compare's line for G: a document fingerprint becomes a link named by its kind and page,
    and a data code such as downloaded_data reads as words. Returns HTML."""
    kinds = {str(r.get("doc_sha256") or "").lower(): r["source_kind"] for r in rows}
    out, at = [], 0
    for m in SOURCE_REF.finditer(line):
        digest = m.group(1).lower()
        out.append(esc(CODE_WORD.sub(lambda c: console_layout.words(c.group(0)).lower(), line[at:m.start()])))
        out.append('(<a href="/document?id=%s">%s, page %s</a>)' % (
            digest[:12], esc(console_layout.words(kinds.get(digest)) or "Document"), esc(m.group(2))))
        at = m.end()
    out.append(esc(CODE_WORD.sub(lambda c: console_layout.words(c.group(0)).lower(), line[at:])))
    return "".join(out)


def _source(src, docs_href):
    kind = src.get("kind")
    if kind == "outbox_receipt" and src.get("message_id"):
        mid = str(src["message_id"])
        return 'message <a href="mid:%s">%s</a>' % (esc(urllib.parse.quote(mid.strip("<>"), safe="@")), esc(mid))
    if kind == "received_item":
        return 'received item <a href="%s">%s</a>' % (esc(docs_href), esc(src.get("item_id")))
    if kind == "sent_mail":
        return "Sent folder · approved draft %s, revision %s" % (esc(src.get("draft_id")), esc(src.get("revision")))
    if kind == "manual":
        return "manual entry %s by %s" % (esc(src.get("event_id")), esc(src.get("actor")))
    if kind == "approval_journal":
        return "approval journal %s" % esc(src.get("draft_id"))
    if kind == "register":
        return "tracker row %s" % esc(src.get("request"))
    return esc(json.dumps(src, sort_keys=True))


# ---- panel seam --------------------------------------------------------------------------------------

def serve(handler):
    """Called by admin_panel's GET handler. Returns True when it answered /board or /agency."""
    parts = urllib.parse.urlsplit(handler.path)
    if parts.path not in ("/board", "/agency"):
        return False
    query = urllib.parse.parse_qs(parts.query)
    which = query.get("filter", ["all"])[0]
    agency = query.get("agency", [None])[0]
    # Agency keys are data (tracker names may hold spaces and slashes): bounded here, then matched exactly
    # against the timeline's own agencies below, so an unknown key is a 404 and never reaches a path or query.
    if which not in FILTERS or (parts.path == "/agency" and (
            agency is None or not 0 < len(agency) <= 256 or not agency.isprintable())):
        handler._fail(400)
        return True
    options = handler.options
    try:
        model = load(options["project"], options["run_id"], options.get("source"))
    except ValueError:
        handler._fail(503)
        return True
    if parts.path == "/agency" and model["timeline"]["state"] == "ok" and agency not in agencies(model):
        handler._fail(404)
        return True
    today = datetime.now(timezone.utc).date()
    if parts.path == "/agency":
        if model["timeline"]["state"] == "ok":
            model["agency_draft"] = _agency_draft(options["project"], options["source"], model, agency,
                                                  options.get("send_config"))
        model["message_links"] = tie_links(handler)
        try:  # FLK-REC-8: read-only machine reading from the selected source (pinned export or live), contained on failure
            model["followups"] = options["source"].followup_reading(options["run_id"])
        except Exception:
            model["followups"] = None
        model["facts_policy"] = facts_policy(options)
    request = query.get("request", [None])[0] if parts.path == "/agency" else None
    if request is not None and not (0 < len(request) <= 256 and request.isprintable()):
        request = None  # an odd value opens nothing; the page still shows every request
    handler._send(200, render_board(model, today, which) if parts.path == "/board"
                  else render_agency(model, agency, request, today))
    return True
