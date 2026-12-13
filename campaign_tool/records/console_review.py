"""One draft's editor; decisions reuse the existing signed approval POSTs."""
import urllib.parse

from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from . import approval_queue, console_followups, console_journal, console_layout, console_phone, console_snapshot, draft_templates, mail_drafts, mail_preview, mail_send
from .outcomes.reading import esc
from . import denial_log, denial_reply_check, followup_clock, host_send_claim

READ_ONLY = "Read-only export: decisions are unavailable here."
EDITOR_STYLE = """
main a.draft-editor-link{display:inline-flex;align-items:center;min-height:44px;padding:.5rem .85rem;
    border-radius:.6rem;background:var(--ink);color:var(--cream);font-weight:650;text-decoration:none}
main a.draft-editor-link:hover{background:#0f3d40}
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
"""


def correspondence_calendar(messages, today):
    """Render dated, request-scoped correspondence and the today marker."""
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
    out = ['<section class="correspondence-calendar" aria-label="Correspondence calendar">'
           '<h2>Correspondence</h2>']
    if messages is None:
        out.append('<p>Correspondence history unavailable.</p>')
    elif not events and not undated:
        out.append('<p>No dated correspondence recorded.</p>')
    if undated:
        out.append('<p>%d message(s) have an unknown date.</p>' % len(undated))
    out.append('<ol>')
    for day, kind, is_today in entries:
        label = 'Today' if is_today else ('Sent' if kind == 'sent' else 'Received')
        out.append('<li%s><span>%s</span><br><time datetime="%s">%s</time></li>' % (
            ' class="today"' if is_today else '', label, day.isoformat(), day.isoformat()))
    for kind in undated:
        out.append('<li><span>%s</span><br>Unknown date</li>' % ('Sent' if kind == 'sent' else 'Received'))
    return ''.join(out) + '</ol></section>'


def correspondence_context(model, row):
    """Only use a unique request's own non-superseded correspondence events."""
    from . import console_board

    requests = [r for r in console_board._requests(model)
                if r.get('agency_key') == row['agency_id'] and row['request_id']
                and row['request_id'] in (r.get('request_id'), r.get('ledger_request_id'))]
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


def correspondence_subtitle(row, model, today, agency):
    """Use the agency page's computed overdue value, never a hand-typed date."""
    from . import console_home

    # A duplicate request match is not a reliable basis for any deadline claim.
    _, messages = correspondence_context(model, row)
    days = (console_home._overdue(model, row['agency_id'], row['request_id'], today)[0]
            if messages is not None else None)
    kind = (row.get('evidence') or {}).get('followup_kind') or row.get('kind')
    action = {
        'reminder-no-response': 'This draft reminds %s to respond to our request',
        'reminder-promised-date': 'This draft follows up with %s about its promised response',
        'formal-notice-no-response': 'This draft reminds %s to respond to our request',
    }.get(kind, 'This draft concerns the request to %s') % agency
    return action + ('; it is %d %s overdue on our records.' %
                     (days, 'day' if days == 1 else 'days') if days is not None else
                     '; the overdue date is unknown on our records.')


RESIDUE = {"edit_placeholder": "[EDIT ME] placeholder left", "draft_heading": "Draft heading left",
           "draft_banner": "Draft banner left", "reviewer_notes": "Notes for the reviewer left",
           "before_sending": "BEFORE SENDING instructions left", "draft_footer": "Template footer left"}


def approval_label(row, switches):
    if row["kind"] in draft_templates.REVIEW_COPY_KINDS:
        return "Approve copy (draft-copy decision only; nothing is posted, sent or published)"
    if row["kind"] in draft_templates.NEXT_STEP_KINDS:
        return "Approve (records the decision only; nothing is posted or sent)"
    if switches["can_send"]:
        return "Approve and send"
    reason = switches["reason"]
    return "Approve - sending is off (%s). This marks it Approved, not sent." % mail_send.REASONS.get(reason, reason)


