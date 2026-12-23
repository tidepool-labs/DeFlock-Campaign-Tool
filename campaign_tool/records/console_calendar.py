"""Admin console Calendar (CON-CAL-1): month grid, agenda and a content-limited .ics export.

  records panel     ->  GET /calendar[?month=YYYY-MM]   month grid plus agenda
                        GET /calendar.ics                RFC 5545 all-day events, no bodies, URLs or addresses
  records calendar  ->  --project P --run-id R [--ics OUT]

Read-only. Dates are DATED (recorded), INFERRED (projected), COMPUTED (law arithmetic), or UNVERIFIED and
carries its source; a source that cannot be read is named unavailable and the others still list. Follow-up
drafts are projected only by calling ``followup_clock.plan`` on copies of register rows; nothing is queued,
sent, approved or published here. Overdue is arithmetic on our records, not a legal finding.
"""
import argparse
import calendar
import copy
import hashlib
import json
import os
import re
import stat
import sys
import urllib.parse
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from . import approval_queue, console_board as cb, console_oversight as co, followup_clock as fc, mail_send, public_packets
from .outcomes.reading import esc
from . import console_layout, console_snapshot

MAX_BYTES = 4 * 1024 * 1024


class ManualMeetingError(ValueError):
    pass


def _read_bytes(path, label):
    """Bytes of a regular, non-symlink file of at most 4 MiB; None when it does not exist."""
    if os.path.islink(path):
        raise ManualMeetingError(f"{label} must not be a symlink")
    if not os.path.lexists(path):
        return None
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        raise ManualMeetingError(f"{label} must be a regular file") from None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ManualMeetingError(f"{label} must be a regular file")
        data = b""
        while chunk := os.read(fd, 65536):
            data += chunk
            if len(data) > MAX_BYTES:
                raise ManualMeetingError(f"{label}: larger than 4 MiB")
    finally:
        os.close(fd)
    return data


KINDS = {"statutory_due": "Statutory due", "extension_limit": "Extension limit", "expected_window": "Agency-stated date",
         "followup_draft_due": "Follow-up draft due", "publication_pending": "Publication step",
         "link_expiry": "Link expiry", "overdue": "Overdue", "followup_planned_send": "Follow-up planned send", "meeting": "Meeting"}
BASIS = {"recorded_receipt": "DATED", "submission_proxy": "INFERRED", "agency_promised": "DATED"}
LABEL = "Private; review required. Overdue is on our records; not a legal finding. Nothing is sent from this page."
MONTH = re.compile(r"(\d{4})-(0[1-9]|1[0-2])")
MONTH_YEARS = (1900, 2200)  # outside this range the grid arithmetic would run into date.min/date.max
UID_HOST = "@calendar.deflock.invalid"


def _row_ok(r):
    """True when a register row has the shape the projection reads; a bad row degrades only the follow-up source."""
    if not isinstance(r, dict):
        return False
    if not all(isinstance(r.get(k), str) and r.get(k) for k in ("agency_key", "request_id")):
        return False
    if r.get("agency") is not None and not isinstance(r.get("agency"), str):
        return False
    if not isinstance(r.get("status", ""), str):
        return False
    return all(r.get(k) is None or isinstance(r.get(k), dict) for k in ("deadline", "promised"))


def sends_model(source):
    """The record of sent letters, read for a live project and for a copy alike, so a letter that went out, or may
    have gone out, is never shown as one still to send. A record that cannot be read is unavailable, never empty."""
    try:
        return {"state": "ok", "rows": source.send_results()}
    except mail_send.MailSendError as error:
        if error.code == "approvals_missing":  # a project without approvals/ has never logged a send
            return {"state": "ok", "rows": []}
        # the reader's own code (console_model_missing/_invalid/_mismatch, send_results_invalid, ...) says why
        return co._unavailable(error.code or "sends_unreadable")
    except (OSError, ValueError, KeyError, TypeError):
        return co._unavailable("sends_unreadable")


def load(project, run_id, now=None, *, meetings_dir=None, source=None):
    source = source or console_snapshot.LiveSource(project)
    model = co.load(project, run_id, None, now, source=source)
    model["deadlines"] = cb.computed_dates(project, run_id)
    model["meetings"] = _load_meetings(meetings_dir)
    model["sends"] = sends_model(source)
    try:
        model["packets"] = {"state": "ok", "rows": source.packets_pending(model["now"].timestamp())}
    except public_packets.PacketError as error:
        model["packets"] = co._unavailable(error.code)
    except (OSError, ValueError, KeyError, TypeError):
        model["packets"] = co._unavailable("packets_unreadable")
    try:
        register = fc.read_register(project, run_id)
        # A copy never holds the reminder settings: not known there, never the "all off" of a project without the file.
        settings = None if getattr(source, "snapshot", False) else fc.load_settings(project)
        if register is None:
            model["followup"] = co._unavailable("register_missing")
        elif not isinstance(register.get("requests"), list) or not isinstance(register.get("as_of"), str) \
                or not all(_row_ok(r) for r in register["requests"]):
            model["followup"] = co._unavailable("register_invalid")
        elif settings and settings["invalid"]:
            model["followup"] = co._unavailable("settings_invalid")
        elif model["queue"]["state"] != "ok":
            model["followup"] = co._unavailable("queue_unavailable")
        elif settings is None:
            model["followup"] = {**co._unavailable("settings_not_known"), "register": register}
        else:
            model["followup"] = {"state": "ok", "register": register, "settings": settings}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        model["followup"] = co._unavailable("register_unreadable")
    return model


