"""One draft's editor; decisions reuse the existing signed approval POSTs."""
import re
import urllib.parse

from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

from . import approval_queue, console_followups, console_journal, console_layout, console_phone, draft_templates, letter_send, mail_drafts, mail_preview, mail_send
from .console_snapshot import COPIED, Delivery, deliveries
from .outcomes.reading import esc
from . import ask_gate, ask_ledger, denial_log, denial_reply_check, followup_clock

READ_ONLY = "This copy of the console is read-only. Decide on the main console."
# AGE-3184: a saved edit not yet in this copy, in the same words as the refusal ("Your edit is still being applied").
EDIT_WAITING = "Your edit is saved and still being applied."
HELD_STATUS = "Not ready to approve yet."
READ_THEN_APPROVE = "Read the letter, then approve it below."  # a pending letter with its Approve button on the page
# Never promises what the next records update does: apply may defer an edit with no reason or refuse it.
LATER = "A later records update may use it or turn it down."
EDIT_STALE = "This page still shows the text from before your edit."
EDIT_REAPPROVE = "Once your edit is used, the earlier approval no longer counts and the new text needs a new approval."
# AGE-3184 census 12-16: Edit draft was a filled dark button like Approve, and came first on the page. Approve stays the
# one filled button; Edit draft keeps its 44 px target as an outlined button.
EDITOR_STYLE = """
main a.draft-editor-link{display:inline-flex;align-items:center;min-height:44px;padding:.5rem .85rem;
    border-radius:.6rem;border:2px solid var(--ink);background:transparent;color:var(--ink);font-weight:650;
    text-decoration:none}
main a.draft-editor-link:hover{background:var(--paper)}
#draft-editor{scroll-margin-top:1rem}#body{resize:vertical}
"""
# AGE-894 phone layout for one draft. Attribute selectors keep element ids out of the stylesheet text, so a page's
# markup (not its CSS) is what says whether a payload or phone control is present.
REVIEW_STYLE = """
.approve-guide{background:#e4f6f2;border:1px solid var(--mint);border-radius:.75rem;padding:.25rem 1rem;margin:.75rem 0}
.approve-guide ol{padding-left:1.25rem;margin:.25rem 0}.approve-guide li{margin:.2rem 0}
pre[id$="-payload"]{max-height:12rem;overflow:auto;font-size:.8rem;background:var(--paper);padding:.5rem .75rem;
    border-radius:.5rem}
section[id^="phone-"]{background:var(--card);border:2px solid var(--ink);border-radius:.75rem;padding:.25rem 1rem 1rem;
    margin:1rem 0}
section[id^="phone-"] pre{max-height:8rem;overflow:auto;font-size:.75rem;color:var(--muted)}
section[id^="phone-"] button{width:100%;min-height:56px;font-size:1.15rem}
a.send-yourself{display:inline-flex;align-items:center;justify-content:center;min-height:52px;padding:.5rem 1.2rem;
    border-radius:.6rem;background:var(--ink);color:var(--cream);font-weight:700;text-decoration:none}
textarea[name=body]{font-size:1rem;line-height:1.5}
"""

CORRESPONDENCE_STYLE = """
.correspondence-calendar{overflow-x:auto;max-width:100%;padding:.5rem 0}
.correspondence-calendar ol{display:flex;align-items:start;min-width:max-content;list-style:none;
    margin:0;padding:0}.correspondence-calendar li{position:relative;min-width:6rem;
    border-top:2px solid var(--mint);padding:.65rem .5rem 0 0;font-size:.85rem}
.correspondence-calendar li::before{content:'';position:absolute;top:-.38rem;left:0;
    width:.6rem;height:.6rem;border-radius:50%;background:var(--ink)}
.correspondence-calendar li.today::before{background:var(--coral)}
.correspondence-editor textarea{min-height:20rem;line-height:1.5}
.letter-task .ask-pair{margin:.35rem 0 .75rem}
.letter-task .envelope{display:grid;grid-template-columns:auto 1fr;gap:.2rem .65rem;margin:.45rem 0;
    padding:.55rem .75rem;background:var(--card);border:1px solid var(--line);border-radius:.6rem;
    font-size:1rem;line-height:1.3}
.letter-task dt{color:var(--muted)}.letter-task dd{margin:0;font-weight:600}
.letter-task label{font-weight:650}.letter-task #body{display:block;margin:.3rem 0 .5rem;line-height:1.5;
    height:clamp(13rem,30vh,28rem);border-color:var(--muted);padding:.75rem}
.save-letter{width:100%;font-size:1.12rem;min-height:56px}
.letter-task #draft-editor-help,.letter-task .correspondence-calendar h2{font-size:.92rem;color:var(--muted)}
.letter-task .correspondence-calendar{margin:0;padding:.35rem 0;direction:rtl}
.letter-task .correspondence-calendar>*{direction:ltr}
.letter-task .correspondence-calendar ol{padding-top:.3rem}
.letter-task .correspondence-calendar li{min-width:5.6rem;padding:.4rem .35rem 0 0;line-height:1.25}
.letter-task .correspondence-calendar li:last-child{min-width:auto}
@media(max-width:58rem){.letter-task #office-history{max-height:24rem;overflow:auto}}
.letter-task .alternate{margin-top:.5rem}
.letter-task .alternate button{background:transparent;color:var(--ink);border:1px solid var(--ink)}
.letter-progress{display:flex;align-items:center;justify-content:space-between;margin:-.5rem 0 .25rem}
.left-count{background:var(--mint);color:var(--ink);border-radius:1rem;
    padding:.12rem .7rem;font-size:.9rem;font-weight:650}
"""


def correspondence_calendar(messages, today):
    """Render dated, request-scoped correspondence and the today marker, in plain words: dates as "Dec 9, 2026"
    (the machine date stays in the time tag), never an ISO date or "Correspondence" (AGE-3184 live census 12-15)."""
    from .console_page_timeline import _day

    events, undated = [], []
    for event in messages or ():
        if event.get('type') not in ('sent', 'received'):
            continue
        day = _day(event.get('date'))
        if day is None:
            undated.append(event['type'])
            continue
        events.append((day, event['type'], False))
    entries = sorted(events + [(today, 'Today', True)], key=lambda item: (item[0], item[2]))
    out = ['<section class="correspondence-calendar" aria-label="Messages about this request">'
           '<h2>Messages about this request</h2>']
    if messages is None:
        out.append('<p>We could not match this letter to one request, so its messages are not shown here.</p>')
    elif not events and not undated:
        out.append('<p>No messages about this request on our records yet.</p>')
    if undated:
        out.append('<p>%s</p>' % ('1 message has no date.' if len(undated) == 1
                                  else '%d messages have no date.' % len(undated)))
    out.append('<ol>')
    for day, kind, is_today in entries:
        label = 'Today' if is_today else ('Sent' if kind == 'sent' else 'Received')
        out.append('<li%s><span>%s</span><br><time datetime="%s">%s</time></li>' % (
            ' class="today"' if is_today else '', label, day.isoformat(), esc(console_layout.day(day))))
    for kind in undated:
        out.append('<li><span>%s</span><br>No date</li>' % ('Sent' if kind == 'sent' else 'Received'))
    return ''.join(out) + '</ol></section>'


def _matching_requests(model, row):
    """Every request on our records that this row's agency and request id point at (0, 1 or more)."""
    from . import console_board

    return [r for r in console_board._requests(model)
            if row['agency_id'] and r.get('agency_key') == row['agency_id'] and row['request_id']
            and row['request_id'] in (r.get('request_id'), r.get('ledger_request_id'))]


def correspondence_context(model, row):
    """Only use a unique request's own non-superseded correspondence events."""
    requests = _matching_requests(model, row)
    if len(requests) != 1:
        return row['agency_id'], None
    request = requests[0]
    messages = []
    for event in request.get('events', []):
        if event.get('superseded'):
            continue
        source = (event.get('source') or {}).get('kind')
        kind = event.get('type')
        if source == 'received_item':
            direction = 'received' if kind != 'promised date' else None
        elif kind in ('sent', 'our follow-up sent'):
            direction = 'sent'
        elif source == 'manual' and kind in ('received', 'acknowledged', 'extension notice', 'determination',
                                               'production', 'denial', 'no records', 'fee estimate'):
            direction = 'received'
        else:
            direction = None
        if direction:
            # Old timeline exports discarded the instant, so their date cannot
            # safely be presented as the Pacific day of a received/sent message.
            day = event.get('correspondence_date') if source in ('received_item', 'outbox_receipt') else event.get('date')
            messages.append({'date': day, 'type': direction})
    return request.get('agency') or row['agency_id'], messages


