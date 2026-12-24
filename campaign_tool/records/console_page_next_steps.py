"""GET /next-steps: "Drafts and next steps", the suggested posts, website updates and follow-up letters.

Reads the approval queue; its forms post to the approval routes of admin_panel. See docs/RECORDS-NEXT-STEPS.md."""
from . import approval_queue, ask_ledger, console_layout
from .outcomes.reading import esc

NEXT_SECTIONS = (("social", "next-social-post", "approved-to-publish"),
                 ("site", "next-site-update", "approved-to-publish"),
                 ("followup", "next-followup-probe", "approved-to-send"))
NEXT_CAVEAT = "Approving records your decision on this draft only. Nothing is posted, published, edited or sent."
# Upstream codes are content-free; only these are ever shown.
QUEUE_CODES = frozenset({"queue_invalid", "queue_io", "queue_unwritable", "unknown_id", "invalid_transition", "approval_required",
                         "invalid_draft", "invalid_actor", "source_invalid", "source_conflict", "console_model_missing",
                         "console_model_invalid", "console_model_mismatch"})


def _text(value, limit=240):
    if value is None:
        return ""
    value = str(value)
    value = "".join(c if c in "\n\t" or ord(c) >= 32 and ord(c) != 127 else "?" for c in value)
    return value if len(value) <= limit else value[:limit] + "…"


def _diag(code):
    return {"state": "unavailable", "code": code}


def _load_queue(source):
    try:
        rows = source.queue_rows()
    except approval_queue.ApprovalQueueError as error:
        return _diag(error.code if error.code in QUEUE_CODES else "queue_invalid")
    except OSError:
        return _diag("queue_io")
    from . import console_page_approve as approve

    drafts = []
    for row in rows:
        if row["kind"] in STEP_TITLES:
            row = dict(row, payload=None)
            if row["status"] == "pending":
                try:
                    row["payload"] = source.queue_payload(row["id"]).decode("utf-8", "replace")
                except (approval_queue.ApprovalQueueError, OSError):
                    pass
            drafts.append(row)
    letters = []
    mail = [row for row in rows if approve._awaiting(row)]
    try:
        if mail and source.ask_history() is None:
            letters = None  # no readable letter evidence is not the same as no letter ready
        elif mail:
            context = ask_ledger.mail_context(source, mail)
            for row in mail:
                ident = row["id"]
                if ident in context["ready_mail"]:
                    _, office = context["mail_offices"].get(ident, (None, None))
                    letters.append((ident, office or console_layout.words(row["agency_id"])))
    except ask_ledger.ERRORS:
        # Keep unrelated suggestions usable if letter review data is unavailable.
        letters = None
    return {"state": "ok", "drafts": drafts, "letters": letters}


def approval_fields(row):
    from . import admin_panel as ap
    return ap.revision_field(row) + '<input type="hidden" name="body" value="%s">' % esc(row["body"])


def _next_label(d, approved_word):
    return {"pending": "proposed", "approved": approved_word, "rejected": "denied"}.get(d["status"], d["status"])