def approval_status(project, row, switches, source=None, delivery_block=None):
    if row["kind"] in draft_templates.REVIEW_COPY_KINDS:
        return esc("Approved copy; draft-copy decision only; nothing is posted, sent or published.")
    source = source or console_snapshot.LiveSource(project)
    if row["kind"] in draft_templates.NEXT_STEP_KINDS:
        return esc("Approved; records the decision only; nothing is posted or sent.")
    result = next((r for r in reversed(source.send_results())
                   if (r["queue_id"], r.get("revision")) == (row["id"], row["revision"])), {})
    if result.get("state") == "sent":
        when = datetime.fromisoformat(result["at"].replace("Z", "+00:00")).astimezone(ZoneInfo(mail_send.TZ))
        return esc("Approved and sent on %s. Message id %s" % (
            when.strftime("%Y-%m-%d %H:%M %Z"), str(result.get("message_id") or "")[:12]))
    if result.get("state") in ("attempt", "unknown"):
        return esc("Delivery unresolved; reconcile in the outbox before any retry")
    if delivery_block:
        return esc(delivery_block)
    placement = next((r for r in reversed(source.mail_drafts())
                      if (r["queue_id"], r["revision"]) == (row["id"], row["revision"])), {})
    if not placement:
        return "Approved, not sent. No copy in Drafts has been confirmed."
    if mail_drafts.sent_note(placement):
        return esc(mail_drafts.sent_note(placement))
    if placement.get("state") not in ("placed", "found_existing"):
        return esc("Approved, not sent. Not in the Drafts mailbox yet: %s." % (
            placement.get("code") or placement.get("state") or "not_placed"))
    if switches["can_send"]:
        return ('Approved. Next: <a href="/send?id=%s">open the send check</a> '
                '(it re-checks the mailbox copy and switches and asks for your outbox signature).') % esc(row["id"])
    reason = switches["reason"]
    return esc("Approved, not sent. Sending is off: %s." % mail_send.REASONS.get(reason, reason))