def _load_meetings(directory):
    rows, notes, seen = [], [], set()
    if directory is None:
        return rows, notes
    root = Path(directory)
    for filename in ("meetings.json", "meetings-manual.json"):
        try:
            if (root / "kit").is_symlink():
                raise ValueError("symlink kit")
            data = _read_bytes(root / "kit" / filename, filename)
            if data is None:
                continue
            doc = json.loads(data.decode("utf-8"))
            if not isinstance(doc, dict) or doc.get("schema_version") != 1 or not isinstance(doc.get("meetings"), list):
                raise ValueError("invalid meetings")
            staged, local_seen, undated = [], set(), 0
            for m in doc["meetings"]:
                if not isinstance(m, dict) or not all(isinstance(m.get(k), str) for k in ("id", "body", "agenda_item")):
                    raise ValueError("invalid meeting")
                if not re.fullmatch(r"[A-Za-z0-9_-]{1,200}", m["id"]):
                    raise ValueError("invalid meeting id")
                day = cb._day(m.get("starts_at"))
                if day is None:
                    undated += 1
                    continue
                if m.get("status", "scheduled") not in ("scheduled", "cancelled") or m.get("not_scanned"):
                    continue
                if m["id"] in seen or m["id"] in local_seen:
                    continue
                local_seen.add(m["id"])
                label = "%s: %s - keyword lead, verify on the official agenda" % (m["body"], m["agenda_item"])
                for flag, text in ((m.get("status") == "cancelled", "cancelled"),
                                   (not m.get("time_known"), "time unknown"), (m.get("stale"), "stale source"),
                                   ((root / "content" / "meetings" / (m["id"] + ".json")).is_file(), "comment kit staged")):
                    if flag:
                        label += " (%s)" % text
                generated = cb._day(doc.get("generated"))
                source = "%s agenda via kit/%s (generated %s)" % (m.get("source", "unknown"), filename, generated or "unknown")
                staged.append((day, "meeting", m["id"], m["body"], "", label, "DATED", source))
            rows.extend(staged)
            seen.update(local_seen)
            if undated:
                notes.append("undated meetings skipped: %d (%s)" % (undated, filename))
        except (OSError, ValueError, TypeError, RecursionError, ManualMeetingError):
            notes.append("unavailable (meetings): %s" % filename)
    return rows, notes


def _iso(day):
    return day.isoformat()


def _projection(model, today, add, notes):
    reg, settings = model["followup"]["register"], model["followup"]["settings"]
    rows, as_of = model["queue"]["rows"], reg["as_of"]
    pending = {(r["item_id"], r["kind"]) for r in rows if r["status"] == "pending"}
    queued = {(r["item_id"], r["kind"]) for r in rows}
    off, refused = set(), 0
    src = "follow-up planner projection (register run %s)" % model["run_id"]

    def probe(row, day, only=None):
        found = fc.plan({**reg, "requests": [row]}, settings, rows, as_of=_iso(day))
        return [c for c in found if only is None or c["kind"] == only]

    for r in reg["requests"]:
        if str(r.get("status", "")).strip().casefold() in fc.CLOSED:
            continue
        setting = fc._setting(settings, r["agency_key"])
        if setting["autonomy"] != "draft":
            off.add(r.get("agency") or r["agency_key"])
        deadline, promised = r.get("deadline") or {}, r.get("promised") or {}
        hits = []  # (candidate, date)
        now_day = fc._day(as_of)
        hits += [(c, now_day) for c in probe(r, now_day)]
        eligible = {"determination": (deadline, ("running", "due_today", "not_started", "past_due_reminder"), "past_due_reminder"),
                    "promised": (promised, ("upcoming", "due_today", "passed"), "passed")}
        for clock_kind, clock_date, reminder_date in fc.followup_due(r, setting):
            source, states, passed = eligible[clock_kind]
            day = fc._day(reminder_date)
            if day is None or day <= now_day or source.get("state") not in states:
                continue
            p = copy.deepcopy(r)
            if clock_kind == "determination":
                p["deadline"]["state"], p["promised"] = passed, {"state": "none", "date": None}
            else:
                p["promised"]["state"] = passed
            reminder = fc.REMINDERS[0 if clock_kind == "determination" else 1]
            hits += [(c, day) for c in probe(p, day, reminder)
                     if c.get("clock_kind") == clock_kind and c.get("clock_date") == clock_date]
        for q in rows:
            changed = fc._day(q.get("updated_at"))
            if q["status"] == "approved" and q["kind"] in fc.REMINDERS and changed and q["agency_id"] == r["agency_key"] \
                    and q["request_id"] == r["request_id"]:
                d = changed + timedelta(days=setting["notice_after_days"])
                if d > now_day:
                    hits += [(c, d) for c in probe(r, d, fc.NOTICE)]
        refused += 0 if hits else 1
        for c, day in hits:
            key = (c["item_id"], c["kind"])
            if day == now_day and key in queued and key not in pending:
                continue  # already drafted and decided; the planner adds nothing new
            state = "awaiting your approval (Home)" if key in pending else "draft only, sends after your approval"
            add(day, "followup_draft_due", r["agency_key"], r.get("agency"), r["request_id"],
                "%s (pattern silence) — %s" % (c["kind"], state), "INFERRED", src)
    if refused:
        notes.append("no follow-up projected for %d requests (closed, unresolved issues, determined, no clock, or drafting off)" % refused)
    notes.extend("follow-up drafting is off for this agency: %s" % name for name in sorted(off))


