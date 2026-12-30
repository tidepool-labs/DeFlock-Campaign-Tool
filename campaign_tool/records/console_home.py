"""Read-only console Home. Decisions remain on their existing signed action pages."""
import urllib.parse
from datetime import datetime, timedelta, timezone

from . import console_board as cb, console_oversight as co, console_outstanding, console_standing, public_packets
from .outcomes.reading import esc
from . import approval_anchor_status, console_calendar, console_layout, console_not_working, followup_clock, site_prs

GROUPS = ("request", "follow-up", "send", "site-update", "social-post", "status-line", "packet")
LABELS = ("Requests", "Follow-ups", "Sends", "Site updates", "Social posts", "Public updates", "Packets")
PLAIN_KINDS = {
    "first-request": "First request", "reminder-no-response": "Reminder: no reply",
    "reminder-promised-date": "Reminder: promised date passed",
    "formal-notice-no-response": "Formal notice: no reply", "appeal-denial": "Reply to a refusal",
    "followup-playbook": "Reply to a refusal",
    "reply-extension": "Reply to an extension", "fee-reply": "Reply about fees",
    "followup-missing-records": "Ask for missing records", "next-social-post": "Suggested post",
    "next-site-update": "Suggested site update", "next-followup-probe": "Suggested follow-up",
    "message_link": "Which request a message answers",
    "correspondence-draft": "Letter",  # a letter written for G and imported (draft_import.KIND); live census 12-15
}
# Pages Home links to only when the console was started with their source (AGE-3184: said in words, never by code).
OPTIONAL_PAGES = (("redactions_configured", "/redactions", "Redactions to sign", "redactions to sign"),
                  ("findings_configured", "/findings/review", "Findings to review", "findings to review"))
PAST_DUE_NOTE = "Past due is counted from our records. It is not a legal finding."
# AGE-3184 live census 12-15: Home said "not a legal finding" up to six times (each past-due card, a reminder card,
# Agencies past due, Next 7 days, Waiting on agencies, Where each agency stands). Home now says it once, under
# Agencies past due, whenever the page shows a due date or a day past due.
LEGAL_NOTE = ("Due dates and days past due come from our records and the public records law. "
              "They are not a legal finding.")
NO_REPLY_NOTE = " Counted from our records, not a legal finding."  # kept in decision_rows for other readers
# An earlier send may have gone out. Letters the console sent left no copy in Sent mail, so never point there.
UNCLEAR_SEND = "We cannot tell if it went out. Do not send it again until someone checks what happened."
# Reminder status lines (followup_clock.reminder_status reasons) as G reads them on Home (AGE-3184).
REMINDER_WORDS = {
    "No reminder draft queued": "No reminder drafted yet.", "Request closed": "Request closed.",
    "Reminders are off for this agency (see Settings)": "Reminders are off for this agency (see Settings).",
    "Request needs checking before a reminder can be drafted": "This request needs a check before a reminder can be drafted.",
    "Draft ready": "Reminder draft ready", "Approved": "Reminder approved.", "Rejected": "Reminder turned down.",
    followup_clock.RECORD_FIRST: "A reply arrived. Record it first.",
    followup_clock.CHECK_REPLY_STATUS: "Not clear whether they replied. Check the email first.",
    followup_clock.TIE_PENDING: "A reply may belong to this request. Decide that first.",
    followup_clock.TIE_EVIDENCE_UNAVAILABLE: "Could not check for replies that may belong to this request.",
    followup_clock.TRACKER_ALIAS: "This request is listed twice in our records. Fix that before a reminder.",
}
NEXT = {"next-site-update": ("site-update", "site"), "next-social-post": ("social-post", "social"),
        "next-followup-probe": ("follow-up", "followup")}
HOME_STYLE = """
#approval-anchor,main>p[role=status]{font-size:.9rem;color:var(--muted);margin:.25rem 0}
#decide,#to-send,#home-overview,#not-working{background:var(--card);border:1px solid var(--line);border-radius:1rem;
    padding:.1rem 1rem 1rem;margin-block:1rem}
#decide>h2,#to-send>h2,#home-overview>h2,#not-working>h2{margin:.9rem 0 .5rem;font-size:1.3rem}
.drafts-count{display:flex;align-items:baseline;gap:.5rem;margin:.25rem 0 .75rem;font-weight:650}
.drafts-count strong{font-size:2.4rem;line-height:1;color:var(--ink);background:var(--mint);border-radius:.6rem;
    padding:.15rem .6rem}
.decision-cards{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:.65rem;padding:0;list-style:none}
.decision-cards li{background:var(--paper);color:var(--ink);border:1px solid var(--line);border-radius:.75rem;
    padding:.75rem;overflow-wrap:anywhere}
.decision-cards h3,.decision-cards p{margin:0 0 .35rem}.decision-cards h3{font-size:1.05rem}
#decide .decision-action,#decide .approve-all{display:inline-flex;align-items:center;justify-content:center;
    min-height:48px;max-width:100%;padding:.45rem .9rem;border-radius:.6rem;background:var(--ink);color:var(--cream);
    font-weight:650;line-height:1.25;text-align:center;overflow-wrap:anywhere;text-decoration:none}
#decide .approve-all{margin-bottom:.75rem}
#decide :where(.approve-all~.decision-cards,.decision-cards>li+li) .decision-action{
    background:transparent;color:var(--ink);border:1px solid var(--ink)}
#decide :is(.decision-action,.approve-all):hover{background:#0f3d40;color:var(--cream)}
#decide a:focus-visible{outline-offset:2px}
.agency-cards,.stage-list{display:grid;gap:.5rem;padding:0;margin:.5rem 0;list-style:none}
.agency-cards a{display:grid;gap:.1rem;padding:.65rem .8rem;border:1px solid var(--line);border-left:5px solid var(--coral);
    border-radius:.6rem;background:var(--paper);text-decoration:none}
.agency-cards a:hover{background:#efe6d6}
.stage-list li{display:grid;gap:.1rem;padding:.6rem .8rem;border-radius:.6rem;background:var(--paper);
    border-left:5px solid #c9a227}
#more{margin-block:1.5rem}#more>summary{padding:.75rem 1rem;border:1px solid var(--line);border-radius:.75rem;
    background:var(--card)}
.waiting{padding-left:1.1rem}.waiting li{margin:.5rem 0}
@media(max-width:699px){main h1{margin:.1rem 0 .5rem}.decision-cards{grid-template-columns:minmax(0,1fr)}
    #decide .decision-action,#decide .approve-all{width:100%}}
@media(max-width:360px){.decision-cards li{padding:.5rem;line-height:1.35}}
"""