def export_note(pin):
    """Age of this exact snapshot, not the historical run's as-of date."""
    now = datetime.now(timezone.utc)
    try:
        stamp = datetime.fromisoformat(pin.exported_at.replace("Z", "+00:00"))
        if stamp.tzinfo is None:
            raise ValueError("missing timezone")
        seconds = (now - stamp).total_seconds()
        if seconds < 0:
            age = "clock skew: export timestamp is in the future; refresh needed"
        else:
            minutes = int(seconds // 60)
            age = "%d days, %d hours, %d minutes old" % (minutes // 1440, minutes // 60 % 24, minutes % 60)
    except (ValueError, TypeError, AttributeError, OverflowError):
        age = "age unknown; refresh needed"
    return "<p>Snapshot export %s — %s. Status is as of export; not proof of current trust or delivery.</p>" % (
        esc(pin.exported_at), esc(age))


def recovery_note(marker):
    if marker == "unavailable":
        text = "Approval verification unavailable; this is not a final signature refusal."
    elif marker == "untrusted":
        text = ("Approval recorded but not verified under the live project's trust at this read/export; "
                "the signing key may no longer be trusted.")
    else:
        text = "Approval recorded but unverified; decisions are withheld."
    return "<p role=\"status\">%s Restoring the same trust may restore the old decision without an edit. " \
           "To deliberately revise: Edit, save, wait for a fresh export, review, then Approve with a current key. " \
           "A second Approve or Reject cannot replace the recorded approval.</p>" % esc(text)


def delivery_context(source, row):
    """All revisions of this identity; unavailable history must not mean unsent."""
    results = [r for r in source.send_results() if r["queue_id"] == row["id"]]
    placements = [r for r in source.mail_drafts() if r["queue_id"] == row["id"]]
    # send_one logs pre-delivery refusals before it has a revision. These
    # cannot establish delivery, nor resolve an attempt on a known revision.
    for entry in results:
        if "revision" not in entry and entry.get("state") == "refused":
            continue
        if type(entry.get("revision")) is not int or not isinstance(entry.get("state"), str):
            raise ValueError("delivery_context_invalid")
    for entry in placements:
        if type(entry.get("revision")) is not int or not isinstance(entry.get("state"), str):
            raise ValueError("delivery_context_invalid")
    if any(r.get("state") == "sent" for r in results):
        return False, "Already delivered: revision cannot recall the old delivery. No resend is offered here."
    if any(r.get("sent_from_mail") for r in placements):
        return False, "Already sent from your mail: a revision cannot recall it. No resend is offered here."
    if any(r.get("state") not in ("sent", "failed", "refused") for r in results):
        return False, "Delivery unresolved; reconcile in the outbox before any retry or revision."
    if any(r["state"] not in ("placed", "found_existing", "superseded", "failed", "refused") for r in placements):
        return False, "Delivery context unavailable; reconcile before revision."
    if any(r.get("state") in ("placed", "found_existing") for r in placements):
        return True, "An older mailbox copy remains; revision does not rewrite or recall it."
    return True, "Available delivery history records no send for this draft."


def refusal_panel(project, row, run_id):
    if row["kind"] not in ("appeal-denial", "followup-playbook"):
        return ""
    log = denial_log.load(project, run_id)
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
        quote = words.get("quote", "no quote extracted")
        out.append('<h3>%s (%s) · Item %s: %s · %s</h3>' % tuple(esc(str(v)) for v in (
            entry["date"] or "unknown", entry["date_basis"], entry["item_no"] if entry["item_no"] is not None else "whole request",
            entry["item_text"], entry["kind"].replace("_", " "))))
        out.append('<p>%s — page %s; doc %s</p>' % (esc(quote), esc(str(words.get("page", "unknown"))),
                                                        esc(words.get("doc_sha256", "unknown")[:12])))
        out.append('<p>Their citation: %s (UNVERIFIED by us)</p>' % esc(
            "; ".join(entry["agency_citation"]["text"]) or "none extracted"))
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


def machine_reading(project, row, run_id, source, export):
    """The selected run's machine reading for this draft's request (FLK-REC-8); a failure is contained here as 'unknown'."""
    selected = export.run_id if export is not None else run_id  # a pinned export's own run, never the draft's older run
    try:
        reading = (source or console_snapshot.LiveSource(project)).followup_reading(selected) if selected else None
    except Exception:
        reading = None
    return console_followups.render(reading, row["agency_id"], row["request_id"], draft_run_id=row.get("source_run_id"))


def pending_note(row):
    return esc(" - %s" % row["pending_apply"]) if row.get("pending_apply") else ""


def candidate_url(ident, choice):
    return "/review?id=%s&choice=%s" % (urllib.parse.quote(ident), urllib.parse.quote(choice, safe=""))


TIE_VERDICTS = {"ONE_CANDIDATE": "One possible request", "SEVERAL": "Several possible requests", "NONE": "No possible request"}
SENDER_KINDS = {"agency_portal": "one agency's records portal", "records_portal": "a records portal several agencies share",
                "agency_mail": "an agency contact address from the request tracker", "own_mailbox": "our own mailbox",
                "other": "not an agency or portal we know", "unknown": "unknown"}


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


def render_tie_evidence(row, evidence):
    """Read-only hints beside the choice (C2): the verdict, the sender kind, the message date and each possible request.
    Nothing here is a tie or offers one; the person still chooses and signs."""
    out = ['<section id="tie-evidence"><h2>Evidence (sender and date only)</h2>']
    if not isinstance(evidence, dict) or evidence.get("verdict") not in TIE_VERDICTS:
        out.append("<p>Evidence is not available for this message. Refresh the export to see it.</p></section>")
        return "".join(out)
    verdict = TIE_VERDICTS[evidence["verdict"]]
    if evidence.get("not_a_response_candidate"):
        verdict += " - probably not a reply to a request"
    out.append('<p id="tie-verdict"><strong>%s</strong></p><ul>' % esc(verdict))
    out.append("<li>Sender: %s (%s)</li>" % (esc(evidence.get("sender_domain") or "unknown"),
                                             esc(SENDER_KINDS.get(evidence.get("sender_kind"), "unknown"))))
    out.append("<li>Message date: %s</li>" % esc(evidence.get("received_date") or "unknown"))
    later = evidence.get("later_requests_excluded")
    if isinstance(later, int) and later > 0:
        out.append("<li>%d later request(s) left out: submitted after this message</li>" % later)
    missing = evidence.get("contact_agencies_not_in_ledger")
    if isinstance(missing, int) and missing > 0:
        out.append("<li>The sender matches %d agency contact(s) whose requests are not in the records ledger yet</li>" % missing)
    out.append("</ul>")
    candidates = [c for c in evidence.get("candidates") or [] if isinstance(c, dict)]
    if candidates:
        out.append('<ul class="tie-candidates">')
        for c in candidates:
            when = ("submitted %s, on or before the message date" % c["submitted_date"] if c.get("dated_after_request")
                    else "submitted %s" % (c.get("submitted_date") or "date unknown"))
            note = "" if offered(row, c) else "; not offered for signing in this decision"
            out.append("<li>%s (agency %s): %s%s</li>" % (esc(c.get("request_id") or "unknown"), esc(c.get("agency_id") or "unknown"),
                                                       esc(when), esc(note)))
        out.append("</ul>")
    out.append("<p>These are hints, not a decision. Nothing is tied until you choose a request and sign.</p></section>")
    return "".join(out)


def render_link(row, token, payload, refusal=None, *, read_only=False, choice=None, withheld=False, phone="", evidence=None):
    """A message_link row, two steps. Step 1 lists the candidates (links, no signable text). Step 2 (``choice`` selected,
    ``payload`` the exact text for that one candidate) shows the bound ``choice:`` line and the payload, and an approve form
    carrying that choice. A selection whose exported payload is missing (``withheld``) offers rejection only."""
    from . import admin_panel as ap

    pending = row["status"] == "pending"
    replaces = row["evidence"].get("replaces") if row["evidence"].get("supersedes") else None  # a "This tie is wrong" replacement
    title = "Replace the tie for this message" if isinstance(replaces, dict) else "Tie this message to a request"
    out = ["<h1>%s</h1>" % esc(title), "<p role=\"status\">%s</p>" % esc(
        "Pending" if pending else row["status"].capitalize() + (": " + str(row.get("reason") or "") if row.get("reason") else ""))
           + pending_note(row),
           "<pre>%s</pre>" % esc(row["body"])]
    if isinstance(replaces, dict):
        out.append("<p>Currently tied to request <strong>%s</strong> (agency %s). Approving another request replaces that tie from "
                   "the next run on; the earlier line and the evidence are kept, and nothing is sent.</p>" % (
                       esc(replaces.get("request_id")), esc(replaces.get("agency_id"))))
    message, field_name, typed = refusal or (None, None, None)
    if message:
        out.append('<p role="alert" class="diag">%s. Nothing was saved or decided.</p>' % esc(message.rstrip(".")))
    candidates = row["evidence"].get("candidates", []) if pending else []
    open_choices = (row["evidence"].get("any_request") or [] if pending and not candidates and not isinstance(replaces, dict)
                    else [])
    if pending:
        out.append(render_tie_evidence(row, evidence))
        out.append("<h2>Approve</h2>")
        if payload is None:
            if withheld:
                out.append('<p role="alert" class="diag">%s</p>' % esc(
                    "This export has no signing text for that request. Refresh the export before approving a tie."))
            if open_choices:
                out.append('<p id="open-choice">Nothing links this item to a request. Choose one only if you know it from '
                           "the item itself; otherwise press Not a response.</p>")
            out.append("<p>Choose the request this message answers. The text to sign is shown for one request at a time.</p><ul>")
            out.extend('<li><a class="request-choice" href="%s">%s (agency %s)</a></li>' % (
                esc(candidate_url(row["id"], c["request_id"])), esc(c["request_id"]), esc(c["agency_id"]))
                for c in candidates or open_choices if isinstance(c, dict) and "request_id" in c and "agency_id" in c)
            out.append("</ul>")
        else:
            out.append('<p>Selected request: <strong id="selected-choice">%s</strong> '
                       '(<a href="%s">choose another</a>)</p>' % (
                           esc(approval_queue.message_link_choice_line(row, choice)), esc("/review?id=" + urllib.parse.quote(row["id"]))))
            out.append('<pre id="approval-payload">%s</pre>' % esc(payload.decode("utf-8")))
            if read_only:
                out.append("<p>%s</p>" % READ_ONLY)
            else:
                out.append("<p>Sign the text above, which names this one request, with your approval key and paste the signature. "
                           "The signature ties this message to that request only, from the next run on. Nothing is sent or published.</p>")
                out.append(ap._form("/approvals/approve", token, row["id"], "",
                                    '<input type="hidden" name="choice" value="%s">' % esc(choice) +
                                    '<label for="signature">Detached SSH signature</label>'
                                    '<textarea id="signature" name="signature" required>%s</textarea>' % esc(
                                        typed if field_name == "signature" else ""),
                                    "Approve: tie to the chosen request", back="review"))
                out.append(phone)
        if not read_only:
            out.append(ap._form("/approvals/reject", token, row["id"], "",
                                '<label for="reason">Why is it not a response?</label>'
                                '<input id="reason" name="reason" required maxlength="2000" value="%s">' % esc(
                                    typed if field_name == "reason" else ""), "Not a response", back="review"))
        elif payload is None:
            out.append("<p>%s</p>" % READ_ONLY)
    out.append('<p><a href="/">Back</a></p>')
    return console_layout.shell("Tie this message to a request", "\n".join(out), active="Approvals")


def render(project, row, history, preview, token, payload, send_config=None, *, run_id=None, refusal=None, source=None,
           export=None, journal=False, context=None, pending_rows=(), phone="", queue_header=None,
           review_model=None, today=None, click_available=False, schedule_refusal=None, schedule_state=None,
           schedule_authorized=False, refused_revision=False):
    from . import admin_panel as ap

    title = "Review: %s for %s / %s" % (row["kind"].replace("-", " "), row["agency_id"], row["request_id"])
    simple = row["kind"] == approval_queue.CORRESPONDENCE and review_model is not None and today is not None
    if simple:
        agency, messages = correspondence_context(review_model, row)
        kind = (row.get("evidence") or {}).get("followup_kind")
        title = ("Follow-up to " + agency if kind else preview.get("subject") or "Draft for " + agency)
    pending = row["status"] == "pending"
    unverified = row.get("approval_unverified")
    decisions = pending and not unverified
    switches = mail_send.switch_state(project, send_config)
    source = source or console_snapshot.LiveSource(project)
    unsent, delivery = delivery_context(source, row) if row["status"] == "approved" or unverified else (True, "")
    status = approval_status(project, row, switches, source, None if unsent else delivery) if row["status"] == "approved" else esc(
        "Pending" if pending else "Rejected: " + str(row.get("reason") or ""))
    if not unsent and row["status"] != "approved":
        status = esc(delivery)
    if unverified:
        status = esc("Approval recorded but unverified (not an ordinary new pending draft)")
    message, field_name, typed = refusal or (None, None, None)
    live = export is None or journal  # a read-only export (no journal) renders no form
    out = ["<h1>%s</h1><p role=\"status\">%s%s</p>" % (esc(title), status, pending_note(row))]
    if schedule_refusal:
        reason = schedule_refusal['reason']
        detail = ('Recipient unknown: ' + schedule_refusal['address'] if reason == 'recipient_unknown'
                  else 'Changed since approval')
        out.append('<p role="alert">%s. Nothing was sent; edit and approve again.</p>' % esc(detail))
    if schedule_state:
        state = schedule_state['state']
        if state == 'scheduled':
            out.append('<p role="status">Send scheduled for %s. You can cancel until sending starts.</p>' %
                       esc(schedule_state['due_at']))
            out.append('<p id="send-countdown" data-due="%s">Reload to check the current send status.</p>'
                       '<script src="/send-countdown.js"></script>' % esc(schedule_state['due_at']))
            if live and click_available:
                out.append('<form method="post" action="/cancel-send">'
                           '<input type="hidden" name="csrf_token" value="%s">'
                           '<input type="hidden" name="schedule_id" value="%s">'
                           '<button type="submit">Cancel send</button></form>' %
                           (esc(token), esc(schedule_state['schedule_id'])))
        elif state == 'claimed':
            out.append('<p role="status">Send processing has started. Check the Sent folder for the result.</p>')
        elif state == 'cancelled':
            out.append('<p role="status">Send cancelled.</p>')
    if simple:
        out.append('<p>%s</p>' % esc(correspondence_subtitle(row, review_model, today, agency)))
        out.append(correspondence_calendar(messages, today))
        cc = '<br>Cc: %s' % esc(preview['cc']) if preview.get('cc') else ''
        out.append('<p>To: %s%s<br>Subject: %s<br>%s</p>' % (esc(preview.get('to') or 'Unknown'), cc,
                   esc(preview.get('subject') or 'Unknown'), esc("Sent from the campaign mailbox, in this request's thread")))
        visible_warnings = [RESIDUE[code] for code in preview['residue']]
        if preview['body_header_lines']:
            visible_warnings.append('The body contains header lines; check the actual headers shown above.')
        if visible_warnings:
            out.append('<p role="alert">%s</p>' % esc('; '.join(visible_warnings)))
        if ((decisions or (schedule_authorized and refused_revision and unsent and not unverified))
                and live and click_available and not row.get("edit_pending")
                and (not schedule_state or schedule_state['state'] in ('cancelled', 'refused'))):
            action = '/review/schedule' if schedule_authorized else '/approvals/edit-click-approve'
            extras = ('<input type="hidden" name="to" value="%s">'
                      '<input type="hidden" name="cc" value="%s">'
                      '<input type="hidden" name="subject" value="%s">' %
                      (esc(preview.get('to') or ''), esc(preview.get('cc') or ''), esc(preview.get('subject') or ''))
                      if schedule_authorized else '')
            note = ('This schedules sending in 30 minutes. You can cancel until sending starts.' if schedule_authorized
                    else 'This approves for Drafts placement only; nothing is sent.')
            out.append('<form class="correspondence-editor" method="post" action="%s">'
                       '<input type="hidden" name="csrf_token" value="%s">'
                       '<input type="hidden" name="id" value="%s">%s%s'
                       '<label for="quick-body">Draft text</label>'
                       '<textarea id="quick-body" name="body" rows="18" required>\n%s</textarea>'
                       '<button type="submit">Save edit and approve</button>'
                       '<p>%s</p></form>' %
                       (esc(action), esc(token), esc(row["id"]), ap.revision_field(row), extras,
                        esc(row["body"]), esc(note)))
        elif decisions and not click_available:
            out.append('<p>Access sign-in is required to save and approve with one click.</p>')
        out.append('<details><summary>Review notes and other actions</summary>')
    in_queue = queue_header is not None
    if in_queue:
        out.append(queue_header)
        if decisions and phone and not row.get("edit_pending"):
            from .console_page_approve import GUIDE
            out.append(GUIDE)
    else:
        out.append(queue_return_link(row))
    if export is not None:
        out.append(export_note(export))
    if unverified:
        out.append(recovery_note(unverified))
    if row["kind"] in draft_templates.REVIEW_COPY_KINDS + draft_templates.NEXT_STEP_KINDS:
        out.append("<p>Revision changes the copy decision only; it does not undo any prior mail or site use.</p>")
    if delivery:
        out.append("<p>%s</p>" % esc(delivery))
    revise = row["status"] == "approved" and unsent
    editable = live and unsent and (pending or revise)
    if row.get("edit_pending"):
        out.append('<p role="status">Waiting for edit to apply. Wait for a fresh live-derived export; '
                   'live approval has not been cleared by this hosted page.</p>')
    if revise or unverified:
        out.append("<p>Saving appends an edit, retains the original and approval event, clears approval for the new "
                   "revision, and requires a fresh review and signature. Save, wait for a fresh export, then approve again.</p>")
    if export is not None and row["status"] == "approved":
        proof = row.get("approval_evidence") or {}
        if proof.get("click"):
            out.append("<p>Approved for Drafts placement, not sent. Send it yourself from Drafts.</p>")
        elif proof.get("payload_sha256"):  # AGE-746: a letter approved for Drafts on G's chat approval
            out.append("<p>Approved for the Drafts folder by %s on G's chat approval %s (no per-item signature; nothing is "
                       "sent: G sends it from the Drafts folder) on the live project (%s) at export %s (revision %s).</p>"
                       % (esc(row.get("approved_by")), esc(proof["delegation"]), esc(export.source_project_id),
                          esc(export.exported_at), esc(proof.get("signed_revision"))))
        elif proof.get("delegation"):  # AGE-2432: a message tie filed on G's batch approval, not a per-item signature
            out.append("<p>Tied by %s on G's batch approval %s (no per-item signature) on the live project (%s) at export %s "
                       "(revision %s).</p>" % (esc(row.get("approved_by")), esc(proof["delegation"]),
                                               esc(export.source_project_id), esc(export.exported_at), esc(proof.get("revision"))))
        else:
            out.append("<p>Approved by %s: signature verified on the live project (%s) at export %s (signed revision %s, "
                       "signature sha256 %s).</p>" % (esc(row.get("approved_by")), esc(export.source_project_id),
                                                      esc(export.exported_at), esc(proof.get("signed_revision")),
                                                      esc(str(proof.get("signature_sha256"))[:12])))
    from .console_page_approve import MAIL_KINDS, send_yourself
    # The journal can know about a revision before the served export does.
    manual_handoff = (row["status"] == "approved" and not unverified and unsent and row["kind"] in MAIL_KINDS
                      and not row.get("edit_pending")
                      and switches["reason"] == "not_configured"
                      and not any(r["queue_id"] == row["id"] and r["state"] in ("placed", "found_existing")
                                  for r in source.mail_drafts()))
    if manual_handoff:
        out.append(send_yourself())
        # This copy never shares the editable field, which may contain an unsigned change.
        out.append('<p><label for="approved-message">Approved message body</label>'
                   '<textarea id="approved-message" rows="12" readonly>\n%s</textarea></p>' % esc(row["body"]))
    if message:
        out.append('<p role="alert" class="diag">%s. Nothing was saved or decided.</p>' % esc(message.rstrip(".")))
    if editable:
        out.append('<p><a class="draft-editor-link" href="#draft-editor">%s</a></p>' % (
            "Revise draft" if revise else "Edit draft"))
    out.append(mail_preview.context_html(context))
    if not in_queue:
        out.append(navigation(row, pending_rows))
    out.append("<dl>")
    copy = row["kind"] in draft_templates.REVIEW_COPY_KINDS
    for label, value in [] if copy or (export is not None and context is None) else (("To", preview["to"] or "Unknown"), ("Cc", preview.get("cc") or "None"), ("To note", preview["to_note"]),
                         ("From", preview["from"] or "Unknown"), ("From note", preview["from_note"]),
                         ("Subject", preview["subject"]),
                         ("Reply in the agency's thread", "yes" if preview["threaded"] else "no"),
                         ("Attachments", ", ".join(a["name"] for a in preview["attachments"]) or "None")):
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
    out.append(refusal_panel(project, row, run_id or row["source_run_id"]))
    out.append(machine_reading(project, row, run_id, source, export))
    warnings = [RESIDUE[code] for code in preview["residue"]]
    if not copy and preview["body_header_lines"]:
        warnings.append("Lines %s: the body has its own To/Subject/From lines; the real headers are shown above" %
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
    if editable:
        # Keep the editor form open through the signing controls. Both buttons submit
        # this very textarea and revision; Save remains a separate action.
        out.append('<form method="post" action="/approvals/edit">'
                   '<input type="hidden" name="csrf_token" value="%s">'
                   '<input type="hidden" name="id" value="%s">'
                   '<input type="hidden" name="return" value="review">%s'
                   '<h2 id="draft-editor" tabindex="-1">Draft editor</h2>%s'
                   '<p id="draft-editor-help">%s Saving does not approve, send, or publish this draft.</p>%s'
                   '<button type="submit">%s</button>' %
                   (esc(token), esc(row["id"]), ap.revision_field(row), warning_html,
                    "A changed draft needs a fresh signature." if revise else "Save your changes before signing.",
                    field, "Revise; clears approval" if revise else "Save edit"))
    else:
        out.extend((warning_html, field))
    edits = history["edits"]
    out.append("<h2>Edit history</h2><p>Original sha256 %s, current sha256 %s, %d edits</p>" % (
        esc(history["original"]["sha256"][:12]), esc(history["current"]["sha256"][:12]), len(edits)))
    if edits:
        last = edits[-1]
        out.append("<p>Last by %s at %s</p><ul>" % (esc(last["actor"]), esc(last["at"])))
        for edit in edits:
            out.append("<li>Revision %s, %s, %s, sha256 %s</li>" % tuple(
                esc(edit[k]) for k in ("revision", "at", "actor", "sha256")))
        out.append("</ul><pre>%s</pre>" % esc("\n".join(history["diff"])))
        if history["diff_truncated"]:
            out.append("<p>Diff truncated after 400 lines.</p>")
    else:
        out.append("<p>No edits</p>")
    evidence = row.get("evidence") or {}
    why = evidence.get("why") or " ".join(str(evidence.get(k) or "") for k in ("clock_kind", "clock_date")).strip()
    out.append("<h2>Why this draft</h2><p>%s</p>" % esc(why or "Draft awaiting decision"))
    limits = evidence.get("limits") or []
    for limit in limits if isinstance(limits, list) else [limits]:
        out.append("<p>%s</p>" % esc(limit))
    if editable and not decisions:
        out.append("</form>")
    if decisions and not live:
        out.append('<h2>Approve</h2><pre id="approval-payload">%s</pre><p>%s</p>' % (esc(payload.decode("utf-8")), READ_ONLY))
    elif decisions and row.get("edit_pending"):
        out.append('<h2>Approve</h2><p role="status">Waiting for edit to apply. '
                   'Wait for the refreshed export, then review and approve.</p></form>')
        if in_queue:
            out.append('<p>Save or discard your edit first. If you already saved it, wait for the refreshed records.</p>')
    elif decisions:
        out.append('<h2>Approve</h2><pre id="approval-payload">%s</pre>' % esc(payload.decode("utf-8")))
        if journal:
            out.append("<p>%s</p>" % esc(console_journal.NOTE))
        out.append("<p>Sign this text with your approval key "
                   "(<code>ssh-keygen -Y sign -n deflock-approval</code>) and paste the signature. "
                   "The console holds no key and never signs. Approval does not send or publish. "
                   + ("This is a draft-copy decision only.</p>" if copy else
                      "Check Drafts after approval.</p>" if in_queue else
                      "For mail, continue to the separate send check after approval.</p>"))
        approve = ("Approve with pasted signature" if phone else "Approve") if in_queue else approval_label(row, switches)
        out.append('<label for="signature">Detached SSH signature</label>'
                   '<textarea id="signature" name="signature">%s</textarea>'
                   '<button type="submit" formaction="/approvals/approve">%s</button></form>' %
                   (esc(typed if field_name == "signature" else ""), esc(approve)))
        out.append(phone)
        if in_queue:
            out.append('<p>Nothing is sent. Check Drafts and continue after approval.</p>')
        else:
            out.append(ap._form("/approvals/reject", token, row["id"], "",
                                '<label for="reason">Rejection reason</label>'
                                '<input id="reason" name="reason" required maxlength="2000" value="%s">' % esc(
                                    typed if field_name == "reason" else ""),
                                "Reject with reason", back="review"))
    if decisions and live and row.get("edit_pending") and not in_queue:
        out.append(ap._form("/approvals/reject", token, row["id"], "",
                            '<label>Rejection reason<input name="reason" required maxlength="2000"></label>',
                            "Reject with reason", back="review"))
    if simple:
        out.append('</details>')
    out.append('<p><a href="/">Back</a></p>')
    return console_layout.shell(title, "\n".join(out), active="Approve",
                                page_style=(EDITOR_STYLE if editable else "") + REVIEW_STYLE + (CORRESPONDENCE_STYLE if simple else ""))


def queue_return_link(row):
    from .console_page_approve import MAIL_KINDS, RECORDED

    if row["kind"] in MAIL_KINDS and (row["status"] == "approved" or row.get("pending_apply") in RECORDED):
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
                nav += '<a href="%s">Previous pending draft</a> · ' % previous_url
        ids.pop(index)
    if not ids:
        return nav + '<a href="/">Queue index</a> · No other pending drafts.</nav>'
    ident = next((i for i in ids if i > current), ids[0])
    url = esc("/review?id=" + urllib.parse.quote(ident, safe=""))
    leave = '<a href="%s">Leave pending</a> · ' % url if row["status"] == "pending" else ""
    return nav + '%s<a href="%s">Next</a> · <a href="/">Queue index</a></nav>' % (leave, url)


def serve(handler):
    from . import admin_panel as ap

    path, _, query = handler.path.partition("?")
    if handler.path == '/send-countdown.js':
        script = b'''(function () {
  "use strict";
  var node = document.getElementById("send-countdown");
  if (!node) return;
  var due = Date.parse(node.getAttribute("data-due"));
  if (!Number.isFinite(due)) return;
  function update() {
    var seconds = Math.max(0, Math.ceil((due - Date.now()) / 1000));
    if (!seconds) {
      node.textContent = "Sending may start now or may already have started. Reload for current status.";
      return;
    }
    node.textContent = "About " + Math.floor(seconds / 60) + "m " + (seconds % 60) +
      "s until scheduled time (based on this device's clock). Reload for current status.";
  }
  update();
  setInterval(update, 1000);
}());'''
        handler.send_response(200)
        handler.send_header('Content-Type', 'text/javascript; charset=utf-8')
        handler.send_header('Content-Length', str(len(script)))
        for key, value in ap.SECURITY:
            handler.send_header(key, value)
        handler.end_headers()
        handler.wfile.write(script)
        return True
    if path != "/review":
        return False
    args = urllib.parse.parse_qs(query, keep_blank_values=True)
    ids, choices = args.get("id", []), args.get("choice", [])
    if not set(args) <= {"id", "choice"} or len(ids) != 1 or len(choices) > 1 or not ap.DRAFT_ID.fullmatch(ids[0]):
        handler._fail(400)
        return True
    return _show(handler, ids[0], 200, None, choices[0] if choices else None)


def refuse(handler, ident, message, typed, choice=None):
    """A refused review form: the review page again (400) with the reason; typed = (field, text) is echoed escaped."""
    if typed is None:
        return _show(handler, ident, 400, (message, None, None), choice)
    return _show(handler, ident, 400, (message,) + typed, choice)


def _show(handler, ident, status, refusal, choice=None, *, queue_header=None, rows=None):
    from . import admin_panel as ap

    options = handler.options
    project, source, pin = options["project"], options["source"], handler.pin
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
                     if journal and pin is not None and payload is not None and not row.get("approval_unverified") else "")
            evidence = tie_evidence(source, row) if row["status"] == "pending" else None
            handler._send(status, render_link(row, handler.csrf_token(), payload, refusal,
                                              read_only=pin is not None and not journal, choice=choice, withheld=withheld,
                                              phone=phone, evidence=evidence))
            return True
        if choice is not None and status == 200:  # only a tie is selected by a candidate
            handler._fail(400)
            return True
        history = source.queue_history(ids[0])
        context = source.review_context(ident)
        if source.snapshot:
            preview = context["preview"] if context is not None else {
                "to": None, "to_note": mail_preview.REFRESH, "from": None, "from_note": "Not exported",
                "subject": None, "threaded": False, "attachments": [], "residue": [], "body_header_lines": []}
        else:
            preview = (mail_preview.preview(project, row, handler.server.mail_drafts_config)
                       if handler.server.mail_drafts_config is not None else context["preview"])
        payload = source.queue_payload(ids[0]) if row["status"] == "pending" and not row.get("approval_unverified") else None
        phone = (console_phone.section(handler, row, payload, in_queue=queue_header is not None)
                 if journal and pin is not None and payload is not None and not row.get("edit_pending") else "")
        review_model, today = None, None
        if row["kind"] == approval_queue.CORRESPONDENCE:
            from . import console_board
            review_model = console_board.load(project, options["run_id"])
            today = ap.parse_as_of(options.get("as_of"))[0].astimezone(ZoneInfo(mail_send.TZ)).date()
        entries = console_journal.read(handler.server.decisions_dir) if journal and pin is not None else []
        schedule_refusal = host_send_claim.latest_refusal(entries, pin, ident) if journal and pin is not None else None
        schedule_state = host_send_claim.review_schedule(entries, pin, ident) if journal and pin is not None else None
        if schedule_state and schedule_state['state'] == 'scheduled':
            handler.allow_script = True
        page = render(project, row, history, preview, handler.csrf_token(), payload,
                      options.get("send_config"), run_id=options["run_id"], refusal=refusal, source=source, export=pin,
                      journal=journal, context=context, pending_rows=rows.values(), phone=phone, queue_header=queue_header,
                      review_model=review_model, today=today,
                      click_available=journal and handler.server.access_keys is not None, schedule_refusal=schedule_refusal,
                      schedule_state=schedule_state, schedule_authorized=handler.server.schedule_authorized,
                      refused_revision=host_send_claim.refused_revision(entries, pin, row) if journal and pin is not None else False)
    except (approval_queue.ApprovalQueueError, mail_send.MailSendError, mail_drafts.MailDraftError,
            console_journal.JournalError, OSError, ValueError, KeyError, TypeError):
        handler._fail(503)
        return True
    handler._send(status, page)
    return True