def build(model, today, horizon_days=90, since=None):
    """(entries, notes). Entries are sorted by date; ``since`` widens the window backwards for the month view."""
    out, notes, seen = [], [], set()
    low, high = since or today, today + timedelta(days=horizon_days)
    names = {}

    def add(day, kind, agency_key, agency, request, label, basis, source, force=False):
        if day is None or not (force or low <= day <= high):
            return
        key = (kind, agency_key, request or "", day, label)
        if key in seen:
            return
        seen.add(key)
        names.setdefault(agency_key, agency or agency_key)
        out.append({"date": day, "kind": kind, "agency_key": agency_key or "", "agency": agency or agency_key or "",
                    "request": request or "", "label": label, "basis": basis, "source": source})

    tl = model["timeline"]
    if tl["state"] != "ok":
        notes.append("timeline: unavailable (%s)" % tl.get("code"))
    else:
        no_clock = 0
        for r in cb._requests(model):
            k, n, req = r.get("agency_key"), r.get("agency"), r.get("request_id")
            clock = r.get("clocks") or {}
            if r.get("closed"):
                continue
            basis = BASIS.get(clock.get("basis"))
            if basis is None or cb._day(clock.get("due")) is None:
                no_clock += clock.get("state") != "determined"
            elif clock.get("state") != "determined":
                dates = (("determination_due", "base_due", "statutory_due", "statutory determination due"),
                         ("extension_limit", "extended_due", "extension_limit", "latest date if the 14-day extension applies"))
                if not any(cb._day(clock.get(key)) for _, key, _, _ in dates):
                    # neither computed date is on the clock, but ``due`` is valid: show it rather than drop the request
                    dates = (("determination_due", "due", "statutory_due", "due date (base and extension dates not recorded)"),)
                for name, key, kind, label in dates:
                    computed, source, start = cb.computed_clock(model, r, name, clock.get(key))
                    add(cb._day(clock.get(key)), kind, k, n, req, label + " (" + start + ")", computed, source)
            for e in r["events"]:
                if e["type"] in ("promised date", "extension notice") and not e.get("superseded"):
                    for d in e.get("new_dates") or []:
                        add(cb._day(d), "expected_window", k, n, req, "%s: agency-stated date" % e["type"], "DATED",
                            "%s (source %s)" % (e["type"], (e.get("source") or {}).get("kind") or "unknown"))
            for m in r["overdue_marks"]:
                if m.get("kind") != "unknown" and cb._day(m.get("date")):
                    add(cb._day(m["date"]), "overdue", k, n, req, "%s: %s" % (m["kind"], m["label"]),
                        BASIS.get(m.get("basis"), "INFERRED"), "timeline overdue mark", force=True)
        if no_clock:
            notes.append("no clock: %d open requests have no usable statutory date" % no_clock)
    links = model["links"]
    if links["state"] != "ok":
        notes.append("release links: unavailable (%s)" % links.get("code"))
    else:
        unstated = 0
        for link in (links.get("doc") or {}).get("links", []):
            expiry = link.get("expiry") or {}
            day = cb._day(expiry.get("date"))
            if day is None:
                unstated += 1
                continue
            dated = expiry.get("basis") == "stated_date" and not expiry.get("year_inferred")
            ids = link.get("agency_ids") or [""]
            add(day, "link_expiry", ids[0], ids[0], "", "release link on %s expires" % link.get("host"),
                "DATED" if dated else "INFERRED", "release-link register")
        if unstated:
            notes.append("no stated expiry for %d release links" % unstated)
    if model["public"]["state"] != "ok":
        notes.append("public updates: unavailable (%s)" % model["public"].get("code"))
    else:
        for line in model["public"].get("lines") or []:
            if line.get("state") == "holding" and isinstance(line.get("hold_until"), int):
                day = datetime.fromtimestamp(line["hold_until"], timezone.utc).date()
                add(day, "publication_pending", line["agency_key"], None, "", "status line hold ends (veto window)",
                    "DATED", "public-updates journal (hold_until)")
    if model["packets"]["state"] != "ok":
        notes.append("public packets: unavailable (%s)" % model["packets"].get("code"))
    else:
        from . import console_packets  # console_packets imports console_oversight, which this module imports
        # AGE-3184: the packet reader also lists packets G already signed (not on the site yet). Those, and ones with
        # a decision saved, are not "Public update decision due"; only the packets page's own waiting ones are.
        for p in model["packets"]["rows"]:
            if not console_packets._waiting(p):
                continue
            add(cb._day(p.get("expires_at")), "publication_pending", p["agency_key"], None, p.get("request_id"),
                "%s packet (%s) expires unless decided" % (p["kind"], p["status"]), "INFERRED",
                "public packet journal (proposal time + expiry)")
    if model["followup"]["state"] != "ok":
        notes.append("follow-up projection: unavailable (%s)" % model["followup"].get("code"))
    else:
        staged, extra = [], []
        try:
            _projection(model, today, lambda *a, **k: staged.append((a, k)), extra)
        except (KeyError, TypeError, ValueError, AttributeError, IndexError, OverflowError):
            notes.append("follow-up projection: unavailable (register_invalid)")
        else:
            for a, k in staged:
                add(*a, **k)
            notes.extend(extra)
    queue, sends = model["queue"], model.get("sends", {})
    if queue["state"] != "ok":
        notes.append("follow-up planned sends: unavailable (queue_unavailable)")
    if sends.get("state") == "unavailable":
        notes.append("follow-up planned sends: unavailable (sends_unreadable)")
    latest = {(r["queue_id"], r.get("revision")): r for r in sends.get("rows", [])}
    for q in queue.get("rows", []) if queue["state"] == "ok" else []:
        if q["kind"] != "followup-playbook" or q["status"] not in ("pending", "approved"):
            continue
        evidence = q.get("evidence") or {}
        day = cb._day(evidence.get("planned_send_date"))
        result = latest.get((q["id"], q.get("revision")), {})
        if result.get("state") == "sent":
            continue
        state = "awaiting your approval (Home)"
        if q["status"] == "approved":
            if sends.get("state") == "unavailable":
                continue  # cannot establish whether this revision was sent
            state = "approved; sending is yours"
            if result.get("state") in ("unknown", "attempt"):
                state += " (delivery unresolved; reconcile in the outbox before any retry)"
            else:
                state += " (send not tracked)"
        add(day, "followup_planned_send", q["agency_id"], None, q["request_id"],
            "%s follow-up: %s" % (evidence.get("pattern", "unknown"), state), "INFERRED",
            "follow-up engine route (run %s)" % q["source_run_id"])
    meetings, meeting_notes = model.get("meetings", ([], []))
    for meeting in meetings:
        add(*meeting)
    notes.extend(meeting_notes)
    for e in out:
        e["agency"] = names.get(e["agency_key"]) or e["agency"]
    out.sort(key=lambda e: (e["date"], e["kind"], e["agency_key"], e["request"], e["label"]))
    return out, notes