def render_next_steps(model, *, csrf_token=None):
    """Next steps in plain words (AGE-3184): one task box with one button to the first suggestion waiting for G, then
    the three kinds (stable ids social, site, followup), waiting ones open and decided ones folded. Kinds, ids,
    request codes, record ids and saved-choice notes sit under Technical details; the exact text to sign in a
    "Text to sign" box above the signature box. Every form posts the same fields to the same routes as before.
    csrf_token=None renders the static, non-actionable copy (no forms, no token)."""
    from . import admin_panel as ap
    q = model["queue"]
    ok = q["state"] == "ok"
    groups, number, waiting, total = [], 0, [], 0
    for ident, kind, approved_word in NEXT_SECTIONS:
        every = [d for d in q["drafts"] if d["kind"] == kind] if ok else []
        every.sort(key=lambda d: d["status"] != "pending")  # waiting first, each group in queue order, then the limit
        pending = sum(d["status"] == "pending" for d in every)
        total += pending
        cards = []
        for d in every[:ap.ROW_LIMIT]:
            number += 1
            if d["status"] == "pending":
                waiting.append(number)
            cards.append(_step_card(d, number, approved_word, csrf_token))
        more = len(every) - ap.ROW_LIMIT
        if more > 0:
            cards.append("<p>%s</p>" % esc("%d more not shown here." % more))
        groups.append((ident, kind, cards, pending))
    # AGE-3184 census 12-17: with no suggestion at all the page still opened "Approve or turn down each one. Approving
    # records your decision on this draft only. Nothing is posted, ..." above "Nothing needs you". The page says what
    # it is; what approving does is said only when a suggestion is shown (waiting, or decided and read "Approved to
    # post"), and the task box already says "Read each one, then approve it or turn it down".
    letters = q.get("letters", [])
    purpose = STEPS_PURPOSE + (" " + NEXT_CAVEAT if number else "")
    out = [console_layout.start("Next steps", page_style=STEPS_STYLE, task=True), "<h1>Next steps</h1>",
           '<p class="purpose">%s</p>' % esc(purpose),
           console_layout.sources_banner([] if ok else ["the list of suggested drafts"]),
           _steps_task(q, waiting, total, csrf_token, letters), _letter_index(letters)]
    # AGE-3184 live 12-15: under "Nothing needs you" the page went on "Social media posts: 0 waiting. No suggested
    # posts." for each of the three kinds. A kind with no suggestions at all (or an unread list, which the box
    # already names) gets no section; one with only decided suggestions keeps its section and folded cards.
    for ident, kind, cards, pending in groups:
        if not cards:
            continue
        out.append('<section class="task-list" id="%s"><h2>%s</h2>%s</section>' % (
            ident, esc("%s: %d waiting" % (STEP_TITLES[kind], pending)), "".join(cards)))
    if not ok:
        out.append('<details class="tech"><summary>Technical details</summary><p class="diag" role="status">Approval queue: '
                   'unavailable (%s).</p></details>' % esc(q.get("code")))
    out.append(console_layout.run_details("<p>%s</p>" % esc(
        "Live: a decision is recorded only; nothing is sent or published." if csrf_token is not None
        else "Static copy: decisions are not available here.")))
    return "\n".join(out) + console_layout.END + "\n"


STEPS_PURPOSE = "Posts, website updates and follow-up letters we suggest."
STEPS_STYLE = """
.step{border-top:1px solid var(--line);padding:.75rem 0 1rem}.step h3{font-size:1.05rem;margin:0 0 .25rem}
.step pre{white-space:pre-wrap;overflow-wrap:anywhere;background:var(--paper);border-radius:.5rem;padding:.75rem}
.decide{display:grid;gap:.6rem;margin-top:.6rem}.decide form{display:grid;gap:.4rem}.decide button{width:100%}
.fold>summary{font-weight:600;padding:.6rem 0}.tech{font-size:.9rem;color:var(--muted)}
"""
STEP_TITLES = {"next-social-post": "Social media posts", "next-site-update": "Website updates",
               "next-followup-probe": "Follow-up letters to agencies"}
STEP_DONE = {"approved-to-publish": "Approved to post", "approved-to-send": "Approved to send"}


def _letter_index(letters):
    if letters is None:
        return ('<section id="agency-letters"><h2>Agency letters</h2><p>The list could not be read. '
                '<a href="/approve">Open Approve</a> to check.</p></section>')
    if not letters:
        return ""
    return ('<section class="task-list" id="agency-letters"><h2>Agency letters: %d waiting</h2><ul>%s</ul></section>' %
            (len(letters), "".join('<li><a href="/approve?id=%s">Review letter for %s</a></li>' %
                                   (esc(ident), esc(office)) for ident, office in letters)))


def _steps_task(q, waiting, total, token, letters=()):
    """total counts every waiting suggestion, also ones past ROW_LIMIT; waiting holds the shown card numbers."""
    if q["state"] != "ok":
        box = ('<section class="task"><h2>The suggestions could not be read</h2><p>This does not mean there are none. '
               'Try again after the next records update.</p></section>')
    elif not total and letters:
        box = ('<section class="task"><h2>Letters wait for you</h2>'
               '<a class="task-primary" href="#agency-letters">See the letters</a></section>')
    elif not total and letters is None:
        box = '<section class="task"><h2>No other suggestions wait</h2></section>'
    elif not total:
        box = '<section class="task"><h2>Nothing needs you</h2><p>No suggestion waits for you.</p></section>'
    else:
        box = ('<section class="task"><h2>%s for you</h2><p>Read each one, then approve it or turn it down.</p>'
               '<a class="task-primary" href="#step-%d">Read the first one</a></section>' % (
                   esc("%d suggestion%s" % (total, " waits" if total == 1 else "s wait")), waiting[0]))
    if token is None:
        box = box.replace("</section>", "<p>This is a read-only copy. Nothing can be changed here.</p></section>", 1)
    return box


def _step_saved(note):
    """A choice saved on this console but not used yet. A records update can defer it with no reason or refuse it,
    so no result or reason is promised."""
    if str(note).startswith("not applied"):
        return console_layout.not_used(note)
    return "Your choice is saved but not used yet. A later records update may use it or turn it down."