def load(project, run_id, run_report_path=None, now=None, *, meetings_dir=None, source):
    model = co.load(project, run_id, run_report_path, now, source=source)
    model["approval_anchor"] = approval_anchor_status.from_source(source)  # exported observation, read-only
    calendar = {}
    try:
        calendar = console_calendar.load(project, run_id, model["now"], meetings_dir=meetings_dir, source=source)
        if calendar.get("state") == "unavailable":
            model["calendar"] = co._unavailable(calendar.get("code", "calendar_unreadable"))
        else:
            today = model["now"].date()
            entries = console_calendar.entries(calendar, today, horizon_days=7)
            no_clock = console_calendar.no_clock_count(calendar, today, horizon_days=7)
            missing = console_calendar._missing(calendar, console_calendar.build(calendar, today, horizon_days=7)[1])
            model["calendar"] = {"state": "ok", "no_clock": no_clock, "missing": missing, "rows": sorted(
                (e for e in entries if e["kind"] != "overdue" and today <= e["date"] <= today + timedelta(days=7)),
                key=lambda e: (e["date"], e["kind"]))}
    except Exception:
        model["calendar"] = co._unavailable("calendar_unreadable")
    model["reminders"] = co._unavailable("reminders_unreadable")
    try:
        followup = calendar["followup"]
        known = followup["state"] == "ok"
        if known or followup["code"] == "settings_not_known":
            # Without the settings only what does not depend on them is said (a reply arrived, a closed request).
            settings = followup["settings"] if known else followup_clock._off()
            # Agencies whose reminders are off in Settings, so Home can say it once for a request with no reminder line.
            off = [] if settings.get("invalid") or not known else sorted({
                k for k in (r.get("agency_key") for r in followup["register"].get("requests", []))
                if isinstance(k, str) and followup_clock._setting(settings, k)["autonomy"] != "draft"})
            rows = followup_clock.reminder_status(
                followup["register"], settings, model["queue"]["rows"], as_of=model["now"].date().isoformat())
            model["reminders"] = {"state": "ok", "rows": [r for r in rows if known or r["state"] != "off"],
                                  "off_agencies": off, "settings_known": known}
    except (KeyError, ValueError, TypeError, AttributeError):
        pass
    try:
        board = cb.load(project, run_id, source)
        model["received"] = board["received"]
        model["deadlines"] = board["deadlines"]
        model["refusals"] = board["refusals"]
        model["deadlines"] = board["deadlines"]
        model["refusals"] = board["refusals"]
        model["waiting"] = ({"state": "ok", "rows": waiting_rows(board, model["now"].date()), "reminders": model["reminders"],
                             "received": board["received"]["state"]}
                            if board["timeline"]["state"] == "ok" else dict(board["timeline"]))
    except Exception:
        model["waiting"] = co._unavailable("board_unreadable")
        model["received"] = co._unavailable("board_unreadable")
    try:
        model["packets"] = {"state": "ok", "rows": source.packets_pending(model["now"].timestamp())}
    except public_packets.PacketError as error:
        model["packets"] = co._unavailable(error.code)
    except (OSError, ValueError, KeyError, TypeError):
        model["packets"] = co._unavailable("packets_unreadable")
    model["sends"] = console_calendar.sends_model(source)
    model["mail_offices"] = model["queue"].get("mail_offices", {})
    model["ready_mail"] = model["queue"].get("ready_mail", ())
    model["review_context"] = {r["id"]: source.review_context(r["id"])
                               for r in model["queue"].get("rows", [])}
    model["in_drafts"] = in_drafts_model(model, source)
    return model


def in_drafts_model(model, source):
    """Approved letters waiting in G's Drafts folder for him to send (console_review.waiting_in_drafts)."""
    from . import console_review, mail_drafts, mail_send
    if model["queue"]["state"] != "ok":
        return {"state": "ok", "rows": []}
    try:
        waiting, removed = console_review.waiting_in_drafts(model["queue"]["rows"], source)
        return {"state": "ok", "rows": waiting, "removed": removed,
                "turned_down": console_review.turned_down_in_drafts(model["queue"]["rows"], source)}
    except (mail_drafts.MailDraftError, mail_send.MailSendError, OSError, ValueError, KeyError, TypeError):
        return co._unavailable("in_drafts_unreadable")