def entries(model, today, horizon_days=90, since=None):
    return build(model, today, horizon_days, since)[0]


def no_clock_count(model, today, horizon_days=90):
    """Open requests with no usable statutory date: the calendar cannot list them, so its counts may be low."""
    return sum(int(m.group(1)) for n in build(model, today, horizon_days)[1] if (m := re.match(r"no clock: (\d+) ", n)))


# ---- .ics --------------------------------------------------------------------------------------------

PATHS = re.compile(r"(?<![\w])(?:[A-Za-z]:[\\/]|~[\\/]?|\.{1,2}[\\/]|[\\/])[^\s)\]'\",;]*"
                   r"|(?<![\w.-])[\w.-]+(?:[\\/][\w.-]+){2,}|(?<![\w.-])[\w.-]+[\\/][\w.-]*\.\w+\b")


def _scrub(text):
    text = re.sub(r"https?\S*|file:\S*", "", text)
    text = PATHS.sub("", text)
    text = re.sub(r"[0-9a-fA-F]{32,}", "", text).replace("@", "")
    return re.sub(r"\s+", " ", text).strip()


def _esc(text):
    return text.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,")


def _fold(line):
    raw, parts = line.encode("utf-8"), []
    while len(raw) > (75 if not parts else 74):  # continuation lines carry a leading space
        cut = 75 if not parts else 74
        while cut > 0 and (raw[cut] & 0xC0) == 0x80:
            cut -= 1
        parts.append(raw[:cut])
        raw = raw[cut:]
    parts.append(raw)
    return "\r\n ".join(p.decode("utf-8") for p in parts)


def _uid_parts(e):
    return e["kind"], e["agency_key"], e["request"], _iso(e["date"])


def uid(e):
    blob = "|".join(_uid_parts(e))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:32] + UID_HOST


def to_ics(items, now):
    stamp = now.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//DeFlock Campaign Tool//records console//EN", "CALSCALE:GREGORIAN"]
    # Deduplicate exact rows before deciding which legacy UIDs are ambiguous.
    # Include the label in the identity, not in the exported display text.
    events = {}
    for e in items:
        identity = (*_uid_parts(e), e.get("label"), e["agency"], e["basis"], e["source"])
        events.setdefault((uid(e), identity), e)
    counts = Counter(base for base, _ in events)
    for (base, identity), e in events.items():
        event_uid = base
        if counts[base] > 1:
            blob = json.dumps(identity).encode("utf-8")
            event_uid = hashlib.sha256(blob).hexdigest()[:32] + UID_HOST
        summary = "%s: %s %s (%s)" % (KINDS[e["kind"]], _scrub(e["agency"]), _scrub(e["request"]), e["basis"])
        if e["kind"] == "meeting":
            summary = "Meeting: %s (DATED)" % _scrub(e["agency"])
        lines += ["BEGIN:VEVENT", "UID:" + event_uid, "DTSTAMP:" + stamp, "DTSTART;VALUE=DATE:" + e["date"].strftime("%Y%m%d"),
                  "SUMMARY:" + _esc(re.sub(r"\s+", " ", summary)), "DESCRIPTION:" + _esc(_scrub(e["source"])), "END:VEVENT"]
    lines.append("END:VCALENDAR")
    return "".join(_fold(x) + "\r\n" for x in lines)


# ---- rendering ---------------------------------------------------------------------------------------

def _month(text, today):
    m = MONTH.fullmatch(text) if text else None
    if m and not MONTH_YEARS[0] <= int(m.group(1)) <= MONTH_YEARS[1]:
        return None
    return date(int(m.group(1)), int(m.group(2)), 1) if m else (None if text else today.replace(day=1))


_CODED = re.compile(r"^(.*): unavailable \((\w+)\)$")