def correspondence_subtitle(row, model, today, agency, first_letter=False):
    """What the letter is and whether its request is past due, in plain words. Uses the agency page's computed
    past-due value, never a hand-typed date. None when there is nothing useful to say: ``first_letter`` (the office
    has no earlier messages on record) with no request on our records at all. A first letter is not yet a
    request, so it cannot be past due; "We cannot tell if it is past due" only made G wonder (AGE-3184 live 12-15).
    Terra RETURN on #2429: two or more matching requests are not "no request"; the deadline is unresolved, so the
    sentence stays.

    AGE-3184 live census 12-15: a first request that was not past due read "This draft concerns the request to ...;
    the overdue date is unknown on our records", which says it is past due. Now: past due by N days; closed; not past
    due on our records; or we cannot tell (no single matched request, a mark with no usable date or of unknown kind,
    or a deadline that is missing or has passed since the records were last updated).

    Terra RETURN on #2417: past-due marks are made on the day of the records update, so a timeline made before a
    deadline has no mark when viewed after it. "Not past due" is said only when today is on or before the request's
    due date and every date they promised, checked against today, not the update day."""
    from . import console_board, console_home

    # A duplicate request match is not a reliable basis for any deadline claim.
    _, messages = correspondence_context(model, row)
    days = (console_home._overdue(model, row['agency_id'], row['request_id'], today)[0]
            if messages is not None else None)
    kind = (row.get('evidence') or {}).get('followup_kind') or row.get('kind')
    actions = {
        'reminder-no-response': 'This letter reminds %s to answer our request.',
        'reminder-promised-date': 'This letter asks %s about the reply they promised.',
        'formal-notice-no-response': 'This letter reminds %s to answer our request.',
    }
    action = actions.get(kind, 'This letter is about our request to %s.') % agency
    if days is not None:
        return action + ' It is %d %s past due on our records.' % (days, 'day' if days == 1 else 'days')
    if messages is None:
        if kind not in actions and not _matching_requests(model, row):
            # AGE-3184 census 12-16: a new request to an office we had written to before read "This letter is about
            # our request to <office>. We cannot tell if it is past due." No request on our records matches it, so it
            # is not "our request"; the doubt about a due date stays, said as what we know.
            if first_letter:
                return None
            return 'No request on our records matches this letter, so we cannot check a due date.'
        return action + ' We cannot tell if it is past due.'
    request = next(r for r in console_board._requests(model) if r.get('agency_key') == row['agency_id']
                   and row['request_id'] in (r.get('request_id'), r.get('ledger_request_id')))
    marks = request.get('overdue_marks') or []
    if any(not isinstance(m, dict) or m.get('kind') == 'unknown' or not console_board._day(m.get('date'))
           for m in marks):
        return action + ' We cannot tell if it is past due.'
    if request.get('closed') is True:
        return action + ' This request is closed.'
    if _ahead(request, today, console_board._day):
        return action + ' It is not past due on our records.'
    return action + ' We cannot tell if it is past due.'


def _ahead(request, today, day):
    """True only when the request's due date is known and today is on or before it, and so is every date they
    promised or gave in an extension notice, by the latest one (live events only); an unreadable date counts as
    not known."""
    due = day((request.get('clocks') or {}).get('due'))
    if due is None or due < today:
        return False
    latest = None
    for event in request.get('events') or ():
        if event.get('superseded') or event.get('type') not in ('promised date', 'extension notice'):
            continue
        dates = event.get('new_dates') or []
        if not isinstance(dates, list):
            return False
        for value in dates:
            promised = day(value)
            if promised is None:
                return False
            latest = max(latest, promised) if latest else promised
    # As in outcomes/timeline._marks: a promised date counts as passed only when no later one is still ahead.
    return latest is None or latest >= today


RESIDUE = {"edit_placeholder": "[EDIT ME] placeholder left", "draft_heading": "Draft heading left",
           "draft_banner": "Draft banner left", "reviewer_notes": "Notes for the reviewer left",
           "before_sending": "BEFORE SENDING instructions left", "draft_footer": "Template footer left"}
NOT_SENT = "Sending is not set up on this console."
# Never point at Sent mail: letters the console sent left no copy there, so an empty Sent folder proves nothing.
UNRESOLVED = "We cannot tell if it went out. Do not send it again or change it until someone checks what happened."


def approval_label(row, sending=None):
    if row["kind"] in draft_templates.REVIEW_COPY_KINDS:
        return "Approve this copy. Nothing is posted, sent or published."
    if row["kind"] in draft_templates.NEXT_STEP_KINDS:
        return "Approve. Nothing is posted or sent."
    # AGE-3184: the button says what happens and why it is not sent, in words.
    return "Approve. It is not sent." + ("" if sending else " " + NOT_SENT)


def approval_status(row, source, delivery_block=None):
    if row["kind"] in draft_templates.REVIEW_COPY_KINDS:
        return esc("Approved. Nothing is posted, sent or published.")
    if row["kind"] in draft_templates.NEXT_STEP_KINDS:
        return esc("Approved. Nothing is posted or sent.")
    mail = Delivery(source, row)
    result = mail.result
    if result.get("state") == "sent":  # the message id stays in the sent-mail record, not in this line
        return esc("Approved and sent on %s." % _at(result["at"]))
    if result.get("state") in ("attempt", "unknown"):
        return esc(UNRESOLVED)
    if delivery_block:
        return esc(delivery_block)
    placement = mail.sure_copy
    if not placement:
        return "Approved, not sent. We have not seen a copy in your Drafts folder yet."
    if mail_drafts.sent_note(placement):
        return esc(mail_drafts.sent_note(placement))
    if placement.get("state") not in COPIED:
        return esc("Approved, not sent. It is not in your Drafts folder yet (%s)." % console_layout.words(
            placement.get("code") or placement.get("state") or "not placed").lower())
    if placement.get("left_drafts"):
        return "Approved, not sent. The copy we put in your Drafts folder is no longer there."
    # AGE-3184 census 12-16: "Approved, not sent. Sending is off: Sending is not set up on this console." said
    # sending twice and left out the one thing G can use: the copy is in his Drafts folder.
    return esc("Approved, not sent. A copy went to your Drafts folder." + ("" if getattr(source, "sending", None) else " " + NOT_SENT))


def _tech(pairs):
    """A closed Technical details box (AGE-3184): codes and ids kept for checking, out of the words G reads."""
    rows = "".join("<dt>%s</dt><dd>%s</dd>" % (esc(k), esc(v)) for k, v in pairs if v not in (None, ""))
    return '<details class="tech"><summary>Technical details</summary><dl>%s</dl></details>' % rows if rows else ""


def _who(actor):
    """A person or agent name in words; an email address is shown as it is (console_layout.person)."""
    return console_layout.person(actor) or "Unknown"


def _at(stamp):
    """An ISO time in Pacific words ("Dec 13, 2026, 7:03 PM"); anything else is shown as given."""
    try:
        moment = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
        if moment.tzinfo is None:
            raise ValueError("missing timezone")
        local = moment.astimezone(ZoneInfo(mail_send.TZ))
    except (ValueError, TypeError, OverflowError):
        return str(stamp)
    return "%s %d, %d, %d:%s %s" % (local.strftime("%b"), local.day, local.year, local.hour % 12 or 12,
                                     local.strftime("%M"), "AM" if local.hour < 12 else "PM")


def _changes(diff):
    """The edit comparison in words: (how many lines were removed and added, each removed and added line of the
    draft), never the comparison's own markers; None when no line differs. An empty line reads "(an empty line)".

    Only the first two lines are file headers ("--- original", "+++ revision N"); a draft line that itself begins
    "-- " or "++ " reads "--- " or "+++ " once marked as removed or added, so it is a change, not a header."""
    notes = {"\\ No newline at end of file": " (no line break at the end)"}
    items = []
    for number, line in enumerate(diff):
        if (number < 2 and line.startswith(("--- ", "+++ "))) or line.startswith("@@"):
            continue
        if line.startswith("\\ ") and items:
            items[-1][1] += notes.get(line, " (line ending: %s)" % line.partition(": ")[2] if ": " in line else "")
        elif line[:1] in ("-", "+"):
            items.append(["Removed" if line[0] == "-" else "Added", line[1:]])
    if not items:
        return None
    removed = sum(kind == "Removed" for kind, _ in items)
    added = len(items) - removed
    count = ", ".join(part for part in (
        "%d line%s removed" % (removed, "" if removed == 1 else "s") if removed else "",
        "%d line%s added" % (added, "" if added == 1 else "s") if added else "") if part)
    return count, '<ul class="changes">%s</ul>' % "".join(
        "<li><strong>%s:</strong> %s</li>" % (kind, esc(text) if text.strip() else "(an empty line)")
        for kind, text in items)


def export_note(pin):
    """Age of this exact snapshot, not the historical run's as-of date, in plain words (AGE-3184)."""
    from .console_data_age import _ago, _when

    # A key trusted when the records were updated may since have been withdrawn without any new approval or send,
    # so "signature checked" on this page is history, never proof the key is trusted now.
    since = ("It does not show whether this draft was approved or sent since. A signature checked then may no "
             "longer be trusted now.")
    now = datetime.now(timezone.utc)
    try:
        stamp = datetime.fromisoformat(pin.exported_at.replace("Z", "+00:00"))
        if stamp.tzinfo is None:
            raise ValueError("missing timezone")
        if stamp > now:
            raise ValueError("clock skew")
        when = "%s (%s)" % (_when(stamp), _ago(now - stamp))
    except (ValueError, TypeError, AttributeError, OverflowError):
        return ("<p>When these records were last updated is not known, so this page may be out of date. "
                "%s</p>" % since)
    return "<p>This page shows the records as of %s. %s</p>" % (esc(when), since)


def recovery_note(marker):
    if marker == "unavailable":
        text = "We cannot check this approval right now. It has not been turned down."
    elif marker == "untrusted":
        text = "An approval is on record, but the key that signed it may no longer be trusted here."
    else:
        text = "An approval is on record but not checked yet, so no decision can be made here."
    return "<p role=\"status\">%s If the same key is trusted again, the approval may come back without an edit. " \
           "To change the draft instead: edit it, save, wait for the next records update, check it, then approve " \
           "with a current key. Approving or turning it down again cannot replace the saved approval.</p>" % esc(text)