def _step_card(d, number, approved_word, token):
    """One suggestion: who it is for, where it stands, why, its text and what it is based on, then (live, waiting)
    the Text to sign box, the signature box with Approve, and Turn down with a reason. Codes are folded."""
    from . import admin_panel as ap
    ev = d.get("evidence") if isinstance(d.get("evidence"), dict) else {}
    who = console_layout.words(d["agency_id"]) or "Agency not known"
    scope = "all their requests" if d["request_id"] == "agency-wide" else "one request"
    state = {"pending": "Waiting for you.", "approved": STEP_DONE.get(approved_word, "Approved") + ".",
             "rejected": "Turned down."}.get(d["status"], console_layout.words(d["status"]) + ".")
    wording = ("Written from a template." if ev.get("wording") == "template"
               else "Written with a computer's help. Check every word.")
    out = ['<article class="step" id="step-%d" aria-label="Suggestion %d"><h3>%s · %s</h3><p>%s %s</p>' % (
        number, number, esc(who), esc(scope), esc(state), esc(wording))]
    if ev.get("why"):
        out.append("<p><strong>Why we suggest it:</strong> %s</p>" % esc(_text(ev.get("why"), 400)))
    if d.get("reason"):
        out.append("<p><strong>Why it was turned down:</strong> %s</p>" % esc(d["reason"]))
    # AGE-3184: a console sign-in reads as the address, not "<email> via Access" (console_layout.person).
    if d.get("approved_by"):
        out.append("<p>Approved by %s.</p>" % esc(console_layout.person(d["approved_by"])))
    elif d["status"] == "rejected" and d.get("actor"):
        out.append("<p>Turned down by %s.</p>" % esc(console_layout.person(d["actor"])))
    out.append("<p><strong>The text:</strong></p><pre>%s</pre>" % esc(d["body"]))
    based = [p for p in ev.get("proposals") or [] if isinstance(p, dict)]
    if based:
        out.append("<p><strong>Based on:</strong></p><ul>%s</ul>" % "".join(
            "<li>%s%s<q>%s</q></li>" % (esc(console_layout.words(_text(p.get("type"), 40)) or "A passage"),
                                         esc(", page %s: " % p["page"] if p.get("page") is not None else ": "),
                                         esc(_text(p.get("quote"), 600))) for p in based))
    if d.get("pending_apply"):
        out.append('<p role="status">%s</p>' % esc(_step_saved(d["pending_apply"])))
    if token is not None and d["status"] == "pending":
        forms = []
        if d.get("edit_pending"):
            forms.append("<p>An edit is still being saved. You can sign after the next records update.</p>")
        elif d.get("payload") is not None:
            forms.append('<details class="tech"><summary>Text to sign</summary><p>Sign these exact words with your '
                         'approver key (<code>ssh-keygen -Y sign -n deflock-approval</code>) and paste the signature '
                         'below.</p><pre>%s</pre></details>' % esc(d["payload"]))
            forms.append(ap._form("/approvals/approve", token, d["id"], "", (
                approval_fields(d) + '<label for="sig-%d">Your signature over the words in "Text to sign" above'
                '</label><textarea id="sig-%d" name="signature" rows="5" required></textarea>' % (number, number)),
                "Approve", "/next-steps"))
        forms.append(ap._form("/approvals/reject", token, d["id"], "", (
            '<label for="rej-%d">Why not? (required)</label><input type="text" id="rej-%d" name="reason" required '
            'maxlength="2000">' % (number, number)), "Turn down", "/next-steps"))
        out.append('<div class="decide">%s</div>' % "".join(forms))
    tech = [("Kind", d["kind"]), ("Draft", d["id"]), ("Office", d["agency_id"]), ("Request", d["request_id"]),
            ("State", _next_label(d, approved_word)), ("Saved choice", d.get("pending_apply")),
            ("Last change", "%s at %s" % (d.get("actor"), d.get("updated_at")) if d.get("updated_at") else None),
            ("Records quoted", ", ".join(str(p.get("item_id")) for p in based if p.get("item_id")))]
    out.append('<details class="tech"><summary>Technical details</summary><dl>%s</dl></details></article>' % "".join(
        "<dt>%s</dt><dd>%s</dd>" % (esc(k), esc(v)) for k, v in tech if v))
    card = "".join(out)
    if d["status"] == "pending":
        return card
    return '<details class="fold"><summary>%s</summary>%s</details>' % (
        esc("%s: %s" % (who, state.rstrip(".").lower())), card)


def serve(handler):
    handler._send(200, render_next_steps({"queue": _load_queue(handler.options["source"])},
                                         csrf_token=handler.csrf_token()))