def _plain_note(note):
    """'name: unavailable (code)' -> 'name: unavailable. <one plain sentence>' (S2-02); the counted notes in plain words
    (AGE-3184 census 12-16: "no stated expiry for 41 release links", "no follow-up projected for 18 requests (closed,
    unresolved issues, determined, no clock, or drafting off)"); other notes unchanged."""
    m = _CODED.match(note)
    if m:
        return console_layout.unavailable_note(m.group(1), m.group(2))
    m = re.fullmatch(r"no stated expiry for (\d+) release links", note)
    if m:
        n = int(m.group(1))
        return "%d download link%s no end date we know of." % (n, " has" if n == 1 else "s have")
    m = re.match(r"no follow-up projected for (\d+) requests \(", note)
    if m:
        n = int(m.group(1))
        return ("%d request%s no reminder planned: closed, answered, something still unclear, no due date, or "
                "reminders off." % (n, " has" if n == 1 else "s have"))
    return note


# Notes the banner above the calendar already says in words (_banner); About this data keeps them for checking only.
_IN_BANNER = re.compile(r"(no clock|undated meetings skipped): \d+ ")


# G-facing words (AGE-3184). KINDS above stays: Home and the .ics file use it.
PLAIN_KINDS = {"statutory_due": "Answer due", "extension_limit": "Latest date if they take more time",
               "expected_window": "Date they gave us", "followup_draft_due": "Reminder draft due",
               "publication_pending": "Public update decision due", "link_expiry": "Download link expires",
               "overdue": "Past due", "followup_planned_send": "Follow-up to send", "meeting": "Meeting"}
PLAIN_BASIS = {"DATED": "a date we have on record", "INFERRED": "an estimate", "COMPUTED": "worked out from the law",
               "UNVERIFIED": "not yet checked against the law"}
PLAIN_SOURCES = {"timeline": "request dates", "links": "download links", "public": "public updates",
                 "packets": "update packets", "followup": "reminder plans", "queue": "drafts waiting for you",
                 "sends": "sent emails"}
REQUEST_KINDS = ("statutory_due", "extension_limit", "expected_window", "followup_draft_due", "overdue",
                 "followup_planned_send")
PURPOSE = "Deadlines, dates agencies gave us and public meetings, day by day."
STYLE = """
.month-nav{display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:.25rem 1rem}
.month-nav strong{font-size:1.05rem}
.agenda h3{font-size:.9rem;letter-spacing:.04em;color:var(--muted);margin:1rem 0 .25rem}
.agenda ul{list-style:none;padding:0;margin:0}
.agenda li{border-left:3px solid var(--mint);padding:.35rem 0 .35rem .8rem;margin:.5rem 0}
.agenda li.late{border-color:var(--coral)}
.agenda li>span{display:block}.agenda .when{font-weight:700}
.agenda details{font-size:.9rem}
#calendar-month table{font-size:.82rem;table-layout:fixed}#calendar-month td{height:3.2rem}
#calendar-month td span{display:block;line-height:1.2;color:var(--muted)}
#calendar-month td.today{background:#e3f5ef}
"""


def _short(day):
    return "%s %d" % (day.strftime("%b"), day.day)


# AGE-3184 census of main 12-17 (throwaway copy, GET only): the month grid's Dec 28 read "Answer due Answer due", two
# requests' dates as the same words twice. A day says each kind once, with how many when there is more than one.
PLURAL_KINDS = {"statutory_due": "%d answers due", "extension_limit": "%d latest dates if they take more time",
                "expected_window": "%d dates they gave us", "followup_draft_due": "%d reminder drafts due",
                "publication_pending": "%d public update decisions due", "link_expiry": "%d download links expire",
                "overdue": "%d past due", "followup_planned_send": "%d follow-ups to send", "meeting": "%d meetings"}


def _day_label(kind, count):
    return PLAIN_KINDS[kind] if count == 1 else PLURAL_KINDS[kind] % count


def _status(e):
    """One plain line for a follow-up's approval state, or a meeting's flags; "" for everything else."""
    label = e["label"]
    if e["kind"] in ("followup_draft_due", "followup_planned_send"):
        if "awaiting your approval" in label:
            return "Waiting for your approval."
        if "delivery unresolved" in label:  # an earlier send may have gone out: never prompt a plain resend
            return ("Approved, but we cannot tell if it already went out. Do not send it again until someone checks "
                    "what happened.")  # letters the console sent left no copy in Sent mail: never point there
        if "send not tracked" in label:  # RETURN #2530: G's own sends are not tracked here, so one is unseen
            return "Approved. You send it yourself. We cannot tell here if it already went out. Check before you send."
        return "Only a draft. Nothing goes out without your approval."
    if e["kind"] == "meeting":
        flags = [text for flag, text in (("(cancelled)", "Cancelled."), ("(time unknown)", "Time not known."),
                                         ("(comment kit staged)", "Comment kit ready.")) if flag in label]
        return " ".join(flags + ["Check the official agenda."])
    return ""


def _who(e):
    """The agency's display name; a bare key (no request named it) reads as words, never as a code."""
    name = cb._name(e)
    return console_layout.words(name) if name and name == e["agency_key"] else (name or "Unknown agency")


def _request_numbers(model):
    """{(agency key, request reference): the request's number on that agency's page} (AGE-3184: a request is named
    by its number there, never by its code). Empty, so no number is shown, when the request list cannot be read.

    An agency with only one request gets no number (AGE-3184 live census 12-15: Calendar and Home said "request 1"
    after every agency, though most have one request; the agency's name already says which)."""
    if (model.get("timeline") or {}).get("state") != "ok":
        return {}
    try:
        out = {}
        for agency in cb.agencies(model):
            numbers = cb.request_numbers(cb.agency_view(model, agency))
            if len(set(numbers.values())) > 1:
                out.update(((agency, ref), number) for ref, number in numbers.items())
        return out
    except (KeyError, TypeError, AttributeError, ValueError):
        return {}