def delivery_context(source, row):
    """All revisions of this identity; unavailable history must not mean unsent."""
    mail, = deliveries(source, [row])
    if mail.sent:  # Draft history's row says the same (console_page_drafts)
        return False, "Already sent%s. A change now cannot call it back, so it is not sent again from here." % (
            " from your mail" if mail.sent == "mail" else "")
    if mail.doubt == "send":
        return False, UNRESOLVED
    if mail.doubt:
        return False, "We cannot tell what happened to the copy in your mailbox. Check it before you change this draft."
    if mail.any_copy:
        return True, "An older copy is still in your Drafts folder. Changing this draft does not change or remove that copy."
    return True, "We have no record of it being sent."


def waiting_in_drafts(rows, source):
    """Two lists from one pass over the histories: the approved letters whose own page says "Approved, not sent. A copy
    went to your Drafts folder.", then those whose page says that copy is no longer there. Unreadable results or copies
    raise, so the caller says it cannot tell, never "nothing to send"."""
    rows = [row for row in rows if row.get("status") == "approved" and not row.get("approval_unverified")
            and row.get("kind") in ask_gate.MAIL]
    waiting, removed = [], []
    for row, mail in zip(rows, deliveries(source, rows)):
        if not mail.sent and not mail.doubt and mail.sure_copy.get("state") in COPIED:
            (removed if mail.sure_copy.get("left_drafts") else waiting).append(row)
    return waiting, removed


def turned_down_in_drafts(rows, source):
    """Turned-down letters with a copy, of any version, that may still be in Drafts and could be sent by mistake. An
    earlier version that was sent does not hide a later copy still lying there."""
    rows = [row for row in rows if row.get("status") == "rejected" and row.get("kind") in ask_gate.MAIL]
    return [row for row, mail in zip(rows, deliveries(source, rows)) if mail.any_copy]


def refusal_panel(project, row, run_id, source):
    if row["kind"] not in ("appeal-denial", "followup-playbook"):
        return ""
    log = denial_log.load(project, run_id, source)
    if log["state"] != "available":
        return '<h2>Refusal being answered</h2><p>Refusal context unavailable; review the source by hand.</p>'
    try:
        register = followup_clock.read_register(project, run_id)
    except (OSError, ValueError, KeyError, TypeError):
        register = None
    requests = (register or {}).get("requests", [])
    ids = {row["request_id"]}
    for request in requests:
        if request["agency_key"] == row["agency_id"] and row["request_id"] in (request["request_id"], request.get("ledger_request_id")):
            ids.add(request["request_id"])
    entries = [r for r in log["entries"] if r["agency_key"] == row["agency_id"] and
               (r["request_id"] in ids or r.get("queue_id") == row["id"])]
    if not entries:
        return ""
    out = ['<section><h2>Refusal being answered</h2>', '<p>%s</p>' % esc(denial_log.LABEL)]
    for entry in entries:
        words = entry.get("agency_words") or {}
        away = entry.get("agency_words_note") == denial_log.NOT_HERE
        quote = words.get("quote", "their words are not available here" if away else "no quote extracted")
        out.append('<h3>%s (%s) · Item %s: %s · %s</h3>' % tuple(esc(str(v)) for v in (
            entry["date"] or "unknown", entry["date_basis"], entry["item_no"] if entry["item_no"] is not None else "whole request",
            entry["item_text"], entry["kind"].replace("_", " "))))
        out.append('<p>%s — page %s; doc %s</p>' % (esc(quote), esc(str(words.get("page", "unknown"))),
                                                        esc(words.get("doc_sha256", "unknown")[:12])))
        out.append('<p>Their citation: %s (UNVERIFIED by us)</p>' % esc(
            "; ".join(entry["agency_citation"]["text"]) or (denial_log.NOT_HERE if away else "none extracted")))
    names = {r["agency"] for r in requests if r["agency_key"] != row["agency_id"]}
    warnings = denial_reply_check.check(row["body"], subject_agency=row["agency_id"], other_agency_names=sorted(names))
    out.append('<h3>Advisory reply warnings</h3><p>Heuristics only; not legal review. Lawyer read recommended.</p><ul>')
    out.extend('<li>Line %s: %s</li>' % (w["line"], esc(w["message"])) for w in warnings)
    out.append('</ul><h3>By-hand checklist (not machine-checked)</h3><ul>')
    for question in ("Their letter names the people responsible for the denial (names and titles)?",
                     "Every withheld item is asked again or deliberately dropped?",
                     "Held documents listed with 'please do not resend'?"):
        out.append('<li>%s</li>' % esc(question))
    return "\n".join(out + ['</ul></section>'])


def machine_reading(row, run_id, source):
    """The selected run's machine reading for this draft's request (FLK-REC-8); a failure is contained here as 'unknown'.
    AGE-3184: G reads it in plain sentences; the raw reading (run, state and route codes) stays in a closed box. With
    no reading for this request the page makes no claim, and only the closed box remains. When the reading loaded
    and simply has no entry for this request (a first letter, or a request with no reply yet), there is nothing to
    read and nothing to check, so the page shows nothing at all (AGE-3184 live census 12-15: every new records
    request read "Computer reading of their reply: not available")."""
    try:
        reading = source.followup_reading(run_id)  # the pinned export's own run, never the draft's older run
    except Exception:
        reading = None
    raw = console_followups.render(reading, row["agency_id"], row["request_id"], draft_run_id=row.get("source_run_id"))
    lines = console_followups.plain(reading, row["agency_id"], row["request_id"], draft_run_id=row.get("source_run_id"))
    if not lines:
        if console_followups.no_entry(reading, row["agency_id"], row["request_id"]):
            return ""
        return '<details class="tech"><summary>Computer reading of their reply: not available</summary>%s</details>' % raw
    return ('<section class="reply-reading"><h2>Their reply, as our computer reads it</h2><ul>%s</ul>'
            '<p class="muted">A computer reading, not a legal finding. Check their reply before you rely on it.</p>'
            '<details class="tech"><summary>Technical details</summary>%s</details></section>' % (
                "".join("<li>%s</li>" % esc(line) for line in lines), raw))


# Never promises what the next records update does: apply may defer a choice (an unreadable store, an older
# revision) and leave it waiting with no reason, or turn it down later (AGE-3184 RETURN at d9e40b6d).
SAVED_WAITING = "Your choice is saved but not used yet. A later records update may use it or turn it down."


def approved_check(count):
    """What happens to letters G approved here, for Home, Approve, Draft history and the letter page alike. Never says
    whether one is in Drafts: the console serves the last copy of the records plus its own saved choices, so a records
    update may already have used the approval and put the letter in Drafts (AGE-3184 RETURN at f1a9f9d9; receipt()
    says the same for the letter just approved). G looks there before he makes another copy."""
    if count == 1:
        return ("A records update checks it before it goes to your Drafts folder. It may be there already, so look "
                "in Drafts before you make another copy.")
    return ("A records update checks each one before it goes to your Drafts folder. Some may be there already, so "
            "look in Drafts before you make another copy.")


# AGE-3184 live 12-18 08:1x: after G approved two letters, each page read "Not ready to approve yet. Your choice is
# saved but not used yet. ..." (the letter check now held them), as if he still had to approve. An approval saved here
# says so first; it promises nothing either way: a not-used note replaces it when a records update turns it down.
APPROVED_WAITING = "You approved this letter. " + approved_check(1)


def saved_status(row, status):
    """The status line (escaped HTML) with a choice saved on this console but not used yet, in words. The draft's own
    status always stays first: a saved choice can still be deferred or refused (a stale revision), so it is never
    promised to take effect. The saved note itself (\"pending apply: edit\", \"not applied: <reason>\") is kept in
    Technical details (saved_tech). A saved approval of a letter is the exception: the letter's own status (\"Not
    ready to approve yet\", \"Read the letter, then approve it below\") would ask G for a decision he has made."""
    note = str(row.get("pending_apply") or "")
    if not note:
        return status
    if note.startswith("not applied"):
        return status + esc(" " + console_layout.not_used(note))
    if note == "pending apply: reject" and row["kind"] in ask_gate.MAIL:
        return esc("You turned this letter down. " + SAVED_WAITING)
    from .console_page_approve import _saved
    if _saved(row):
        return esc(APPROVED_WAITING)
    return status + esc(" " + SAVED_WAITING)


def saved_tech(row):
    return _tech([("Saved choice", row.get("pending_apply"))])


def candidate_url(ident, choice):
    return "/review?id=%s&choice=%s" % (urllib.parse.quote(ident), urllib.parse.quote(choice, safe=""))


# AGE-3184 (G 12-12, plain words): a message we could not match to a request. The person picks the request it answers,
# or says it is not a reply. The codes (message fingerprint, request and agency keys, the signed choice line) stay
# exactly as they are in the signed text and in a closed Technical details box.
TIE_VERDICTS = {"ONE_CANDIDATE": "It may answer one request.", "SEVERAL": "It may answer one of several requests.",
                "NONE": "We could not match it to any request."}
SENDER_KINDS = {"agency_portal": "one agency's records portal", "records_portal": "a records portal several agencies share",
                "agency_mail": "an agency address we have on file", "own_mailbox": "our own mailbox",
                "other": "not an agency or portal we know", "unknown": "a sender we could not identify"}