def _age(now, made):
    return None if made is None else max(0, int((now.timestamp() - made) // 3600))


def _epoch(value):
    """Finite, in-range numeric epoch -> float; anything else (bool, NaN, inf, text) is unknown."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        datetime.fromtimestamp(value, timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None
    return float(value)


def _overdue(model, agency, request, today):
    marks = []
    if agency and request:
        for req in cb._requests(model):
            if req.get("agency_key") == agency and request in (req.get("request_id"), req.get("ledger_request_id")):
                for mark in req["overdue_marks"]:
                    day = cb._day(mark.get("date"))
                    if mark.get("kind") != "unknown" and day and day <= today:
                        marks.append(((today - day).days, mark["date"], mark.get("kind")))
    return max(marks) if marks else (None, None, None)


def _kind_words(kind):
    """A draft kind as G reads it; a kind with no plain name is read as words, never printed as its code."""
    return PLAIN_KINDS.get(kind) or console_layout.words(kind) or "Draft"


def decision_rows(model, today):
    rows, now = [], model["now"]
    instants = {}

    def add(ident, group, kind, agency, request, why, age, link, source, hours=None, when=None):
        instants[len(rows)] = when
        overdue, day, mark = _overdue(model, agency, request, today)
        rows.append({"id": ident, "kind_group": group, "kind": kind, "agency": agency, "request": request,
                     "what": {"public": "Public update", "packets": "Update packet"}.get(source, _kind_words(kind)), "why": why, "age_hours": age,
                     "overdue_days": overdue, "overdue_date": day, "overdue_kind": mark,
                     "hours_left": hours, "link": link, "source": source})

    unclear = {(r["queue_id"], r.get("revision")) for r in model["sends"].get("rows", [])
               if r.get("state") in ("unknown", "attempt")}
    for row in model["queue"].get("rows", []):
        kind, ident = row["kind"], row["id"]
        if ident in model.get("mail_offices", {}):
            row = dict(row, agency_id=model["mail_offices"][ident][0])
        made = co._parse_ts(row.get("created_at"))
        when = made.timestamp() if made else None
        age = _age(now, when)
        evidence = row.get("evidence") or {}
        why = evidence.get("why") or " ".join(str(evidence.get(k) or "") for k in ("clock_kind", "clock_date")).strip()
        if kind in (*followup_clock.REMINDERS, followup_clock.NOTICE) and evidence.get("clock_date"):
            day = evidence["clock_date"]
            label = "DATED" if evidence.get("clock_kind") == "promised" else "UNVERIFIED"
            for req in cb._requests(model):
                if (req.get("agency_key"), req.get("request_id")) == (row["agency_id"], row["request_id"]) and label != "DATED":
                    label, _, _ = cb.computed_clock(model, req, "determination_due", day)
            why = _no_reply(day, label)
        if row["status"] == "pending":
            group, _ = NEXT.get(kind, ("request" if kind in ("first-request", "message_link") else "follow-up", None))
            link = "/review?id=" + urllib.parse.quote(ident, safe="")
            add(ident, group, kind, row["agency_id"], row["request_id"], why or "Draft awaiting decision", age, link, "queue", when=when)
        elif row["status"] == "approved" and kind not in NEXT and kind != "message_link" and (ident, row["revision"]) in unclear and not row.get("letter"):
            add(ident, "send", kind, row["agency_id"], row["request_id"], UNCLEAR_SEND, age,
                "/review?id=" + urllib.parse.quote(ident, safe=""), "sends", when=when)
    public = model["public"]
    for line in public.get("lines", []):
        if line["state"] != "holding" and not (line["state"] == "proposed" and public.get("switch") == "OFF"):
            continue
        hours = max(0, int((line["hold_until"] - now.timestamp()) // 3600)) if line["state"] == "holding" else None
        event = line.get("event") or {}
        why = "%s %s %s" % (line.get("template", ""), event.get("type", ""), event.get("date", ""))
        when = _epoch(line.get("proposed_at"))
        add(line["id"], "status-line", line["state"], line["agency_key"], line.get("request_id"), why,
            _age(now, when), "/public-updates", "public", hours, when)
        rows[-1]["what"] = _public_what(event)
    for packet in model["packets"].get("rows", []):
        if packet["status"] != "proposed":
            continue
        made = co._parse_ts(packet.get("proposed_at"))
        when = made.timestamp() if made else None
        add(packet["id"], "site-update" if packet["kind"] == "site_update" else "packet", packet["kind"],
            packet["agency_key"], packet["request_id"], "%s %s" % (packet["source"], packet["request_id"]),
            packet["age_hours"], "/packets", "packets", packet["hours_to_expiry"], when)

    # Newest first by exact creation instant (not the rounded display age); unknown last; ties by id, source.
    order = sorted(range(len(rows)), key=lambda i: (instants[i] is None, -(instants[i] or 0),
                                                     rows[i]["id"], rows[i]["source"]))
    return [rows[i] for i in order]


def waiting_rows(board, today):
    requests = {(r.get("agency_key"), r.get("request_id")): r for r in cb._requests(board)}
    rows, seen = [], set()
    for row in cb.board_rows(board, today):
        key = (row["agency_key"], row["request_id"])
        if key in seen or not (cb.keep(row, "waiting") or cb.keep(row, "overdue")):
            continue
        seen.add(key)
        request = requests[key]
        asked = [cb._day(e.get("date")) for e in cb._live(request) if e["type"] == "sent"]
        marks = [cb._day(m.get("date")) for m in request["overdue_marks"] if m.get("kind") != "unknown"]
        marks = [d for d in marks if d and d <= today]
        since = min(marks) if marks else None
        rows.append(row | {"asked": min((d for d in asked if d), default=None),
                           "due_day": cb._day(row["due"]), "since": since,
                           "days": (today - since).days if since else None})
    return sorted(rows, key=lambda r: (not bool(r["overdue"]), -(r["days"] or 0),
                                      r["due_day"] is None, r["due_day"] or today,
                                      r["agency_key"] or "", r["request_id"] or ""))


def _days(count):
    return "%d day%s" % (count, "" if count == 1 else "s")


def _full_day(day):
    return "%s, %d" % (console_calendar._short(day), day.year)


def _public_what(event):
    """A public update card's title (AGE-3184): what it reports and when, never its template code or an ISO date:
    "Public update: Request sent, Nov 4, 2026". The exact words that would post are on /public-updates."""
    day = cb._day(event.get("date"))
    kind = event.get("type")
    what = cb.EVENT_WORDS.get(kind) if isinstance(kind, str) else None
    return "Public update%s, %s" % (": " + what if what else "", _full_day(day) if day else "date not known")


def _no_reply(day, label):
    """A reminder's reason in words (AGE-3184): the date in words and how its due date was set, never the label code."""
    parsed = cb._day(day)
    return "No reply since %s. Due date: %s.%s" % (
        _full_day(parsed) if parsed else day,
        console_calendar.PLAIN_BASIS.get(label) or "how this date was set is not known", NO_REPLY_NOTE)


REMINDERS_OFF = REMINDER_WORDS["Reminders are off for this agency (see Settings)"]


def _reminder_notes(r, today, reminders):
    """The reminder lines for one waiting request, in words (HTML-escaped; a drafted one links to its review)."""
    notes = []
    for reminder in reminders.get("rows", []):
        if (reminder["agency_key"], reminder["request_id"]) != (r["agency_key"], r["request_id"]):
            continue
        reason = reminder["reason"]
        day = cb._day(reason[len("Reminder due "):]) if reason.startswith("Reminder due ") else None
        text = esc("Reminder due %s." % _when(day, today) if day else REMINDER_WORDS.get(reason, reason))
        if reminder["state"] == "drafted":
            text += ' - <a href="/review?id=%s">Review</a>' % esc(urllib.parse.quote(reminder["queue_id"], safe=""))
        notes.append(text)
    if reminders["state"] != "ok":
        notes = ["Reminder status not known."]
    return notes


def _due_how(r):
    """How a waiting request's due date was set, in words; "" for a date we have on record."""
    basis = cb.BASIS_WORD.get(r["basis"])
    return "" if basis == "DATED" else (console_calendar.PLAIN_BASIS.get(basis) or "how this date was set is not known")


def _only_promise(r):
    """True when the one kind of date that passed is the date the agency gave (they may have answered already), and no
    due date of theirs is marked not known."""
    return set(r.get("late_kinds") or ()) == {"promised_date_passed"} and not r.get("clock_unknown")


def _shows_due(r, today):
    """Whether a waiting row shows its answer due date. AGE-3184 census 12-15: a row read "Past due 29 days, since
    Nov 17 / Answer was due Aug 10, 2026" when only the date the agency gave had passed; the answer due date was not
    what made it late, so beside the past-due line it read as a contradiction. Such a row leaves a passed answer due
    date out (the agency page keeps every date); a future one stays. A request they answered, now waiting on our
    follow-up, has no answer due (AGE-6489)."""
    if r.get("answered") and not r["overdue"]:
        return False
    return bool(r["due_day"]) and not (r["overdue"] and _only_promise(r) and r["due_day"] < today)


def _waiting_item(r, today, numbers, notes, how_said=False):
    """One request waiting on an agency in plain words: who, which request, where it stands, then its dates.

    AGE-3184 live 12-15: each row read "Past due 127 days, since Aug 10 / Sent date not known · Answer was due
    Aug 10, 2026 (an estimate)". An unknown send day is left out (as on the Agencies list), and a due date that is
    the past-due day already shown keeps only how it was set ("Due date: an estimate"). ``how_said``: the list
    already says once how every due date was set, so the row does not."""
    number = numbers.get((r["agency_key"], r["request_id"]))
    head = '<strong><a href="/agency?agency=%s">%s</a></strong>%s' % (
        esc(urllib.parse.quote(r["agency_key"] or "", safe="")), esc(cb._name(r)),
        " · request %d" % number if number else "")
    if r["overdue"]:
        status = '<span class="overdue">%s</span>' % esc(
            "Past due %s, since %s%s" % (_days(r["days"]), _when(r["since"], today),
                                         ", the date they promised" if _only_promise(r) else "")
            if r["days"] is not None else "Past due")
    elif r.get("answered"):
        status = "They answered before; waiting for their next reply"
    else:
        days = (r["due_day"] - today).days if r["due_day"] else None
        status = esc("Answer due date not known" if days is None else "Answer due today" if days == 0 else
                     "Answer due in %s" % _days(days) if days > 0 else
                     "The answer date has passed, but it is not marked past due yet")
    facts = ["Sent " + _full_day(r["asked"])] if r["asked"] else []
    if _shows_due(r, today):
        how = "" if how_said else _due_how(r)
        if r["overdue"] and r["days"] is not None and r["since"] == r["due_day"]:
            if how:  # the date is already in the past-due line; only how it was set is new
                facts.append("Due date: " + how)
        else:
            facts.append("Answer %s %s%s" % ("was due" if r["due_day"] < today else "due", _full_day(r["due_day"]),
                                             " (%s)" % how if how else ""))
    dates = '<br><span class="muted">%s</span>' % esc(" · ".join(facts)) if facts else ""
    return '<li>%s · %s%s%s</li>' % (head, status, dates, "".join("<br>" + n for n in notes))


def render_waiting(state, today, numbers=None, legal_note=True):
    """Requests waiting on agencies, past due first (AGE-3184: a list that reads on a phone, no codes or date labels).
    ``numbers`` names each request by its number on the agency page; without it no number is shown. Home passes
    ``legal_note=False`` because it says LEGAL_NOTE once for the whole page."""
    out = ['<section id="waiting"><h2>Waiting on agencies</h2>']
    if state["state"] != "ok":
        return "\n".join(out + ['<p role="status">%s</p></section>' % esc(
            console_layout.unavailable_note("Waiting on agencies", state.get("code")))])
    rows = state["rows"]
    reminders = state.get("reminders", {"state": "ok", "rows": []})
    notes = [_reminder_notes(r, today, reminders) for r in rows[:40]]
    # AGE-3184 live 12-15: "Reminders are off for this agency (see Settings)." under all 7 rows. When one line is
    # the only reminder line of every row (reminders off, or their status not known), it is said once under the list.
    once = {esc(REMINDERS_OFF): "Reminders are off for all of these agencies (see Settings).",
            "Reminder status not known.": "Reminder status not known for these agencies."}
    # AGE-3184 census 12-15: the line under 6 of 7 rows; the 7th (a promised date) had no reminder line at all. A row
    # with no line counts as sharing "reminders off" only when Settings has reminders off for its agency too.
    off = set(reminders.get("off_agencies") or ())
    lined = [n for n in notes if n]
    shared = lined[0][0] if len(lined) > 1 and len(lined[0]) == 1 and lined[0][0] in once else None
    if shared and any(n != [shared] if n or shared != esc(REMINDERS_OFF) else r["agency_key"] not in off
                      for r, n in zip(rows, notes)):
        shared = None
    # AGE-3184 live census 12-15: "Due date: an estimate" under 6 of 7 rows, "(an estimate)" on the 7th. When every
    # due date shown was set the same known way, that is said once under the list; any other mix stays on each row.
    hows = {_due_how(r) for r in rows[:40] if _shows_due(r, today)}
    dated = sum(1 for r in rows[:40] if _shows_due(r, today))
    how_once = next(iter(hows)) if dated > 1 and len(hows) == 1 else None
    if how_once not in console_calendar.PLAIN_BASIS.values():  # on-record ("") or not known: nothing to say once
        how_once = None
    if rows:
        out.append('<ul class="waiting">%s</ul>' % "".join(
            _waiting_item(r, today, numbers or {}, [] if shared else n, bool(how_once))
            for r, n in zip(rows[:40], notes)))
    if how_once:
        out.append('<p>Every due date above is %s.</p>' % esc(how_once))
    if shared:
        out.append('<p>%s</p>' % once[shared])
    if rows and not reminders.get("settings_known", True):
        out.append('<p>%s</p>' % esc(console_layout.reason("settings_not_known")))
    if legal_note and any(r["overdue"] for r in rows[:40]):
        out.append('<p class="muted">%s</p>' % PAST_DUE_NOTE)
    if not rows:
        out.append('<p>No requests waiting on agencies.</p>' if state.get("received", "ok") == "ok"
                   else '<p>Not known: the list of records received could not be loaded.</p>')
    if len(rows) > 40:
        out.append('<p>and <a href="/board?filter=waiting">%d more on the Agencies page</a></p>' % (len(rows) - 40))
    return "\n".join(out + ['</section>'])


def timeline_rows(model, today):
    """Per agency: its last three events and the next date we expect, each next date as (day, plain words)."""
    groups = {}
    for request in cb._requests(model):
        groups.setdefault(request.get("agency_key") or "(no key)", []).append(request)
    rows = []
    for key, requests in groups.items():
        events, dates = [], []
        for request in requests:
            for event in cb._live(request):
                if event["type"] == "draft" and event.get("draft_status") in ("cancelled", "expired", "rejected"):
                    continue
                if event not in events:
                    events.append(event)
            if request.get("closed"):
                continue
            clock = request.get("clocks") or {}
            due = clock.get("due")
            day = cb._day(due)
            if day and day >= today and clock.get("state") != "determined":
                extended = clock.get("extended_due") == due
                label, _, _ = cb.computed_clock(model, request, "extension_limit" if extended else "determination_due", due)
                kind = "extension_limit" if extended else "statutory_due"
                dates.append((day, "%s (%s)" % (console_calendar.PLAIN_KINDS[kind],
                                                console_calendar.PLAIN_BASIS.get(label, "how this date was set is not known"))))
            for event in cb._live(request):
                if event["type"] == "promised date":
                    dates += [(day, console_calendar.PLAIN_KINDS["expected_window"]) for value in event.get("new_dates") or []
                              if (day := cb._day(value)) and day >= today]
        events.sort(key=lambda e: (cb._day(e.get("date")) or datetime.min.date(), e["type"]), reverse=True)
        rows.append({"key": key, "agency": next((cb._name(r) for r in requests if r.get("agency")), key),
                     "events": events[:3], "all_events": events,
                     "latest": cb._day(events[0].get("date")) if events else None,
                     "next": min(dates) if dates else None})
    return sorted(rows, key=lambda r: (-(r["latest"] or datetime.min.date()).toordinal(), r["key"]))


def _when(day, today):
    """A date as G reads it: "Oct 20", with the year only when it is not this year."""
    return console_calendar._short(day) if day.year == today.year else _full_day(day)


def _event_words(event, today):
    day = cb._day(event.get("date"))
    what = cb.EVENT_WORDS.get(event["type"]) or console_layout.words(event["type"])
    return "%s: %s" % (_when(day, today) if day else "Date not known", what)


def _latest_words(events, today, limit=3):
    """The latest events as one line. The same thing on the same day is said once with how many times
    ("Dec 8: Something arrived from them, 3 times"), so three identical entries do not fill the line. An event whose
    date is missing or cannot be read never joins: "Date not known" is not a known same day (RETURN #2466)."""
    runs = []
    for event in events:
        words = _event_words(event, today)
        if runs and runs[-1][0] == words and cb._day(event.get("date")) is not None:
            runs[-1][1] += 1
        else:
            runs.append([words, 1])
    return "; ".join(w if n == 1 else "%s, %d times" % (w, n) for w, n in runs[:limit])


def next_step_rows(model, today):
    """The agencies whose next step Home's Next steps says (ours to do, first 9 or 10): render_progress prints them
    and Where each agency stands leaves their step out, so each step is said once on Home (AGE-3184)."""
    if model["timeline"]["state"] != "ok":
        return []
    actions = [r for r in console_standing.agency_rows(model, today, {"state": "absent"}) if r["owner"] in cb.OURS]
    return actions[:9 if _suggested_drafts(model) else 10]


def _suggested_drafts(model):
    return {(r["id"], r["revision"]) for r in model["queue"].get("rows", [])
            if r["status"] == "pending" and r["kind"] in NEXT}


def render_progress(model, today):
    out = ['<section id="timeline"><h2>Latest from each agency</h2>']
    available = model["timeline"]["state"] == "ok"
    if not available:
        out.append('<p role="status">%s</p>' % esc(console_layout.unavailable_note("Timeline", model["timeline"].get("code"))))
    else:
        rows = timeline_rows(model, today)
        for row in rows[:30]:
            events = _latest_words(row["all_events"], today) or "Nothing recorded yet"
            # No next date is simply not said: "Next: not known" on every line told G nothing (AGE-3184).
            expected = " Next: %s, %s." % (_when(row["next"][0], today), row["next"][1]) if row["next"] else ""
            # The office's name is the link to its page: "Full timeline" after every line said the same two words 20
            # times on Home (AGE-3184 census 12-16, a throwaway copy of the live data) and was the smallest thing to tap.
            out.append('<p class="named"><a href="/agency?agency=%s"><strong>%s</strong></a>. %s.%s</p>' % (
                esc(urllib.parse.quote(row["key"], safe="")), esc(row["agency"]), esc(events), esc(expected)))
        if not rows:
            out.append('<p>No agency events recorded.</p>')
    out.append('</section><section id="next"><h2>Next steps</h2>')
    actions = next_step_rows(model, today)
    drafts = _suggested_drafts(model)
    for row in actions:
        # The same plain step the Agencies page shows; a timeline's own wording or a draft-kind code is never printed.
        out.append('<p>%s: %s</p>' % (esc(row["agency"]), esc(cb.plain_step(row["action"], row["owner"])
                                                               if row["action"] else "No next action recorded")))
    if drafts:
        out.append('<p><a href="/next-steps">%d suggested draft%s waiting</a></p>' % (len(drafts), "" if len(drafts) == 1 else "s"))
    if not available:
        out.append('<p role="status">Next steps: not known until the list of requests loads.</p>')
    if model["queue"]["state"] != "ok":
        out.append('<p role="status">%s</p>' % esc(console_layout.unavailable_note("Suggested drafts", model["queue"].get("code"))))
    refusals = model.get("refusals", {"state": "unavailable"})
    count = sum(r["reply"] == "not_drafted" for r in refusals.get("entries", [])) if refusals["state"] == "available" else 0
    if count:
        out.append('<p><a href="/board">%d refusals with no reply drafted</a></p>' % count)
    if available and model["queue"]["state"] == "ok" and not actions and not drafts and not count:
        out.append('<p>No next steps recorded.</p>')
    return "\n".join(out + ['</section>'])


def unavailable_sources(model):
    """Source keys Home reads that could not be loaded (the waiting list repeats the timeline, so it is dropped then)."""
    keys = [k for k in ("timeline", "queue", "public", "packets", "sends", "calendar", "received", "waiting")
            if model.get(k, {}).get("state", "ok") != "ok"]
    return [k for k in keys if not (k == "waiting" and "timeline" in keys)]


# Existing run and draft history shortcuts; monitoring lives on its internal pages.

def _guard(read, *args):
    """A source's (html, link) or None; any fault of that one source leaves it unknown and the others untouched."""
    try:
        return read(*args)
    except Exception:  # noqa: BLE001 - deliberate: a System item must never take Home down or hide its siblings
        return None


def _last_run(options):
    """The newest update in words ("Nov 12, 3:00 AM. Worked.") and its page; None when there is none to read."""
    from . import console_page_runs, console_runs_model
    history = console_runs_model.load_history(options.get("run_report_path"))
    if history["state"] != "ok" or not history["reports"]:
        return None
    report = history["reports"][0]
    finished = datetime.strptime(report["finished_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    text = "%s. %s" % (console_page_runs.when(finished.astimezone(console_page_runs.ZONE)),
                       console_page_runs.summary(report))
    return esc(text), "/run?id=" + urllib.parse.quote(report["run_id"])


def _pending_drafts(queue):
    """The /drafts?state=pending count from the same queue reader and row projection; a fault is unknown, never 0."""
    from . import console_page_drafts
    try:
        if queue.get("state") != "ok":
            return None
        return str(sum(row["state"] == "pending" for row in console_page_drafts._project(queue)))
    except (TypeError, KeyError, ValueError, AttributeError):
        return None


def approval_words(model):
    """The approval check in the words Settings uses (AGE-3184); never the internal anchor or export wording."""
    from . import console_settings
    return console_settings._APPROVALS.get(model.get("approval_anchor"),
                                           console_settings._APPROVALS[approval_anchor_status.UNKNOWN])


def render_system(model):
    drafts = _pending_drafts(model.get("queue") or {})
    # AGE-3184 census 12-17: this line read "Drafts waiting for a decision: 65" under "Nothing needs your decision";
    # the 65 were 5 letters on hold and 60 messages to match, none of them ready for G. Draft history's own words.
    items = (("Last update", model.get("last_run") or (None, "/runs")),
             ("Drafts not decided", (drafts, "/drafts?state=pending")))
    lines = ['<li><a href="%s">%s</a>: %s</li>' % (esc(link), esc(label), "unknown" if value is None else value)
             for label, (value, link) in items]
    lines.append('<li id="approval-anchor">Approvals: %s</li>' % esc(approval_words(model)))
    pages = [(link, label) for flag, link, label, _ in OPTIONAL_PAGES if model.get(flag)]
    lines += ['<li><a href="%s">%s</a></li>' % (link, label) for link, label in pages]
    missing = [words for flag, _, _, words in OPTIONAL_PAGES if not model.get(flag)]
    if missing:
        lines.append("<li>Not set up on this console: %s.</li>" % " and ".join(missing))
    return '<section id="system"><h2>System</h2><ul>%s</ul></section>' % "".join(lines)


def render_overview(overdue, waiting=None, note=None):
    """Agencies past due (AGE-894): one card per agency, most days past due first, each opening its timeline in one
    tap. AGE-3184: the same words as the Agencies page and the waiting list ("Past due"), never shouted. ``note`` is
    Home's one legal note (LEGAL_NOTE), said at the end of this section."""
    end = ('<p class="muted legal-note">%s</p>' % esc(note) if note else "") + "</section>"
    out = ['<section id="home-overview"><h2>Agencies past due</h2>']
    if overdue is None:
        out.append('<p role="status">%s</p>' % esc(
            'Not known which agencies are past due: some request information could not be loaded.'))
        return "".join(out + [end])
    if not overdue:
        out.append('<p>No agency is past due on our records.</p>')
    else:
        agencies = {}
        for row in (waiting or {}).get("rows", []):
            if row["overdue"]:
                agency = agencies.setdefault(row["agency_key"] or "", {"name": row["agency"], "days": row["days"], "count": 0})
                agency["count"] += 1
        out.append('<ul class="agency-cards" role="list">')
        for key, agency in list(agencies.items())[:8]:
            # AGE-3184 live census 12-15: each card said "Past due" twice ("Past due 127 days · 1 request past due")
            # under the heading "Agencies past due". It now says "127 days past due"; the number of requests only when
            # an agency has more than one.
            days = "Past due" if agency["days"] is None else _days(agency["days"]) + " past due"
            count = '<span class="muted">%s</span>' % _requests(agency["count"]) if agency["count"] > 1 else ""
            out.append('<li><a href="/agency?agency=%s"><strong>%s</strong><span class="overdue">%s</span>%s</a></li>'
                       % (esc(urllib.parse.quote(key, safe="")), esc(agency["name"] or key or "Agency not identified"),
                          esc(days), count))
        out.append('</ul>')
    # AGE-3184 live census 12-15: "See all 1 request past due" for a single request; and no link to an empty list
    # under "No agency is past due".
    if overdue:
        out.append('<p><a href="/board?filter=overdue">%s</a></p>' % (
            "See the request past due" if overdue == 1 else "See all %s past due" % _requests(overdue)))
    return "".join(out + [end])


def _status_line(decisions, week, overdue, waiting):
    """Home's first line in words (AGE-3184 live census 12-15: "0 due in the next 7 days", "unknown need your
    decision", "7 waiting on agencies (7 past due)"). A count that could not be read is never a number or "nothing"."""
    if decisions == "unknown":
        first = "We cannot tell what needs your decision"
    elif decisions == "0":
        first = "Nothing needs your decision"
    else:
        first = "%s need%s your decision" % (decisions, "s" if decisions == "1" else "")
    if week == "unknown":
        second = "cannot tell what is due in the next 7 days"
    elif week == "0":
        second = "nothing due in the next 7 days"
    else:
        second = "%s due in the next 7 days" % week
    if overdue is None:
        third = "cannot tell what is waiting on agencies"
    elif not waiting:
        third = "nothing waiting on agencies"
    elif not overdue:
        third = "%d waiting on agencies, none past due" % waiting
    elif overdue == waiting:
        third = "%d waiting on agencies, %spast due" % (waiting, "all " if waiting > 1 else "")
    else:
        third = "%d waiting on agencies (%d past due)" % (waiting, overdue)
    return " · ".join((first, second, third))


def _requests(count):
    return "%d request%s" % (count, "" if count == 1 else "s")


def render_in_drafts(model, agency_names):
    """Approved letters we put in G's Drafts folder and have not seen sent (AGE-3184 census 12-17: Home said "Nothing
    needs your decision" and nothing else about three approved letters placed in his Drafts folder; only each letter's
    own page and one Agencies row said so). Said only when there is one, or when we cannot tell."""
    state = model.get("in_drafts") or {"state": "ok", "rows": []}
    if state["state"] != "ok":
        return ('<section id="to-send"><h2>Check your Drafts folder</h2><p role="status">We cannot tell which approved '
                'letters we put in your Drafts folder.</p></section>')
    rows, down, removed = state["rows"], state.get("turned_down", []), state.get("removed", [])
    if not rows and not down and not removed:
        return ""

    def listed(rows):
        items = []
        for row in rows:
            office = model.get("mail_offices", {}).get(row["id"])
            key = office[0] if office else row["agency_id"]
            name = (office and office[1]) or agency_names.get(key) or console_layout.words(key)
            items.append('<li><a href="/review?id=%s">%s</a></li>' % (esc(urllib.parse.quote(row["id"], safe="")),
                                                                       esc(name or "Agency not identified")))
        return '<ul class="waiting">%s</ul>' % "".join(items)

    # #2576 review: a letter G sent from his mail app shows here until the next mail check sees it (or never, if the
    # mail history cannot be read), so the words never say it is still in Drafts. The Drafts folder itself is the
    # current check: a sent letter is no longer there. AGE-3184 live census 12-18: same facts in fewer words.
    parts = []
    if rows:
        head = ("1 approved letter may still be in your Drafts folder. If it is, send it from your email."
                if len(rows) == 1 else
                "%d approved letters may still be in your Drafts folder. Send any that are still there from your "
                "email." % len(rows))
        parts.append("<p>%s</p>%s" % (esc(head), listed(rows)))
    if down:
        head = ("1 turned-down letter may still be in your Drafts folder. Do not send it; delete it there."
                if len(down) == 1 else
                "%d turned-down letters may still be in your Drafts folder. Do not send them; delete them there."
                % len(down))
        parts.append("<p>%s</p>%s" % (esc(head), listed(down)))
    # #2787 release review: a copy removed from Drafts is not a sent letter, so the letter stays named here.
    if removed:
        head = ("1 approved letter is no longer in your Drafts folder and is not recorded as sent."
                if len(removed) == 1 else
                "%d approved letters are no longer in your Drafts folder and are not recorded as sent." % len(removed))
        parts.append("<p>%s</p>%s" % (esc(head), listed(removed)))
    title = "Check your Drafts folder" if rows or down else "Approved, not sent"
    return '<section id="to-send"><h2>%s</h2>%s</section>' % (title, "".join(parts))


def _mail_check(model):
    checks = model.get("health", {}).get("report", {}).get("checks", [])
    return next((c for c in checks if c.get("check") == "agency_mail"), None)


def render_home(model, token):
    from . import console_page_approve
    today = model["now"].date()
    queue = model["queue"]
    approvals = console_page_approve.pending(queue.get("rows", []), model, today) if queue["state"] == "ok" else []
    approval_order = {row['id']: i for i, row in enumerate(approvals)}
    # S7a carries line metadata only, not a reviewed escalation. Never infer a
    # human decision from a legacy candidate, actor, or pending status.
    rows = [row for row in decision_rows(model, today) if row['kind'] != 'message_link'
            and not (row['source'] == 'queue' and row['kind'] in console_page_approve.MAIL_KINDS
                     and row['id'] not in approval_order)]
    rows.sort(key=lambda row: approval_order.get(row['id'], len(approvals)) if row['source'] == 'queue'
              else len(approvals))
    agency_names = cb.office_names(cb._requests(model))
    missing = unavailable_sources(model)
    decision_count = str(len(rows)) if not {"queue", "public", "packets", "sends"} & set(missing) else "unknown"
    # AGE-3184 census 12-16: with nothing to decide, Home read "Nothing needs your decision" and then, under the
    # heading "Needs you", only drafts on hold that wait on something else. When that list is all the section holds,
    # its heading says what it is ("On hold") and the list's first line is just the count.
    only_held = decision_count == "0" and not approvals and all(
        model[source]["state"] == "ok" for source in ("timeline", "queue", "public", "packets", "sends"))
    blocked = console_page_approve.held_note(queue.get("rows", []), approvals, queue.get("held_mail"),
                                             model.get("mail_offices"), titled=only_held) if queue["state"] == "ok" else ""
    only_held = only_held and bool(blocked)
    # Later letters replaced every draft that waits: nothing is on hold and nothing needs G (census 12-18).
    nothing_held = only_held and console_page_approve.REPLACED_ONLY in blocked
    calendar = model["calendar"]
    week = calendar.get("rows", [])
    known = calendar["state"] == "ok" and "timeline" not in missing  # the calendar is built from the timeline
    no_clock = calendar.get("no_clock", 0) if known else 0
    left_out = "We do not know the %s here" % ", ".join(calendar["missing"]) if known and calendar.get("missing") else ""
    week_count = str(len(week)) if known and (week or not left_out) else "unknown"  # an empty week with a gap is no all-clear
    waiting = model["waiting"]
    overdue = (sum(bool(r["overdue"]) for r in waiting["rows"])
               if waiting["state"] == "ok" and "received" not in missing else None)
    out = ["<h1>Home</h1>"]
    from . import mail_coverage
    mail = _mail_check(model)
    # AGE-3184 live census 12-17 (390 px): "In the last day, 1 email reached What happened more than an hour after it
    # came in" stood red above the status line and pushed "Needs you" off the phone screen. An email off What happened
    # now, or a check that failed, stays on top; a late email already filed, or an old copy of the mail check, is
    # said under the tasks, in the same words.
    mail_now = mail_coverage.needs_you(mail)
    out.append(mail_coverage.banner(mail, show_clear=False) if mail_now else "")
    if missing:
        out.append(console_layout.sources_banner(console_layout.plain(missing)))
    if model.get("approval_anchor") == approval_anchor_status.UNAVAILABLE:
        # Only a state that changes what G should expect is said up here; More detail > System always says it.
        out.append('<p role="status" class="approval-wait">%s</p>' % esc(approval_words(model)))
    out += ['<p role="status">%s</p>' % esc(_status_line(decision_count, week_count, overdue,
                                                         len(waiting["rows"]) if overdue is not None else 0))
           + "".join('<p role="status" class="diag">%s, so the 7-day count may be low.</p>' % esc(why)
                     for why in (left_out, no_clock and console_calendar.no_due_words(no_clock)) if why)]
    letters = console_page_approve.letters_note(queue.get("rows", []), model.get("mail_offices"))
    approved_boxes = [render_in_drafts(model, agency_names),
                      # AGE-3184 live 12-18: letters G approved here and no records update has used yet were on no page.
                      console_page_approve.saved_note(queue.get("rows", []), queue.get("held_mail"),
                                                      model.get("mail_offices")) + letters if queue["state"] == "ok" else ""]
    # AGE-3184 live 390 px after f268d369: "Check your Drafts folder" and its three office links filled the phone
    # screen, and the one letter to approve started under the bottom bar. With something to decide, that comes
    # first and the letters G already approved follow it; with nothing to decide, they stay on top.
    if not rows:
        out += approved_boxes
    out.append('<section id="decide"><h2>%s</h2>' % ("Older drafts" if nothing_held else
                                                     "On hold" if only_held else "Needs you"))
    # AGE-3184 census 12-16: one list read "2 drafts to review" over a "See all 2 approvals" button: one thing, two
    # names, its count twice. The count names the letters as the Approve page does and is never 0 (nothing to approve
    # says so below); the button says what tapping does: the Approve page opens the first letter, then the next.
    if queue["state"] == "ok" and approvals:
        out.append('<p class="drafts-count"><strong>%d</strong> letter%s to approve</p>' % (
            len(approvals), "" if len(approvals) == 1 else "s"))
    # AGE-3184 live census 12-15: "See all 1 approval" and "Follow-ups 1" only repeated the one card below them. The
    # link to the approvals list stays when there is more than one, or when the one approval has no card here; the
    # count by kind stays only when the cards are of more than one kind.
    carded = {row["id"] for row in rows if row["source"] == "queue"}
    if len(approvals) > 1 or (approvals and approvals[0]["id"] not in carded):
        out.append('<a class="approve-all" href="/approve">%s</a>' %
                   ("Start with the first letter" if len(approvals) > 1 else "Open the letter"))
    counts = ["%s %d" % (label, count) for group, label in zip(GROUPS, LABELS)
              if (count := sum(r["kind_group"] == group for r in rows))]
    if len(counts) > 1:
        out.append("<p>" + " · ".join(counts) + "</p>")
    for source in ("timeline", "queue", "public", "packets", "sends"):
        state = model[source]
        if state["state"] != "ok":
            out.append('<p role="status">%s</p>' % esc(console_layout.unavailable_note(*console_layout.plain([source]), state.get("code"))))
    if model["packets"]["state"] == "ok" and not model["packets"]["rows"] and not only_held:
        out.append("<p>No packets pending.</p>")
    if not rows and not blocked:
        # A letter still to send is something G does (Ready to send, above), so Home never says "Nothing needs you".
        to_send = bool(any((model.get("in_drafts") or {}).get(key) for key in ("rows", "turned_down", "removed"))
                       or letters)
        out.append('<p role="status">Cannot tell what needs your decision: the notes above say what could not be loaded.</p>'
                   if decision_count == "unknown" else '<p>Nothing to approve.</p>' if to_send
                   else '<p>All caught up. Nothing needs you.</p>')
    seen, total, dated = {}, {}, False
    numbers = console_calendar._request_numbers(model)  # each request named by its number on the agency page
    for row in rows:
        total[(row["agency"], row["what"])] = total.get((row["agency"], row["what"]), 0) + 1
    # AGE-3184 census 12-16: under "2 letters to approve", each card's first line read just "Letter". When every card
    # is a plain letter to approve, that word only repeats the count line, so the cards leave it out. A card of any
    # other kind (a reminder, a public update) keeps its kind, and so does every card beside it.
    bare = bool(rows) and bool(approvals) and all(
        row["what"] == PLAIN_KINDS["correspondence-draft"] and row["source"] == "queue" and row["id"] in approval_order
        for row in rows)
    if rows:
        out.append('<ul class="decision-cards" role="list">')
    for number, row in enumerate(rows, 1):
        context_id = f"decision-context-{number}"
        what = "" if bare else esc(row["what"])
        key = (row["agency"], row["what"])
        if total[key] > 1:  # identical rows differ only by their link target: say which of several this is (S2-11)
            seen[key] = seen.get(key, 0) + 1
            request = numbers.get((row["agency"], row["request"])) if row["request"] else None
            which = "%sitem %d of %d" % ("request %d, " % request if request else "", seen[key], total[key])
            what += " (%s)" % which if what else which[0].upper() + which[1:]
        if row["overdue_days"] is not None:
            what += '%s<span class="overdue">Past due %s</span>' % (" " if what else "", _days(row["overdue_days"]))
        if row["kind"] in (*followup_clock.REMINDERS, followup_clock.NOTICE) or row["why"] == UNCLEAR_SEND:
            dated |= row["why"].endswith(NO_REPLY_NOTE)
            what += ("<br>" if what else "") + esc(row["why"].removesuffix(NO_REPLY_NOTE))
        if row["source"] == "queue":
            from . import mail_preview
            context = mail_preview.context_html(model.get("review_context", {}).get(row["id"]))
            if context:
                what += '<details><summary>Review details</summary>%s</details>' % context
        office = model.get("mail_offices", {}).get(row["id"]) if row["source"] in ("queue", "sends") else None
        name = (office and office[1]) or agency_names.get(row['agency'], row['agency']) or 'Agency not identified'
        agency = '<a href="/agency?agency=%s">%s</a>' % (
            esc(urllib.parse.quote(row["agency"] or "", safe="")), esc(name)) if row['agency'] else esc(name)
        if office and row["agency"] and row["agency"] not in agency_names:
            agency = '<a href="/asks?agency=%s">%s</a>' % (esc(urllib.parse.quote(row["agency"], safe="")), esc(name))
        href = row['link']
        label = {"sends": "Review delivery", "public": "Review public update", "packets": "Review update packet"}.get(row["source"])
        if row['source'] == 'queue' and row['id'] in approval_order:
            href = '/approve?id=' + urllib.parse.quote(row['id'], safe='')
            label = 'Review and approve'
        if label is None:
            label = {"request": "Review request draft", "site-update": "Review site suggestion",
                     "social-post": "Review post suggestion"}.get(row["kind_group"], "Review follow-up draft")
        link = '<a class="decision-action" href="%s" aria-describedby="%s">%s</a>' % (esc(href), context_id, esc(label))
        # AGE-3184: a bare "2 days" beside "Past due" read as a deadline; say what it counts. An unknown wait is
        # left out rather than printed as "unknown".
        waited = "" if row["age_hours"] is None else "<p>%s</p>" % esc(co._waited(row["age_hours"]).capitalize())
        out.append('<li><h3>%s</h3><div id="%s">%s</div>%s%s</li>' % (agency, context_id, what, waited, link))
    if rows:
        out.append('</ul>')
    # AGE-3184 census 12-16: four held drafts and their reasons stood between "2 drafts to review" and the two
    # letters G can act on. The drafts G can decide come first; the ones on hold follow them.
    if queue["state"] == "ok":
        out.append(blocked)
    waiting_html = render_waiting(waiting, today, numbers, legal_note=False)
    standing_html = console_standing.render_standing(model, today, legal_note=False,
                                                     steps_said=frozenset(r["key"] for r in next_step_rows(model, today)))
    # The one legal note: whenever any part of Home shows a day past due or a due date (#2454 review: also an answer
    # due later than this week on Waiting on agencies, and a next expected date on Latest from each agency).
    waiting_dated = waiting["state"] == "ok" and any(r["overdue"] or r["due_day"] for r in waiting["rows"][:40])
    latest_dated = model["timeline"]["state"] == "ok" and any(r["next"] for r in timeline_rows(model, today)[:30])
    dated = (dated or bool(overdue) or (known and bool(week)) or waiting_dated or latest_dated
             or any('class="overdue"' in part for part in (*out, waiting_html, standing_html)))
    # AGE-894: Home shows three sections (Needs you, Agencies past due, Not working yet); the rest sits under More detail.
    # Live 390 px after b130bdda: that filed late email still read red under the tasks; nothing is left to do, so plain.
    late_mail = "" if mail_now else mail_coverage.banner(mail, show_clear=False, calm=True)
    out.append('</section>')
    if rows:
        out += approved_boxes
    out.extend((render_overview(overdue, waiting, LEGAL_NOTE if dated else None),
                *([late_mail] if late_mail else []),
                console_not_working.render(model.get("not_working", {})),
                '<details id="more"><summary>More detail</summary>', '<section id="week"><h2>Next 7 days</h2>'))
    if calendar["state"] != "ok":
        out.append('<p role="status">%s</p>' % esc(console_layout.unavailable_note("Calendar", calendar.get("code"))))
    elif not known:
        out.append('<p role="status">Next 7 days: not known, because the list of requests could not be loaded.</p>')
    elif not week:
        # AGE-3184: the requests we cannot date are said once, at the top of Home; this line says only what it shows.
        out.append('<p>Nothing due in the next 7 days.</p>' if not (no_clock or left_out) else
                   '<p>Nothing dated in the next 7 days.</p>')
    else:
        out.append('<ul>')
        for entry in week[:20]:
            out.append('<li><a href="/calendar?month=%s">%s</a></li>' % (
                entry["date"].strftime("%Y-%m"), esc(_week_line(entry, numbers))))
        out.append('</ul>')
    out.append('</section>')
    out.append(waiting_html)
    out.append(render_progress(model, today))
    out.append(render_system(model))
    out.append(standing_html)
    out.append(console_outstanding.render_outstanding(model))
    if "site_prs" in model:  # DF2007-09: read from the operator-captured sidecar, never a count of zero when unavailable
        out.append(site_prs.home_card(model["site_prs"]))
    out.append('</details>')
    return console_layout.shell("Home", "\n".join(out), "Home", page_style=HOME_STYLE)


def _week_line(entry, numbers):
    """One date in the next 7 days as G reads it: "Sun, Dec 20 · Alpha PD · Answer due · request 1 · worked out from
    the law", then the calendar's own plain status (a follow-up's approval, a meeting's flags)."""
    number = numbers.get((entry["agency_key"], entry["request"])) if entry["request"] else None
    parts = ["%s, %s" % (entry["date"].strftime("%a"), console_calendar._short(entry["date"])),
             console_calendar._who(entry), console_calendar.PLAIN_KINDS[entry["kind"]]]
    if number:
        parts.append("request %d" % number)
    if entry["basis"] != "DATED" and entry["kind"] != "meeting":
        parts.append(console_calendar.PLAIN_BASIS.get(entry["basis"]) or "how this date was set is not known")
    status = console_calendar._status(entry)
    if entry["kind"] == "meeting" and "(stale source)" in entry["label"]:
        status = "The meeting list may be out of date. " + status
    return " · ".join(parts) + (". " + status if status else "")



def _start_on_letter(handler, model):
    """Choose the view only. Internal Home links and explicit views still open the overview."""
    from . import approval_queue, console_page_approve, mail_coverage

    if (handler.path != "/" or handler.server.decisions_dir is None or handler.server.access_keys is None
            or handler.options["source"].sending or model["approval_anchor"] != approval_anchor_status.OK
            or unavailable_sources(model) or mail_coverage.needs_you(_mail_check(model))):
        return False
    ready = console_page_approve.pending(model["queue"]["rows"], model, model["now"].date())
    return bool(ready) and ready[0]["kind"] == approval_queue.CORRESPONDENCE


def serve(handler):
    options = handler.options
    try:
        model = load(options["project"], options["run_id"], options.get("run_report_path"),
                     meetings_dir=getattr(handler.server, "meetings_dir", None), source=options.get("source"))
    except ValueError:
        return handler._fail(503)
    if _start_on_letter(handler, model):
        from . import console_page_approve
        return console_page_approve.serve(handler)
    model["findings_configured"] = getattr(handler.server, "analysis_root", None) is not None
    model["redactions_configured"] = getattr(handler.server, "flock_store", None) is not None
    model["site_prs"] = site_prs.read(handler)  # independent of the timeline and queue
    model["last_run"] = _guard(_last_run, options)
    model["not_working"] = _guard(console_not_working.load, options.get("run_report_path")) or {"state": "unavailable"}
    handler._send(200, render_home(model, handler.csrf_token()))