# AGE-3184 census 12-16: each row's Details box showed the engine's own note ("statutory_date_passed: past the
# statutory date on our records; not a legal finding", even for a date the agency gave us), the date type in capitals
# ("an estimate (INFERRED)") and where the engine got it ("timeline overdue mark", "law package bb80c8500caf"). The box
# now says, in words, why the date is there and how sure it is. The .ics file keeps the date type and source, and the
# command-line listing (main) prints all three.
WHY_PASSED = {"statutory_date_passed": "The date the law sets for their answer has passed.",
              "promised_date_passed": "The date they gave us has passed."}
# AGE-3184 census of main 12-16: one request with both dates passed was two "Past due" rows that read the same
# ("Oct 16 Sheriff-Coroner · request 2", then "Oct 30 Sheriff-Coroner · request 2"); the row now names which date it is.
PASSED_WHICH = {"statutory_date_passed": "Answer date set by law", "promised_date_passed": "Date they gave us"}
WHY_START = {"from recorded receipt": "Counted from the day they got our request.",
             "from send date; receipt not recorded": "We have no record of the day they got our request.",
             "receipt/send date not recorded": "We have no record of the day we sent our request or they got it."}
HOW_SURE = {"DATED": "This date is on our records.", "INFERRED": "This date is an estimate.",
            "UNVERIFIED": "This date is not yet checked against the law."}
# The reminder's kind, as the letter's own page says it (console_review).
WHY_REMINDER = {"reminder-no-response": "A reminder that they have not answered our request.",
                "reminder-promised-date": "A reminder about the reply they promised.",
                "formal-notice-no-response": "A formal notice that they have not answered our request."}
LAW = "Gov. Code § 7922.535"


def _why(e):
    """Plain sentences for one date's Details box: why it is on the calendar, then how sure we are of it. Only notes
    this page knows the meaning of are put in words; any other note is left out rather than shown as a code."""
    kind, label, out = e["kind"], e["label"] or "", []
    if kind == "overdue":
        out.append(WHY_PASSED.get(label.split(":", 1)[0], ""))
    elif kind in ("statutory_due", "extension_limit"):
        if kind == "extension_limit":
            out.append("This is the latest day if they take the 14 extra days the law allows.")
        out.append(next((text for start, text in WHY_START.items() if label.endswith("(%s)" % start)), ""))
    elif kind == "followup_draft_due":  # label: "<reminder kind> (pattern silence) — <state>"
        out.append(WHY_REMINDER.get(label.split(" ", 1)[0], ""))
    elif kind == "meeting":  # label: "<body>: <agenda item> - keyword lead, verify on the official agenda (...)"
        body = "%s: " % e["agency"]
        item = label[len(body):].split(" - keyword lead", 1)[0] if label.startswith(body) else ""
        out.append("On the agenda: %s." % item.strip().rstrip(".") if item.strip() else "")
    elif kind == "link_expiry":
        host = re.fullmatch(r"release link on (.+) expires", label)
        out.append("The download link from %s stops working." % host.group(1) if host and host.group(1) != "None" else "")
    if e["basis"] == "COMPUTED":
        out.append("This date is worked out from the public records law (%s)." % LAW if str(e["source"]).startswith(
            LAW) else "This date is worked out from the law.")
    else:
        out.append(HOW_SURE.get(e["basis"], ""))
    return [line for line in out if line]


def _agenda_item(e, numbers, heading_says_kind=False, say_which=False):
    """One date. ``heading_says_kind``: the list's heading already names this kind ("Past due"), so the row does not
    say it again (AGE-3184 live census 12-15: every row under "Past due" read "... · Past due · request 1").
    ``say_which``: the same request has another passed date in this list, so the row says which date this is."""
    number = numbers.get((e["agency_key"], e["request"])) if e["request"] else None
    which = PASSED_WHICH.get((e["label"] or "").split(":", 1)[0]) if say_which and e["kind"] == "overdue" else None
    parts = [_who(e)] + ([] if heading_says_kind else [PLAIN_KINDS[e["kind"]]]) + ([which] if which else []) + (
        ["request %d" % number] if number else [])
    status = _status(e)
    if e["kind"] == "meeting" and "(stale source)" in (e["label"] or ""):
        # RETURN #2530: the old Details label was the only place a stale meeting list showed; say it on the row, in
        # Home's words and order (console_home adds the same sentence before _status there).
        status = "The meeting list may be out of date. " + status
    lines = _why(e) + (["Request reference %s." % e["request"]] if e["request"] else [])
    return ('<li%s><span class="when">%s</span><span>%s</span>%s%s</li>' % (
                ' class="late"' if e["kind"] == "overdue" else "", esc(_short(e["date"])), esc(" · ".join(parts)),
                '<span>%s</span>' % esc(status) if status else "",
                '<details class="tech"><summary>Details</summary>%s</details>' % "".join(
                    "<p>%s</p>" % esc(line) for line in lines) if lines else ""))