LINK_TITLE = "Which request does this message answer?"
RELINK_TITLE = "Is this message under the right request?"
# One full-width row per request, so the choice is one big tap (G: big obvious buttons).
LINK_STYLE = """
ul.request-choices{list-style:none;padding:0;margin:.5rem 0}ul.request-choices li{margin:.5rem 0}
ul.request-choices a.request-choice{display:flex;width:100%;min-height:52px;padding:.5rem .9rem;border:2px solid var(--ink);
    border-radius:.6rem;background:var(--card);color:var(--ink);font-weight:650;text-decoration:none}
ul.request-choices a.request-choice:hover{background:var(--mint)}
form label[for=reason]{display:block;margin:.5rem 0 .25rem}form input#reason{width:100%}
"""
LINK_STATUS = {"pending": "Waiting for you.", "approved": "Done. You chose its request.",
               "rejected": "Done. You said it is not a reply"}


def tie_evidence(source, row):
    """The sender + date evidence row bound to this pending tie (C2), or None when it is not available."""
    try:
        found = source.link_evidence(row["id"])
    except (approval_queue.ApprovalQueueError, AttributeError, OSError, ValueError, KeyError, TypeError):
        return None
    if not isinstance(found, dict) or (found.get("decision_id"), found.get("message_sha256")) != (row["id"], row.get("item_id")):
        return None  # stale or another decision's row: never shown as this message's evidence
    return found


def offered(row, candidate):
    """True only when signing this decision for the candidate's request names the same agency/request pair: the pair is
    resolved by the signable-choice validator (the signed choice line), so a stale agency is never shown as offered."""
    request_id, agency_id = candidate.get("request_id"), candidate.get("agency_id")
    try:
        line = approval_queue.message_link_choice_line(row, request_id)
    except approval_queue.ApprovalQueueError:
        return False
    return line == f"choice: {request_id} (agency {agency_id})"


def request_names(project, run_id, source):
    """{(agency key, request id): (agency name or None, day the request was first sent or None)} from this run's request
    timeline, so a choice reads "Caltrans District 5, request sent Nov 5, 2026". {} when it cannot be read: the choices
    still work, each named by its agency key in words."""
    from . import console_board as cb
    try:
        rows = cb._requests(cb.load(project, run_id, source))
    except Exception:  # names only help the reader; a missing or damaged run never takes the decision page down
        return {}
    found = {}
    for r in rows if isinstance(rows, list) else []:
        if not isinstance(r, dict):
            continue
        name = cb.agency_title(r.get("agency"), r.get("agency_key"))
        try:
            sent = cb._sent(r)
        except (KeyError, TypeError, AttributeError, ValueError):
            sent = None
        for request in (r.get("request_id"), r.get("ledger_request_id")):
            if request:
                found.setdefault((r.get("agency_key"), request), (None if name == "Agency requests" else name, sent))
    return found


def _day(value):
    """"Nov 5, 2026" for an ISO day; None when there is none."""
    try:
        day = date.fromisoformat(str(value)[:10])
    except ValueError:
        return None
    return "%s %d, %d" % (day.strftime("%b"), day.day, day.year)


def _pair(c):
    return (c.get("agency_id"), c.get("request_id")) if isinstance(c, dict) else (None, None)


def _shown_sent(pair, names, submitted):
    """The ISO day a choice shows as sent: the run's request timeline first, then the message check's own date."""
    sent = (names or {}).get(pair, (None, None))[1] or submitted
    return str(sent)[:10] if sent else None


def choice_labels(row, evidence=None, names=None):
    """{(agency key, request id): words} for every request this page names: the agency's name (or its key in words) and the
    day the request was sent. Two requests that would read the same get "choice 1", "choice 2"."""
    names = names or {}
    hinted = [c for c in (evidence.get("candidates") or [] if isinstance(evidence, dict) else []) if isinstance(c, dict)]
    dates = {_pair(c): c.get("submitted_date") for c in hinted}
    replaces = row["evidence"].get("replaces") if row["evidence"].get("supersedes") else None
    pairs = []
    for c in ([replaces] + list(row["evidence"].get("candidates") or []) + list(row["evidence"].get("any_request") or [])
              + hinted):
        if _pair(c) != (None, None) and _pair(c) not in pairs:
            pairs.append(_pair(c))
    labels = {}
    for pair in pairs:
        name, sent = names.get(pair, (None, None))
        agency = name or console_layout.words(pair[0]) or "Agency not known"
        sent = _day(_shown_sent(pair, names, dates.get(pair)) or "")
        labels[pair] = "%s, request sent %s" % (agency, sent) if sent else "%s, request with no sent date" % agency
    counts = {}
    for label in labels.values():
        counts[label] = counts.get(label, 0) + 1
    seen = {}
    for pair, label in labels.items():
        if counts[label] > 1:
            seen[label] = seen.get(label, 0) + 1
            labels[pair] = "%s (choice %d)" % (label, seen[label])
    return labels


def _plural(n, one, many):
    return "%d %s" % (n, one if n == 1 else many)


def render_tie_evidence(row, evidence, labels=None, names=None):
    """Read-only hints beside the choice (C2): what the computer found, who sent it and when, and each possible request.
    Nothing here makes a choice or offers one; the person still chooses and signs. "Sent before this message came in"
    is the message check's finding about its own sent date: it is said only when that is the date shown."""
    labels = labels if labels is not None else choice_labels(row, evidence, names)
    out = ['<section id="tie-evidence"><h2>What we know about this message</h2>']
    if not isinstance(evidence, dict) or evidence.get("verdict") not in TIE_VERDICTS:
        out.append("<p>We cannot show what we know about this message yet. It comes with the next records update. You "
                   "can still choose below.</p></section>")
        return "".join(out)
    verdict = TIE_VERDICTS[evidence["verdict"]]
    if evidence.get("not_a_response_candidate"):
        verdict += " It is probably not a reply to a request."
    out.append('<p id="tie-verdict"><strong>%s</strong></p><ul>' % esc(verdict))
    out.append("<li>From: %s, %s</li>" % (esc(evidence.get("sender_domain") or "an address we do not know"),
                                          esc(SENDER_KINDS.get(evidence.get("sender_kind"), SENDER_KINDS["unknown"]))))
    received = evidence.get("received_date")
    out.append("<li>Came in: %s</li>" % esc(_day(received) or received or "date not known"))
    later = evidence.get("later_requests_excluded")
    if isinstance(later, int) and later > 0:
        out.append("<li>We left out %s sent after it came in.</li>" % _plural(later, "request", "requests"))
    missing = evidence.get("contact_agencies_not_in_ledger")
    if isinstance(missing, int) and missing > 0:
        out.append("<li>The sender is an address we have on file for %s with no request in our records yet.</li>"
                   % _plural(missing, "agency", "agencies"))
    out.append("</ul>")
    candidates = [c for c in evidence.get("candidates") or [] if isinstance(c, dict)]
    if candidates:
        out.append('<ul class="tie-candidates">')
        for c in candidates:
            line = labels.get(_pair(c)) or "A request we cannot name"
            if c.get("dated_after_request"):
                checked = str(c.get("submitted_date") or "")[:10] or None
                shown = _shown_sent(_pair(c), names, checked)
                if shown == checked:
                    line += ". Sent before this message came in"
                else:  # the timeline's day is shown; the check compared another day, so it proves nothing here
                    line += (". Our records give two sent dates for it, %s and %s, so we cannot tell if it was sent "
                             "before this message came in" % (_day(shown) or shown, _day(checked) or checked))
            if not offered(row, c):
                line += ". You cannot choose it here"
            out.append("<li>%s.</li>" % esc(line))
        out.append("</ul>")
    out.append("<p>These are hints. Nothing changes until you choose a request and sign.</p></section>")
    return "".join(out)