def _task(groups, known, partial=False):
    """The one task box: what is past due, due today or next, with one button to that agency's page. ``partial``: some
    dates could not be loaded, so an empty calendar is never called complete."""
    late, today, later, _ = groups
    first = (late or today or later or [None])[0]
    if first is None and partial:
        return ('<section class="task"><h2>Nothing we could load</h2><p>No dates ahead among the ones we could load. '
                'Some dates could not be loaded.</p></section>')
    if first is None:
        return '<section class="task"><h2>Nothing coming up</h2><p>No dates ahead in this window.</p></section>'
    if late:
        # Neutral: a past-due mark can be a promised date missed after the office answered (Terra RETURN on #2274).
        title, line = "Past due", "%d date%s passed." % (len(late), " has" if len(late) == 1 else "s have")
    elif today:
        title, line = "Today", "%d thing%s due today." % (len(today), " is" if len(today) == 1 else "s are")
    else:
        title, line = "Next date", "%s: %s, %s." % (_short(first["date"]), PLAIN_KINDS[first["kind"]], _who(first))
    button = ""
    # The button opens the agency the box names: for one next date that is that entry, or no button (a meeting).
    pool = late or today or [first]
    target = next((e for e in pool if e["kind"] in REQUEST_KINDS and e["agency_key"] in known), None)
    if target is not None:
        button = '<a class="task-primary" href="%s">Open %s</a>' % (esc(cb._agency_href(target)), esc(_who(target)))
    return '<section class="task"><h2>%s</h2><p>%s</p>%s</section>' % (esc(title), esc(line), button)


def _missing(model, notes):
    """Plain names of the date sources that could not be loaded: an unavailable source, a reminder plan that failed
    while it was being read (its source still says ok, RETURN #2280), and meeting files."""
    missing = [PLAIN_SOURCES[k] for k in PLAIN_SOURCES if model.get(k, {}).get("state") == "unavailable"]
    for prefix, name in (("follow-up projection: unavailable", PLAIN_SOURCES["followup"]),
                         ("unavailable (meetings)", "meeting dates")):
        if name not in missing and any(n.startswith(prefix) for n in notes):
            missing.append(name)
    return missing


def no_due_words(count):
    """AGE-3184 census 12-16: "2 open requests have no usable date" left G to guess what "usable" meant. Home and
    the Calendar say it the same way: what we cannot do, for how many."""
    return "We cannot work out when %d open request%s due" % (count, " is" if count == 1 else "s are")


def _banner(model, notes):
    unset = model.get("followup", {}).get("code") == "settings_not_known"
    missing = [name for name in _missing(model, notes) if not (unset and name == PLAIN_SOURCES["followup"])]
    text = ["We could not load the %s, so some dates may be missing." % ", ".join(missing)] if missing else []
    if unset:
        text.append("The reminder settings are not known here, so planned reminders are not on this calendar.")
    text += ["%s, so %s not on this calendar." % (no_due_words(int(m.group(1))),
                                                  "it is" if m.group(1) == "1" else "they are")
             for n in notes if (m := re.match(r"no clock: (\d+) ", n))]
    undated = sum(int(m.group(1)) for n in notes if (m := re.match(r"undated meetings skipped: (\d+) ", n)))
    if undated:  # RETURN #2280: a meeting without a date is said up front, not only in Run details
        text.append("%d meeting%s no date, so %s not on this calendar. Check the official agenda." % (
            undated, " has" if undated == 1 else "s have", "it is" if undated == 1 else "they are"))
    return '<p role="status" class="diag">%s</p>' % esc(" ".join(text)) if text else ""


def render(model, today, first):
    last = date(first.year + (first.month == 12), first.month % 12 + 1, 1) - timedelta(days=1)
    horizon = max(90, (last - today).days)
    items, notes = build(model, today, horizon, since=min(today, first))
    prev, nxt = (first - timedelta(days=1)).replace(day=1), last + timedelta(days=1)
    # A model without a readable request list links no agency (fail closed: no button to a page that may not exist).
    known = {r.get("agency_key") for r in cb._requests(model)} if (model.get("timeline") or {}).get("state") == "ok" \
        else set()
    ordered = sorted(items, key=lambda e: (not (e["kind"] == "overdue" or e["date"] < today), e["date"] != today, e["date"],
                                           e["kind"], e["agency_key"]))
    groups = ([e for e in ordered if e["kind"] == "overdue"],
              [e for e in ordered if e["kind"] != "overdue" and e["date"] == today],
              [e for e in ordered if e["kind"] != "overdue" and e["date"] > today],
              [e for e in ordered if e["kind"] != "overdue" and e["date"] < today])
    out = [console_layout.start("Calendar", "Calendar", task=True, page_style=STYLE),
           '<h1>Calendar</h1><p class="purpose">%s</p>' % esc(PURPOSE), _banner(model, notes), _task(groups, known, bool(_missing(model, notes))),
           '<nav class="month-nav" aria-label="Months"><a href="/calendar?month=%s">&larr; %s</a><strong>%s</strong>'
           '<a href="/calendar?month=%s">%s &rarr;</a></nav>' % (
               prev.strftime("%Y-%m"), prev.strftime("%b %Y"), esc(first.strftime("%B %Y")),
               nxt.strftime("%Y-%m"), nxt.strftime("%b %Y")),
           '<section id="calendar-agenda" class="task-list agenda" aria-label="Calendar agenda" tabindex="-1">',
           '<h2>Dates</h2><p><a href="#calendar-month">Month view</a></p>']
    numbers = _request_numbers(model)
    seen = Counter((e["agency_key"], e["request"]) for e in groups[0] if e["request"])
    twice = {key for key, n in seen.items() if n > 1}
    for title, rows in zip(("Past due", "Today", "Coming up", "Earlier"), groups):
        if rows:
            out.append("<h3>%s</h3><ul>%s</ul>" % (title, "".join(
                _agenda_item(e, numbers, heading_says_kind=title == "Past due",
                             say_which=title == "Past due" and (e["agency_key"], e["request"]) in twice)
                for e in rows)))
    if not ordered:
        out.append("<p>Nothing dated in this window.</p>")
    out += ['</section>',
            '<section id="calendar-month" class="task-list" aria-label="Month grid" tabindex="-1">',
            '<h2>Month view</h2><p><a href="#calendar-agenda">Back to the list of dates</a></p>',
            "<table><caption>%s</caption><thead><tr>%s</tr></thead><tbody>" % (
                esc(first.strftime("%B %Y")), "".join('<th scope="col">%s</th>' % d for d in calendar.day_abbr))]
    for week in calendar.Calendar().monthdayscalendar(first.year, first.month):
        cells = []
        for n in week:
            day = date(first.year, first.month, n) if n else None
            kinds = Counter(e["kind"] for e in items if e["date"] == day)  # first-seen order, as the list
            labels = "".join("<span>%s</span>" % esc(_day_label(kind, count)) for kind, count in kinds.items())
            cells.append("<td%s>%s%s</td>" % (' class="today"' if day == today else "",
                                               "<strong>%d</strong>" % n if day == today else (n or ""), labels))
        out.append("<tr>%s</tr>" % "".join(cells))
    out += ['</tbody></table>', '<p><a href="/calendar.ics">Download these dates for your calendar app</a></p></section>']
    prefix = "follow-up drafting is off for this agency: "
    off = [n[len(prefix):] for n in notes if n.startswith(prefix)]
    # AGE-3184 census 12-16: the code legend (DATED, INFERRED, COMPUTED, UNVERIFIED) explains codes this page shows only
    # inside each date's Technical details, so it is folded there too (cb.about_dates).
    details = ["<p>Calendar apps on a phone cannot subscribe to these dates yet.</p>"]
    details += ["<p>%s</p>" % esc(_plain_note(n)) for n in notes if not n.startswith(prefix) and not _IN_BANNER.match(n)]
    if off:
        details.append("<p>Reminders are off for %d agenc%s: %s.</p>" % (
            len(off), "y" if len(off) == 1 else "ies", esc(", ".join(off))))
    tech = "".join("<p>%s</p>" % esc(n) for n in notes if _IN_BANNER.match(n))
    out.append(cb.about_dates(model, "".join(details), "<p>DATED means a recorded or agency-stated date; INFERRED "
                                                       "means arithmetic or a projection.</p>" + tech))
    return "\n".join(out) + console_layout.END + "\n"


# ---- panel seam and CLI ------------------------------------------------------------------------------

def _packets(project, now):
    """The project's update packets. Their reader makes the lock file where there is none (a backup leaves it out); this
    command writes nothing, so without that file it reads the journal as it stands."""
    if os.path.lexists(os.path.join(project, public_packets.LOCK)):
        return public_packets.pending(project, now)
    rows = public_packets.fold(public_packets._Locked(project).events()).values()
    return [{**public_packets._view(r, now), "request_id": r["packet"].get("request_id"),
             "expires_at": public_packets._iso(r["proposed_ts"] + public_packets.EXPIRY_SECONDS)} for r in rows]


def _project_source(project):
    """What ``records calendar`` asks of the project itself. The pages ask an exported copy, which never has the reminder
    settings (``snapshot``)."""
    return SimpleNamespace(
        snapshot=False,
        queue_rows=lambda: approval_queue.load_queue(project),
        ask_history=lambda: None,  # says whose turn a letter is; no date comes from it
        send_results=lambda: mail_send.results(project, strict=True),
        packets_pending=lambda now: _packets(project, now))


def serve(handler):
    from .admin_panel import SECURITY
    parts = urllib.parse.urlsplit(handler.path)
    if parts.path not in ("/calendar", "/calendar.ics"):
        return False
    now = datetime.now(timezone.utc)
    first = _month(urllib.parse.parse_qs(parts.query).get("month", [None])[0], now.date())
    if first is None:
        handler._fail(400)
        return True
    options = handler.options
    try:
        model = load(options["project"], options["run_id"], now,
                     meetings_dir=getattr(handler.server, "meetings_dir", None), source=options.get("source"))
    except ValueError:
        handler._fail(503)
        return True
    if parts.path == "/calendar":
        handler._send(200, render(model, now.date(), first))
        return True
    data = to_ics(entries(model, now.date()), now).encode("utf-8")
    handler.send_response(200)
    handler.send_header("Content-Type", "text/calendar; charset=utf-8")
    handler.send_header("Content-Length", str(len(data)))
    for k, v in SECURITY:
        handler.send_header(k, v)
    handler.end_headers()
    if handler.command != "HEAD":
        handler.wfile.write(data)
    return True


def main():
    parser = argparse.ArgumentParser(prog="records calendar", description="Read-only calendar; sends nothing.")
    parser.add_argument("--project", required=True)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--ics", help="write the content-limited .ics file here")
    args = parser.parse_args()
    now = datetime.now(timezone.utc)
    try:
        model = load(args.project, args.run_id, now, source=_project_source(args.project))
    except (ValueError, OSError):
        print("calendar_unreadable", file=sys.stderr)
        return 1
    items, notes = build(model, now.date())
    if args.ics:
        fd = os.open(args.ics, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as stream:
            stream.write(to_ics(items, now))
    for e in items:
        print("%s  %s  %s %s  %s (%s; %s)" % (e["date"], KINDS[e["kind"]], e["agency"], e["request"], e["label"], e["basis"], e["source"]))
    for n in notes:
        print("note:", n)
    return 0


if __name__ == "__main__":
    sys.exit(main())