def render_link(row, token, payload, refusal=None, *, read_only=False, choice=None, withheld=False, phone="", evidence=None,
                names=None):
    """A message_link row, two steps. Step 1 lists the possible requests (links, no signable text). Step 2 (``choice``
    selected, ``payload`` the exact text for that one request) folds that text in a "Text to sign" box above an approve
    form carrying that choice. A selection whose payload is missing (``withheld``) offers "Not a reply" only."""
    from . import admin_panel as ap

    pending = row["status"] == "pending"
    replaces = row["evidence"].get("replaces") if row["evidence"].get("supersedes") else None  # a "Wrong request" fix
    labels = choice_labels(row, evidence, names)
    title = RELINK_TITLE if isinstance(replaces, dict) else LINK_TITLE
    status = LINK_STATUS.get(row["status"], console_layout.words(row["status"]) + ".")
    if row.get("reason"):
        status = "%s: %s" % (status.rstrip("."), row["reason"])
    out = ["<h1>%s</h1>" % esc(title), "<p role=\"status\">%s</p>" % saved_status(row, esc(status))]
    if isinstance(evidence, dict) and evidence.get("verdict") in TIE_VERDICTS:
        came = _day(evidence.get("received_date"))
        out.append("<p>A message from %s came in%s.</p>" % (
            esc(evidence.get("sender_domain") or "an address we do not know"), esc(" on " + came if came else "")))
    elif not isinstance(replaces, dict):
        out.append("<p>A message came in that we could not match to a request.</p>")
    if isinstance(replaces, dict):
        out.append("<p>It is under <strong>%s</strong> now. If you choose another request, that one takes its place from "
                   "the next records update. We keep the old choice and its reasons. Nothing is sent.</p>"
                   % esc(labels.get(_pair(replaces)) or "a request we cannot name"))
    message, field_name, typed = refusal or (None, None, None)
    if message:
        out.append('<p role="alert" class="diag">%s. Nothing was saved or decided.</p>' % esc(message.rstrip(".")))
    candidates = row["evidence"].get("candidates", []) if pending else []
    open_choices = (row["evidence"].get("any_request") or [] if pending and not candidates and not isinstance(replaces, dict)
                    else [])
    if pending:
        out.append(render_tie_evidence(row, evidence, labels, names))
        out.append("<h2>Approve</h2>")
        if payload is None:
            if withheld:
                out.append('<p role="alert" class="diag">%s</p>' % esc(
                    "The words to sign for that request are not ready yet. They come with the next records update. "
                    "You can still say it is not a reply."))
            if open_choices:
                out.append('<p id="open-choice">Nothing links this message to a request. Choose one only if the message '
                           "itself tells you which. If it does not, press Not a reply.</p>")
            links = ['<li><a class="request-choice" href="%s">%s</a></li>' % (
                esc(candidate_url(row["id"], c["request_id"])), esc(labels.get(_pair(c)) or "A request we cannot name"))
                for c in candidates or open_choices if isinstance(c, dict) and "request_id" in c and "agency_id" in c]
            if links:
                out.append('<p>Tap the request this message answers. Next you see the words to sign.</p>'
                           '<ul class="request-choices">')
                out.extend(links)
                out.append("</ul>")
            else:
                out.append("<p>There is no request to choose here. If it is not a reply, say so below.</p>")
        else:
            picked = next((labels[_pair(c)] for c in candidates or row["evidence"].get("any_request") or []
                           if isinstance(c, dict) and c.get("request_id") == choice and _pair(c) in labels),
                          "the request you chose")
            out.append('<p>Your choice: <strong id="selected-choice">%s</strong> (<a href="%s">choose another</a>)</p>' % (
                esc(picked), esc("/review?id=" + urllib.parse.quote(row["id"]))))
            out.append('<details class="tech"><summary>Text to sign</summary><pre id="approval-payload">%s</pre></details>'
                       % esc(payload.decode("utf-8")))
            if read_only:
                out.append("<p>%s</p>" % READ_ONLY)
            else:
                out.append("<p>Sign the words under Text to sign with your approval key and paste the signature below. "
                           "It puts this message under this one request from the next records update. Nothing is sent "
                           "or published.</p>")
                out.append(ap._form("/approvals/approve", token, row["id"], "",
                                    '<input type="hidden" name="choice" value="%s">' % esc(choice) +
                                    '<label for="signature">Your signature over the words in "Text to sign"</label>'
                                    '<textarea id="signature" name="signature" required>%s</textarea>' % esc(
                                        typed if field_name == "signature" else ""),
                                    "Approve: this is the request", back="review"))
                out.append(phone)
        if not read_only:
            out.append("<h2>If it is not a reply</h2>")
            out.append(ap._form("/approvals/reject", token, row["id"], "",
                                '<label for="reason">Why is it not a reply?</label>'
                                '<input id="reason" name="reason" required maxlength="2000" value="%s">' % esc(
                                    typed if field_name == "reason" else ""), "Not a reply", back="review"))
        elif payload is None:
            out.append("<p>%s</p>" % READ_ONLY)
    out.append(_tech([("Saved choice", row.get("pending_apply")), ("Message fingerprint", row.get("item_id")),
                      ("Message as the computer wrote it", row.get("body")),
                      ("Your choice, as signed", approval_queue_line(row, choice) if payload is not None else None)]
                     # each reference under the exact words its choice shows, so two alike stay told apart
                     + [(label + (" (its request now)" if isinstance(replaces, dict) and pair == _pair(replaces) else ""),
                         "%s (agency %s)" % (pair[1], pair[0])) for pair, label in labels.items()]))
    out.append('<p>%s</p>' % console_layout.overview_link('Back'))
    return console_layout.shell(title, "\n".join(out), active="Approvals", page_style=LINK_STYLE)


def approval_queue_line(row, choice):
    """The signed choice line for ``choice``, or None when it cannot be built (shown in Technical details only)."""
    try:
        return approval_queue.message_link_choice_line(row, choice)
    except approval_queue.ApprovalQueueError:
        return None


def letter_form(token, row, action, button, line="", seen=()):
    """One tap on a letter: "Approve this letter" and, with the same fields, the two taps of the button."""
    from . import admin_panel as ap

    return ('<form class="correspondence-editor" method="post" action="%s">'
            '<input type="hidden" name="csrf_token" value="%s">'
            '<input type="hidden" name="id" value="%s">%s'
            '<input type="hidden" name="body" value="%s">%s'
            '<button type="submit"%s>%s</button>%s</form>' % (
                action, esc(token), esc(row["id"]), ap.revision_field(row), esc(row["body"]),
                "".join('<input type="hidden" name="%s" value="%s">' % (name, esc(seen[name])) for name in seen),
                ' style="width:100%"' if row.get("letter") else "", button, "<p>%s</p>" % line if line else ""))


def copy_box(row):
    """The text to copy. It never shares the editable field, which may contain an unsigned change."""
    return ('<p><label for="approved-message">Approved message body</label>'
            '<textarea id="approved-message" rows="12" readonly>\n%s</textarea></p>' % esc(row["body"]))


def _letter_reason(row, review, model, messages, today):
    """One sentence about this request, from the same clock and reading as the full notes."""
    from .console_home import _overdue

    days = _overdue(model, row['agency_id'], row['request_id'], today)[0] if messages is not None else None
    if days is not None:
        return 'This follows up on a request that is %d %s past due on our records.' % (
            days, 'day' if days == 1 else 'days')
    from .console_page_asks import _no_mail_codes

    reason, _ = mail_preview.plain_note(_no_mail_codes((row.get("evidence") or {}).get("why") or ""))
    if reason and len(reason) <= 160 and not re.search(r"[.?!]\s", reason):
        return reason if reason.endswith((".", "?", "!")) else reason + "."
    items = review["items"]
    new = sum(item.get("verdict") == "NEW" for item in items)
    earlier = sum(item.get("verdict") == "FOLLOW-UP" for item in items)
    parts = ["%s %d %s" % (verb, n, one if n == 1 else many) for verb, n, one, many in (
        ("follows up on", earlier, "earlier question", "earlier questions"),
        ("asks", new, "new question", "new questions")) if n]
    return ("This letter " + " and ".join(parts) + "." if parts
            else "Check this request for records and edit the letter if needed.")


def _signed_controls(payload, label, signature, note):
    """Submit the very same body and revision through the existing signed route."""
    return ('<h2>Approve</h2><details class="tech"><summary>Text to sign</summary><pre id="approval-payload">%s</pre>'
            '<p>Sign these exact words with your approval key (<code>ssh-keygen -Y sign -n deflock-approval</code>) '
            'and paste the signature below. The console holds no key and never signs.</p></details>'
            '<p>%s</p><p>Approving does not send or publish anything.%s</p>'
            '<label for="signature">Your signature over the words in "Text to sign"</label>'
            '<textarea id="signature" name="signature">%s</textarea>'
            '<button type="submit" formaction="/approvals/approve">%s</button>' % (
                esc(payload.decode("utf-8")), esc(console_journal.NOTE), note, esc(signature), esc(label)))


def render(project, row, history, preview, token, payload, *, run_id, source, refusal=None,
           journal=False, context=None, pending_rows=(), phone="", queue_header=None,
           review_model=None, today=None, click_available=False, queue_note="", remaining=None):
    from . import admin_panel as ap
    from . import console_page_asks
    from .console_page_approve import MAIL_KINDS, send_yourself

    prior = source.ask_history() if row["kind"] in MAIL_KINDS else None
    office, name = ask_ledger.display_office(prior, row)
    if name is not None:  # AGE-3184: the office as the Agencies list names it (display only; `prior` is not changed)
        from .console_page_facts import list_names
        name = list_names(project, run_id).get(office) or name
    from .console_home import PLAIN_KINDS
    # AGE-3184 census 12-16: a held reply's page was headed "Reply extension for County Sheriff" (the kind code read as
    # words) while Home and Drafts call it "Reply to an extension". The heading uses the same plain kind name.
    kind_words = PLAIN_KINDS.get(row["kind"]) or console_layout.words(row["kind"])
    title = "%s for %s" % (kind_words, name or console_layout.words(office))
    simple = row["kind"] == approval_queue.CORRESPONDENCE and review_model is not None and today is not None
    if simple:
        timeline_row = dict(row, agency_id=office)
        agency, messages = correspondence_context(review_model, timeline_row)
        agency = name or agency
        if agency == office:  # known only by its key: read it as words, as the other headings do
            agency = console_layout.words(office)
        kind = (row.get("evidence") or {}).get("followup_kind")
        # AGE-3184 census 12-16: the heading was the email subject, which the To/Subject lines under the letter say
        # again word for word. The heading says what the page is (a letter, to whom); the subject is said once.
        title = ("Follow-up to " if kind else "Letter to ") + agency
    letter = row.get("letter") or {}  # what the button says and offers here (letter_send.views)
    free = letter_send.undecided(row)
    pending = row["status"] == "pending" and free
    unverified = row.get("approval_unverified")
    decisions = pending and not unverified and ask_gate.eligible(prior, row) and payload is not None
    unsent, delivery = delivery_context(source, row) if row["status"] == "approved" or unverified else (True, "")
    status = approval_status(row, source, None if unsent else delivery) if row["status"] == "approved" else esc(
        "Waiting for you." if pending else "Turned down: " + str(row.get("reason") or ""))
    held = pending and row["kind"] in MAIL_KINDS and not ask_gate.eligible(prior, row)
    if held:
        # AGE-4824: a held letter read "Waiting for you." above a "Draft on hold" box, so G could not tell whether to
        # act or wait. The box just below says why; the status line only says it cannot be approved yet.
        status = esc(HELD_STATUS)
        if console_page_asks.replaced(prior, row):
            # AGE-3184 census 12-17: a replaced draft never goes out; "Not ready to approve yet" read as "wait".
            status = esc(console_page_asks.REPLACED)
    if not unsent and row["status"] != "approved":
        status = esc(delivery)
    if unverified:
        status = esc("An approval is on record, but it cannot be checked now. This is not a new draft.")
    if letter.get("words"):
        status, delivery = esc(letter["words"]), ""
    message, field_name, typed = refusal or (None, None, None)
    # AGE-3184 live census 12-18 (390 px): "Waiting for you." stood over the letter; the one button G presses is under
    # it. When that button is on the page, the status line says what to do.
    one_tap = (simple and decisions and journal and click_available and not row.get("edit_pending")
               and not str(row.get("pending_apply")).startswith("pending"))  # a saved choice comes first
    inline = one_tap and not letter and not source.sending
    in_queue = queue_header is not None
    copy = row["kind"] in draft_templates.REVIEW_COPY_KINDS
    signed = ""
    if decisions and journal and not row.get("edit_pending"):
        label = ("Approve with pasted signature" if phone else "Approve") if in_queue else approval_label(row, source.sending)
        note = " It decides this copy only." if copy else " Check Drafts after you approve." if in_queue else ""
        signed = _signed_controls(payload, label, typed if field_name == "signature" else "", note)
    if one_tap and status == esc("Waiting for you."):
        status = esc(_letter_reason(timeline_row, prior["reviews"][row["id"]], review_model, messages, today)
                     if inline else READ_THEN_APPROVE)
    revise = row["status"] == "approved" and unsent and free
    editable = journal and unsent and (pending or revise)  # a read-only export (no journal) renders no form
    edit_link = ('<a class="draft-editor-link" href="#draft-editor">%s</a>' % (
        "Revise draft" if revise else "Edit draft")) if editable else ""
    out = [queue_note]
    if inline and remaining is not None:
        out.append('<div class="letter-progress"><span class="left-count">%d left</span>%s</div>' % (
            remaining, console_layout.overview_link('All tasks')))
    out.append("<h1>%s</h1><p role=\"status\">%s</p>" % (
        esc(title), status if letter.get("words") else saved_status(row, status)) + saved_tech(row))
    if click_available and letter.get("cancel"):
        out.append(letter_form(token, row, "/review/cancel-send", "Cancel", seen=letter["cancel"]))
    # AGE-3184 one journey (G 12-14: "The email i need to read ... and a big save and approve button"; census 12-16:
    # on a phone the Approve button sat 1,363 px below the letter's end, past the office's history and the message
    # dates). Who it goes to, any warning and the button are built once here; for a letter shown beside its history
    # they follow the letter and its check in the letter's column, otherwise they stay where they were.
    act = ""
    if simple:
        envelope = (esc(preview.get('to') or 'Unknown'), esc(preview.get('subject') or 'Unknown'))
        act = ('<dl class="envelope"><dt>To</dt><dd>%s</dd><dt>Subject</dt><dd>%s</dd></dl>'
               if inline else '<p>To: %s<br>Subject: %s</p>') % envelope
        visible_warnings = [RESIDUE[code] for code in preview['residue']]
        if preview['body_header_lines']:
            visible_warnings.append('The body contains header lines; check the actual headers shown above.')
        if visible_warnings:
            act += '<p role="alert">%s</p>' % esc('; '.join(visible_warnings))
        if click_available and letter.get("send"):
            act += letter_form(token, row, "/review/send", *(
                ("Send a test", "It goes only to your test address. The agency gets nothing.") if letter["send"]["mode"] == "test" else
                ("Send this letter", "It goes out 30 minutes after you tap. You can cancel until then.")), letter["send"])
        if letter.get("copy"):  # after "we cannot tell" the box alone: the words above say when to use it
            act += ("" if letter["state"] == "unknown" else send_yourself()) + copy_box(row)
        if one_tap and not inline:
            # AGE-3184 census of main 6678b5a6 (12-18, throwaway copy, GET only): on the Approve page itself the line
            # under the button said "The Approve page then says whether it got there." The click comes back to Approve
            # (admin_panel.after_approve), so there it says "This page".
            back = "This page" if queue_header is not None else "The Approve page"
            act += letter_form(token, row, "/approvals/edit-click-approve",
                               "Approve only, I send it myself" if letter.get("send") else "Approve this letter",
                               "Approving is for your mail Drafts only. Nothing is sent. %s then says whether it got there." % back)
        elif decisions and not click_available:
            act += '<p>Sign in first to approve with one tap.</p>'
    beside_shown = False  # the letter is already on the page, beside the office's history
    if row["kind"] in MAIL_KINDS:
        # AGE-3184 census of main 12-17: a held letter read "Not ready to approve yet. The reason is just below." over a
        # box headed "Draft on hold", the same news twice. Under that status line the box is headed "Why not yet".
        check = console_page_asks.assessment(prior, row, why=status == esc(HELD_STATUS)) if pending else ""
        # AGE-3184 one journey (persona runs 12-14: the letter "starts below the first screen, after the checks"): a
        # letter ready to approve comes first and its check follows it, before the office's history. A held letter
        # keeps its reason first, right under its status line: the reason is what G must read.
        if held:
            out.append(check)
        if inline:
            # One form and one body, including for the alternate signed submit below.
            # The phone script also guards the editor on a direct /review link.
            out.append('<form class="letter-task" method="post" action="/approvals/edit-click-approve">'
                       '<input type="hidden" name="csrf_token" value="%s">'
                       '<input type="hidden" name="id" value="%s">'
                       '<input type="hidden" name="return" value="review">%s' % (
                           esc(token), esc(row["id"]), ap.revision_field(row)))
            if message and field_name == "body":
                out.append('<p role="alert" class="diag">%s. Nothing was saved or decided.</p>' % esc(message.rstrip(".")))
                message = None
                phone = ""  # The recovered text may differ from the passkey's saved text.
            if messages is not None:
                out.append(correspondence_calendar(messages, today))
            out.append('<div class="ask-pair"><section%s>%s'
                       '<label id="draft-editor" for="body">Draft letter</label>'
                       '<textarea id="body" name="body" rows="12" required aria-describedby="draft-editor-help">\n%s</textarea>'
                       '<p id="draft-editor-help">Edits need a new check before approval.</p>'
                       '<button type="submit" class="save-letter">Save and approve</button>'
                       '<p>For your mail Drafts only. Nothing is sent.</p>'
                       '<details><summary>Check of the saved letter</summary>%s</details>'
                       '<details class="alternate"%s><summary>Approve with a signature instead</summary>%s</details>'
                       '</section>%s</div></form>' % (
                           '' if in_queue else ' id="approve-queue"', act,
                           esc(typed if field_name == "body" else row["body"]), check,
                           ' open' if field_name == "signature" else '', signed,
                           console_page_asks.panel(prior, office, said=check, name=name)))
            edit_link = act = ""
            beside_shown = True
        else:
            pair = console_page_asks.beside(row, prior, edit_link, "" if held else check, said=check,
                                            act="" if held else act, name=name)
            out.append(pair)
            if 'class="ask-pair"' in pair:
                edit_link = ""
                beside_shown = True
                if not held:
                    act = ""
    if simple:
        try:  # the office's history as the draft check reads it (ask_gate.packet: no messages = first contact)
            first_letter = not prior["agencies"][office]["messages"]
        except (TypeError, KeyError):
            first_letter = False  # no history or no confirmed office: not known, so the past-due sentence stays
        subtitle = correspondence_subtitle(timeline_row, review_model, today, agency, first_letter)
        if subtitle and not inline:
            out.append('<p>%s</p>' % esc(subtitle))
        if messages is not None and not inline:
            out.append(correspondence_calendar(messages, today))
        out.append(act)
        # AGE-3184 census 12-16: a held letter opened this box, so its page showed the whole letter a second time in
        # the editor, plus the sources, changes and Turn down (2,773 words before G opened anything; a ready letter's
        # page: 412). When the letter is already shown beside its history (with Edit draft on it), the box stays
        # closed as it does for a ready letter. Without that, it stays open: the editor is the only copy of the text.
        # A refused form always opens it (RETURN #2513): the reason and the typed text are inside it.
        out.append('<details%s><summary>Review notes and other actions</summary>' %
                   (" open" if message or (pending and not decisions and not beside_shown) else ""))
        if inline and subtitle:
            out.append('<p>%s</p>' % esc(subtitle))
    if in_queue:
        out.append(queue_header)
        if decisions and phone and not row.get("edit_pending") and not inline:
            from .console_page_approve import GUIDE
            out.append(GUIDE)
    else:
        out.append(queue_return_link(row))
    out.append(export_note(source.pin))
    if unverified:
        out.append(recovery_note(unverified))
    if row["kind"] in draft_templates.REVIEW_COPY_KINDS + draft_templates.NEXT_STEP_KINDS:
        out.append("<p>Changing this text changes only this decision. It does not undo any email or website use "
                   "so far.</p>")
    if delivery:
        out.append("<p>%s</p>" % esc(delivery))
    if row.get("edit_pending"):
        # AGE-3184 (#2376 RETURN): this copy may be older than the live record, so say only what it can show.
        # A live apply may already have cleared the approval; never claim it is still there.
        note = "%s %s %s" % (EDIT_WAITING, LATER, EDIT_STALE)
        if row["status"] == "approved":
            note += " " + EDIT_REAPPROVE
        out.append('<p role="status">%s</p>' % note)
    if revise or unverified:
        out.append("<p>Saving keeps the original and the earlier approval on record. The changed draft needs a new "
                   "check and a new approval: save, wait for the next records update, then approve it again.</p>")
    if row["status"] == "approved":
        # AGE-3184: who approved and how, in words; the project, update time, version and signature fingerprint
        # are kept for checking in a closed Technical details box.
        proof = row.get("approval_evidence") or {}
        tech = [("Project", source.pin.source_project_id), ("Records update", source.pin.exported_at)]
        if proof.get("click"):
            if unsent and not proof.get("send"):
                out.append("<p>Approved for Drafts placement, not sent. Send it yourself from Drafts.</p>")
            tech = []
        elif proof.get("payload_sha256"):  # AGE-746: a letter approved for Drafts on G's chat approval
            out.append("<p>Approved for the Drafts folder by %s on G's chat approval, with no separate signature. "
                       "Nothing is sent: G sends it from the Drafts folder.</p>" % esc(_who(row.get("approved_by"))))
            tech += [("Chat approval", proof["delegation"]), ("Version approved", proof.get("signed_revision"))]
        elif proof.get("delegation"):  # AGE-2432: a message tie filed on G's batch approval, not a per-item signature
            out.append("<p>Matched to its request by %s on G's batch approval, with no separate signature.</p>"
                       % esc(_who(row.get("approved_by"))))
            tech += [("Batch approval", proof["delegation"]), ("Version", proof.get("revision"))]
        else:
            out.append("<p>Approved by %s. The signature was checked.</p>" % esc(_who(row.get("approved_by"))))
            tech += [("Version signed", proof.get("signed_revision")),
                     ("Signature fingerprint", str(proof.get("signature_sha256"))[:12])]
        if tech:
            out.append(_tech(tech))
    mail = Delivery(source, row)
    # The journal can know about a revision before the served export does.
    manual_handoff = (not letter and row["status"] == "approved" and not unverified and unsent and row["kind"] in MAIL_KINDS
                      and not row.get("edit_pending") and not mail.any_copy)
    if manual_handoff:
        out.append(send_yourself())
        out.append(copy_box(row))
    if (revise and mail.sure_copy.get("state") in COPIED and not mail.copy.get("left_drafts")
            and mail.copy.get("message_id")):
        out.append('<details class="tech"><summary>Technical details</summary><p>%s</p></details>' % console_layout.mail_link(
            mail.copy["message_id"], "Open this copy in your mail"))
    if message:
        out.append('<p role="alert" class="diag">%s. Nothing was saved or decided.</p>' % esc(message.rstrip(".")))
    if edit_link:
        out.append('<p>%s</p>' % edit_link)
    out.append(mail_preview.context_html(context))
    if not in_queue:
        out.append(navigation(row, pending_rows))
    out.append("<dl>")
    # AGE-3184: the envelope in words; the raw address and sender notes (codes such as "placement will be
    # unthreaded") follow in a closed Technical details box.
    mailbox = preview["from_note"] == "set by the Drafts mailbox config"
    header = [] if copy or context is None else [
        ("To", preview["to"] or "Not known yet"),
        ("From", preview["from"] or ("Your Drafts mailbox's address" if mailbox else "Not known yet")),
        ("Subject", preview["subject"] or "Not given"),
        ("Email conversation", "It answers their last email" if preview["threaded"] else
         "It starts a new email conversation"),
        ("Attachments", ", ".join(a["name"] for a in preview["attachments"]) or "None")]
    # AGE-3184: "Who it goes to" above already names the recipient and subject; say each once. The export's
    # context can be older than this live header, so a value that differs stays shown in both places.
    said = {} if context is None or context.get("target") else {
        "To": context.get("recipient") or "Not known yet", "Subject": context.get("subject") or "Not given"}
    header = [(label, value) for label, value in header if said.get(label) != value]
    for label, value in header:
        out.append("<dt>%s</dt><dd>%s</dd>" % (esc(label), esc(value)))
    if copy:
        evidence = row["evidence"]
        for key, value in evidence.get("target", {}).items():
            out.append("<dt>Target %s</dt><dd>%s</dd>" % (esc(key), esc(value)))
        for key, value in evidence.get("correction", {}).items():
            out.append("<dt>Correction %s</dt><dd>%s</dd>" % (esc(key), esc(value)))
        out.append("<dt>Source attachment sha256</dt><dd>%s</dd><dt>Source section</dt><dd>%s</dd>" % (
            esc(evidence.get("source_attachment_sha256")), esc(evidence.get("source_section"))))
        out.append("</dl><h2>Source caveats (review only)</h2><ul>")
        for citation in evidence.get("citations", []):
            out.append("<li>%s</li>" % esc("; ".join("%s: %s" % (k, v if v is not None else "not supplied")
                                                            for k, v in citation.items())))
        out.append("</ul><p>Copy approval cannot create a public packet or automatic next-site-update. "
                   "No mail placement or send is available.</p>")
    else:
        out.append("</dl>")
        if header:
            notes = [("Sender note", preview["from_note"])]
            if not said or str((context or {}).get("reason") or "") != preview["to_note"]:
                notes.insert(0, ("Address note", preview["to_note"]))
            out.append(_tech(notes))
    out.append(refusal_panel(project, row, run_id, source))
    out.append(machine_reading(row, run_id, source))
    warnings = [RESIDUE[code] for code in preview["residue"]]
    if not copy and preview["body_header_lines"]:
        warnings.append("Lines %s: the draft text has its own To, Subject or From lines. The real ones are shown above" %
                        ", ".join(map(str, preview["body_header_lines"])))
    warning_html = ""
    if warnings:
        heading = "h3" if editable else "h2"
        warning_html = f"<{heading}>Warnings</{heading}><ul>" + "".join(
            "<li>%s</li>" % esc(w) for w in warnings) + "</ul>"
    # The initial newline prevents HTML's textarea newline stripping from losing a body newline.
    field = '<label for="body">Draft text</label><textarea id="body" name="body" %s>\n%s</textarea>' % (
        'rows="12" required aria-describedby="draft-editor-help"' if editable else 'rows="28" readonly',
        esc(typed if field_name == "body" else row["body"]))
    if editable and not inline:
        # Keep the editor form open through the signing controls. Both buttons submit
        # this very textarea and revision; Save remains a separate action.
        # AGE-4824: beside the send buttons there is no inline editor, so the one tap for an edited letter sits
        # here. Only where the one-tap approve button shows; the same form and route as inline, nothing is sent.
        help_text = "%s Saving does not approve, send, or publish this draft." % (
            "A changed draft needs a new approval." if revise else "Save your changes before you approve.")
        tap = ""
        if one_tap:
            help_text = "Save and approve is for your mail Drafts only. Nothing is sent. Save edit only saves."
            tap = ('<button type="submit" class="save-letter" formaction="/approvals/edit-click-approve">'
                   'Save and approve</button> ')
        out.append('<form method="post" action="/approvals/edit">'
                   '<input type="hidden" name="csrf_token" value="%s">'
                   '<input type="hidden" name="id" value="%s">'
                   '<input type="hidden" name="return" value="review">%s'
                   '<h2 id="draft-editor" tabindex="-1">Draft editor</h2>%s'
                   '<p id="draft-editor-help">%s</p>%s%s'
                   '<button type="submit">%s</button>' %
                   (esc(token), esc(row["id"]), ap.revision_field(row), warning_html,
                    help_text, field, tap, "Revise; clears approval" if revise else "Save edit"))
    elif inline:
        out.append(warning_html)
    else:
        out.extend((warning_html, field))
    edits = history["edits"]
    # AGE-3184: the changes in words (what was removed and added); fingerprints, version numbers and the exact
    # line-by-line comparison stay in closed Technical details boxes for checking. Only the one-line summary is open:
    # the live page showed every changed line open (1,565 words on one draft), between the editor and the approval.
    out.append("<h2>Changes to this draft</h2>")
    if edits:
        last = edits[-1]
        out.append("<p>Changed %s. Last change by %s on %s.</p>" % (
            "once" if len(edits) == 1 else "%d times" % len(edits), esc(_who(last["actor"])), esc(_at(last["at"]))))
        when = "<ul>%s</ul>" % "".join("<li>Change %d: %s, by %s</li>" % (number, esc(_at(edit["at"])),
                                                                         esc(_who(edit["actor"])))
                                       for number, edit in enumerate(edits, 1))
        changed = _changes(history["diff"])
        if history["diff_truncated"]:
            # Terra RETURN on #2408: the comparison is cut after its first 400 lines, so counts of that start could
            # read as the whole edit (hundreds removed, none added, for a long replacement). Say it is only the start,
            # with no counts, and say so outside the closed box.
            out.append('<p role="status">This change is too long to list in full. The Draft text box above shows the '
                       'whole letter. Read it before you approve.</p><details class="changes-list"><summary>See the '
                       'start of what changed</summary>%s%s<p>Only the first 400 lines of the comparison are listed.'
                       '</p></details>' % (when, changed[1] if changed else ""))
        elif changed:
            out.append('<details class="changes-list"><summary>See what changed: %s</summary>%s%s</details>' % (
                changed[0], when, changed[1]))
        else:
            out.append('<p>The text is now the same as the original.</p><details class="changes-list"><summary>'
                       'When it was changed</summary>%s</details>' % when)
        out.append('<details class="tech"><summary>Technical details</summary><dl><dt>Original fingerprint</dt>'
                   '<dd>%s</dd><dt>Current fingerprint</dt><dd>%s</dd>%s</dl><pre>%s</pre></details>' % (
                       esc(history["original"]["sha256"][:12]), esc(history["current"]["sha256"][:12]),
                       "".join("<dt>Version %s</dt><dd>%s, %s, sha256 %s</dd>" % tuple(
                           esc(edit[k]) for k in ("revision", "at", "actor", "sha256")) for edit in edits),
                       esc("\n".join(history["diff"]))))
    else:
        out.append("<p>Not changed since it was written.</p>")
    evidence = row.get("evidence") or {}
    why = evidence.get("why") or " ".join(str(evidence.get(k) or "") for k in ("clock_kind", "clock_date")).strip()
    raw_limits = evidence.get("limits") or []
    limits = [limit for limit in (raw_limits if isinstance(raw_limits, list) else [raw_limits]) if limit]
    # AGE-3184 (G 12-12, cut text that does not help G act; say each thing once): "Who it goes to and what it is
    # based on" above already gives this reason and these limits in plain words when its copy holds the same ones, so
    # this box is left out then. A differing or missing copy keeps the box. With no reason and no limits at all it
    # only said "Waiting for your decision.", which the status line at the top already says, so it is left out too.
    said_above = isinstance(context, dict) and context.get("why") == why and (context.get("limits") or []) == raw_limits
    if (why or limits) and not said_above:
        out.append("<h2>Why this draft</h2>" + ("<p>%s</p>" % esc(why) if why else ""))
        for limit in limits:
            out.append("<p>%s</p>" % esc(limit))
    if editable and not decisions:
        out.append("</form>")
    # AGE-3184: the exact words to sign stay whole and unchanged, folded in a "Text to sign" box (as on Next steps).
    if decisions and not journal:
        out.append('<h2>Approve</h2><details class="tech"><summary>Text to sign</summary>'
                   '<pre id="approval-payload">%s</pre></details><p>%s</p>' % (esc(payload.decode("utf-8")), READ_ONLY))
    elif decisions and row.get("edit_pending"):
        out.append('<h2>Approve</h2><p role="status">%s %s When the new text shows here, check it and '
                   'approve.</p></form>' % (EDIT_WAITING, LATER))
        if in_queue:
            out.append('<p>Save or discard your edit first. If you already saved it, wait for the next records '
                       'update.</p>')
    elif decisions:
        if not inline:
            out.append(signed + "</form>")
        out.append(phone)
        if in_queue:
            out.append('<p>Nothing is sent. After you approve, the next letter shows here.</p>')
    if pending and not unverified and journal and not in_queue:
        out.append(ap._form("/approvals/reject", token, row["id"], "",
                            (ap.revision_field(row) if row["kind"] == approval_queue.CORRESPONDENCE else "") +
                            '<label for="reason">Why not? (required)</label>'
                            '<input id="reason" name="reason" required maxlength="2000" value="%s">' % esc(
                                typed if field_name == "reason" else ""),
                            "Turn down", back="review"))
    if simple:
        out.append('</details>')
    out.append('<p>%s</p>' % console_layout.overview_link('Back'))
    return console_layout.shell(title, "\n".join(out), active="Approve",
                                page_style=(EDITOR_STYLE if editable else "") + REVIEW_STYLE + console_page_asks.STYLE +
                                (CORRESPONDENCE_STYLE if simple else ""))


def queue_return_link(row):
    from .console_page_approve import MAIL_KINDS, RECORDED

    if row["kind"] in MAIL_KINDS and not row.get("letter") and (row["status"] == "approved" or row.get("pending_apply") in RECORDED):
        return '<p><a href="/approve?done=%s">Check Drafts and continue</a></p>' % esc(row["id"])
    return ""


def navigation(row, rows):
    current = row["id"]
    ids = sorted({r["id"] for r in rows if r["status"] == "pending"})
    nav = '<nav aria-label="Draft navigation">'
    if current in ids:
        index = ids.index(current)
        if row["status"] == "pending":
            nav += '<p>Draft %d of %d</p>' % (index + 1, len(ids))
            if index > 0:
                previous_url = esc("/review?id=" + urllib.parse.quote(ids[index - 1], safe=""))
                nav += '<a href="%s">Previous draft</a> · ' % previous_url
        ids.pop(index)
    all_drafts = console_layout.overview_link('All drafts')
    if not ids:
        return nav + all_drafts + ' · No other drafts wait for you.</nav>'
    ident = next((i for i in ids if i > current), ids[0])
    url = esc("/review?id=" + urllib.parse.quote(ident, safe=""))
    leave = '<a href="%s">Skip for now</a> · ' % url if row["status"] == "pending" else ""
    return nav + '%s<a href="%s">Next draft</a> · %s</nav>' % (leave, url, all_drafts)


def serve(handler):
    from . import admin_panel as ap

    args = urllib.parse.parse_qs(handler.path.partition("?")[2], keep_blank_values=True)
    ids, choices = args.get("id", []), args.get("choice", [])
    if not set(args) <= {"id", "choice"} or len(ids) != 1 or len(choices) > 1 or not ap.DRAFT_ID.fullmatch(ids[0]):
        return handler._fail(400)
    return _show(handler, ids[0], 200, None, choices[0] if choices else None)


def refuse(handler, ident, message, typed, choice=None, *, rows=None, status=400):
    """A refused review form: the review page again with the reason; typed = (field, text) is echoed escaped.
    rows, when given, is the queue read the caller already checked; the page renders that read, not a newer one."""
    if typed is None:
        return _show(handler, ident, status, (message, None, None), choice, rows=rows)
    return _show(handler, ident, status, (message,) + typed, choice, rows=rows)


def _show(handler, ident, status, refusal, choice=None, *, queue_header=None, rows=None, queue_note="", remaining=None):
    from . import admin_panel as ap

    options = handler.options
    project, source = options["project"], options["source"]
    journal = handler.server.decisions_dir is not None
    try:
        if rows is None:
            rows = {r["id"]: r for r in source.queue_rows()}
        if ident not in rows:
            handler._fail(404)
            return True
        row = rows[ident]
        ids = [ident]
        if row["kind"] == draft_templates.MESSAGE_LINK:
            payload, withheld = None, False
            if choice is not None and row["status"] == "pending":
                try:
                    approval_queue.message_link_choice_line(row, choice)  # exactly one candidate, else refused
                except approval_queue.ApprovalQueueError:
                    if status == 200:  # a hand-made link to a missing, duplicate or unknown candidate
                        handler._fail(400)
                        return True
                    choice = None  # a refused form re-renders the choice list
                if choice is not None:
                    try:
                        payload = source.queue_payload(ids[0], choice)
                    except approval_queue.ApprovalQueueError as error:
                        if error.code not in ("link_payloads_missing", "message_link_choice"):
                            raise
                        withheld = True  # an older export: no signable text for this candidate
            phone = (console_phone.section(handler, row, payload, choice)
                     if journal and payload is not None and not row.get("approval_unverified") else "")
            evidence = tie_evidence(source, row) if row["status"] == "pending" else None
            handler._send(status, render_link(row, handler.csrf_token(), payload, refusal,
                                              read_only=not journal, choice=choice, withheld=withheld,
                                              phone=phone, evidence=evidence,
                                              names=request_names(project, options.get("run_id"), source)))
            return True
        if choice is not None and status == 200:  # only a tie is selected by a candidate
            handler._fail(400)
            return True
        history = source.queue_history(ids[0])
        context = source.review_context(ident)
        preview = context["preview"] if context is not None else {
            "to": None, "to_note": mail_preview.REFRESH, "from": None, "from_note": "Not exported",
            "subject": None, "threaded": False, "attachments": [], "residue": [], "body_header_lines": []}
        permitted = row["status"] == "pending" and not row.get("approval_unverified") and (
            row["kind"] not in ask_gate.MAIL or ask_gate.eligible(source.ask_history(), row))
        payload = source.queue_payload(ids[0]) if permitted else None
        phone = (console_phone.section(handler, row, payload, in_queue=queue_header is not None)
                 if journal and payload is not None and not row.get("edit_pending") else "")
        review_model, today = None, None
        if row["kind"] == approval_queue.CORRESPONDENCE:
            from . import console_board
            review_model = console_board.load(project, options["run_id"], source)
            today = ap.parse_as_of(options.get("as_of")).astimezone(ZoneInfo(mail_send.TZ)).date()
        page = render(project, row, history, preview, handler.csrf_token(), payload,
                      run_id=options["run_id"], refusal=refusal, source=source,
                      journal=journal, context=context, pending_rows=rows.values(), phone=phone, queue_header=queue_header,
                      review_model=review_model, today=today, queue_note=queue_note, remaining=remaining,
                      click_available=journal and handler.server.access_keys is not None)
    except (approval_queue.ApprovalQueueError, mail_send.MailSendError, mail_drafts.MailDraftError,
            OSError, ValueError, KeyError, TypeError):
        handler._fail(503)
        return True
    handler._send(status, page)
    return True
