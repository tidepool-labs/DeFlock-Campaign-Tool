"""One pending mail draft at a time, using the existing signed review forms."""
from datetime import datetime
from urllib.parse import parse_qsl, quote as urlquote
from zoneinfo import ZoneInfo

from . import approval_queue, ask_ledger, console_board, console_journal, console_layout, console_review, letter_send, mail_drafts, mail_send
from .ask_gate import MAIL as MAIL_KINDS
from .console_snapshot import COPIED, Delivery, deliveries
from .outcomes.reading import esc

REPLY_KINDS = {'reply-extension', 'appeal-denial', 'fee-reply', 'followup-missing-records'}
# G's own approval saved on this console but not yet used by a records update. Edit and approve is an approval too
# (live 12-14: two such letters were counted "on hold").
EDIT_WAITING = 'pending apply: ' + console_journal.DRAFTS_EDIT
RECORDED = {'pending apply: approve', 'pending apply: phone_approve', 'pending apply: edit_click_approve', EDIT_WAITING}
ERRORS = (approval_queue.ApprovalQueueError, mail_drafts.MailDraftError, mail_send.MailSendError,
          OSError, ValueError, KeyError, TypeError)
# AGE-894: one plain guide on the phone review page. Approval never sends; G presses Send in his own mail app.
GUIDE = ('<div class="approve-guide" id="approve-guide"><p><strong>How to send this</strong></p><ol>'
         '<li>Read the letter below. To change it, tap Edit draft, then Save edit.</li>'
         '<li>Tap Approve. Your phone asks for Face ID or your passcode.</li>'
         '<li>Later, once the system has checked your approval, reopen this same letter (Draft history lists it). '
         'If it is in your mail app’s Drafts, send that copy. If not, copy the approved letter from that page. '
         'Press Send in your mail app once.</li></ol>'
         '<p><a href="#draft-editor">Read and edit</a> <a href="#phone-approval">Approve</a></p></div>')
def send_yourself():
    """Manual handoff only: do not start a new thread or copy addressing into a compose link."""
    return ('<section class="draft" id="send-yourself"><h2>Send it from your mail app</h2>'
            '<p>Copy the approved letter exactly. In your mail app, check who it goes to, the subject, the email '
            'thread and any attachments. If anything is missing, find it out before you send. Then press Send once.</p>'
            '<p><a class="send-yourself" href="#approved-message">Go to the approved letter</a></p></section>')


def _awaiting(row):
    return (row['kind'] in MAIL_KINDS and row['status'] == 'pending'
            and not row.get('approval_unverified') and row.get('pending_apply') not in RECORDED
            and letter_send.undecided(row))


REPLACED_ONLY = 'held-letters replaced-only'  # held_note's box when later letters replaced every draft that waits


def held_note(rows, approvals, held=None, offices=None, *, titled=False):
    """How many letters wait and, when the reasons are known (mail_context's held_mail), each one by office with its
    one plain reason and a link to it (AGE-4824: the old link opened every undecided draft, 42 live, not these).
    titled: the caller's heading already says "On hold", so the listed form's first line is just the count."""
    shown = {row['id'] for row in approvals}
    waiting = [r for r in rows if _awaiting(r) and r['id'] not in shown]
    count = sum(_awaiting(r) for r in rows) - len(approvals)
    if not count:
        return ''
    head = '%d draft%s on hold, so not shown here.' % (count, 's are' if count != 1 else ' is')
    if not held or any(r['id'] not in held for r in waiting) or len(waiting) != count:
        return ('<p role="status">%s <a href="/drafts?state=pending">See the drafts not decided</a></p>' % head)
    # AGE-3184 live census 12-15: "4 drafts are on hold, so not shown here." stood over the list that shows them. When
    # each one is listed with its reason, the line says what the list is instead.
    head = ('%d draft%s:' % (count, 's' if count != 1 else '') if titled else
            '%d draft%s on hold:' % (count, 's are' if count != 1 else ' is'))
    # AGE-3184 census 12-16: Home listed "Santa Maria Police: A later letter replaced this draft. Keep it in history."
    # twice, word for word. Drafts with the same office and the same reason are one line that says how many and
    # links each one ("Draft 1 · Draft 2", as Draft history does), in list order.
    groups = {}
    for r in waiting:
        name = (offices or {}).get(r['id'], (None, None))[1] or console_layout.words(r['agency_id'])
        groups.setdefault((name, held[r['id']]), []).append(r['id'])
    # AGE-3184 census of main 12-17: drafts that later letters replaced (two offices, three drafts) stood between the
    # two that need something, each saying "Nothing to do." From two or more offices they are one last line.
    from .console_page_asks import REPLACED
    gone = [(name, ids) for (name, reason), ids in groups.items() if reason == REPLACED]

    def office_links(pairs):
        return ', '.join(('<a href="/review?id=%s">%s</a>' % (esc(ids[0]), esc(name))) if len(ids) == 1 else
                         '%s <span class="each">%s</span>' % (esc(name), ' · '.join(
                             '<a href="/review?id=%s">Draft %d</a>' % (esc(i), n) for n, i in enumerate(ids, 1)))
                         for name, ids in pairs)
    # AGE-3184 census of main 23a63583 (12-18, throwaway copy, GET only): under "Needs you" Home read "3 drafts are on
    # hold:" over one line, "Later letters replaced 3 drafts, so there is nothing to do: ...". When every draft that
    # waits was replaced, there is nothing on hold to count: the one line is all the box says.
    if gone and len(gone) == len(groups):
        lead = ('A later letter replaced a draft' if count == 1 else 'Later letters replaced %d drafts' % count)
        return '<section class="%s" role="status"><p>%s, so there is nothing to do: %s</p></section>' % (
            REPLACED_ONLY, lead, office_links(gone))
    if len(gone) > 1:
        groups = {key: ids for key, ids in groups.items() if key[1] != REPLACED}
    items = []
    for (name, reason), ids in groups.items():
        if len(ids) == 1:
            items.append('<li><a href="/review?id=%s">%s</a>: %s</li>' % (esc(ids[0]), esc(name), esc(reason)))
            continue
        links = ' · '.join('<a href="/review?id=%s">Draft %d</a>' % (esc(i), n) for n, i in enumerate(ids, 1))
        items.append('<li>%s, %d drafts. For each: %s <span class="each">%s</span></li>' % (
            esc(name), len(ids), esc(reason), links))
    if len(gone) > 1:
        # AGE-3184 census of main 12-18 (throwaway copy, GET only): at 390 px the full stop after the last office link
        # (a 44 px tap target) wrapped onto a line of its own under it. The line ends with its links, as the
        # one-office line above does.
        items.append('<li>Later letters replaced %d drafts, so there is nothing to do: %s</li>' % (
            sum(len(ids) for _, ids in gone), office_links(gone)))
    # The one-office lines start with the office's name as its link: .named keeps a long name's ":" after it at 390 px.
    return '<section class="held-letters" role="status"><p>%s</p><ul class="named">%s</ul></section>' % (
        head, ''.join(items))


SAVED_HEAD = 'Approved by you'  # Draft history labels each such letter the same way (console_page_drafts.SAVED_WORDS)


def _saved(row):
    """A letter G approved on this console that the served copy of the records does not show as used yet (it is not on
    Approve any more). A records update may already have used it: the copy can be older (console_journal.overlay)."""
    return (row['kind'] in MAIL_KINDS and row['status'] == 'pending' and not row.get('approval_unverified')
            and row.get('pending_apply') in RECORDED)


def saved_note(rows, held=None, offices=None, skip=None):
    """Letters G approved here that the served copy does not show as used, each by office with a link, and the letter
    check's reason when it holds one (mail_context's held_mail). AGE-3184 live 12-18 08:1x: G approved Santa Maria
    and Paso Robles at 08:10; then Home said "Nothing needs your decision", Approve said "Nothing to approve" and no
    page named the two letters, so it looked as if they had vanished. The words never say whether a letter is in
    Drafts or when it gets there (console_review.approved_check). skip: the letter the page already names."""
    approved = [r for r in rows if _saved(r)]
    saved = [r for r in approved if r['id'] != skip]
    if not saved:
        return ''
    items = []
    for r in saved:
        name = (offices or {}).get(r['id'], (None, None))[1] or console_layout.words(r['agency_id'])
        why = (held or {}).get(r['id'])
        items.append('<li><a href="/review?id=%s">%s</a>%s</li>' % (esc(r['id']), esc(name), esc(': ' + why) if why else ''))
    # The receipt above already names one letter. Make clear this is a count of the others.
    count = len(saved)
    head = 'You approved %d%s %s. %s' % (count, ' other' if count < len(approved) else '',
                                           'letter' if count == 1 else 'letters', console_review.approved_check(count))
    return ('<section class="approved-waiting" role="status"><h2>%s</h2><p>%s</p>'
            '<ul class="named">%s</ul></section>' % (esc(SAVED_HEAD), esc(head), ''.join(items)))


def letters_note(rows, offices=None, skip=None):
    """The letters on their way after "Send this letter", and those of them that need a look, each with its first sentence."""
    items = ['<li><a href="/review?id=%s">%s</a>: %s</li>' % (
        esc(r['id']), esc((offices or {}).get(r['id'], (None, None))[1] or console_layout.words(r['agency_id'])), esc(r['letter']['short']))
        for r in rows if r['id'] != skip and r.get('letter') and r['letter']['state'] in ('waiting', 'sending', 'not_sent', 'unknown')]
    return ('<section class="approved-waiting" role="status"><h2>Sending</h2><ul class="named">%s</ul></section>' % ''.join(items)
            if items else '')


def outcomes_note(source, rows, offices, skip):
    """Keep late refusals and failed placement visible after the operator has opened another letter."""
    rows = [r for r in rows if r['id'] != skip and r['kind'] in MAIL_KINDS and not r.get('letter')]
    refused = [r for r in rows if r['status'] == 'pending' and (r.get('pending_apply') or '').startswith('not applied: ')]
    approved = [r for r in rows if r['status'] == 'approved' and not r.get('approval_unverified')]
    failed = []
    try:
        if approved:
            failed = [r for r, mail in zip(approved, deliveries(source, approved))
                      if not mail.sent and not mail.doubt and mail.sure_copy.get('state') in ('failed', 'refused')]
    except ERRORS:
        pass  # An unreadable history is not evidence of a failure for any particular letter.
    if not (refused or failed):
        return ''
    items = []
    for row, label in [(r, 'Choice declined') for r in refused] + [(r, 'Drafts save failed') for r in failed]:
        name = offices.get(row['id'], (None, None))[1] or console_layout.words(row['agency_id'])
        items.append('<li><a href="/approve?done=%s">%s</a> · %s</li>' % (esc(row['id']), esc(name), label))
    return '<section class="draft" aria-label="Letters to check"><ul class="named">%s</ul></section>' % ''.join(items)


def pending(rows, model, today):
    """Exact agency/request match; unknown deadlines do not outrank known overdue ones."""
    from . import console_home

    def key(row):
        office = model.get('mail_offices', {}).get(row['id'], (row['agency_id'], None))[0]
        days, _, _ = console_home._overdue(model, office, row['request_id'], today)
        return (days is None, -(days or 0), row.get('created_at') or '9999', row['id'])

    ready = model.get('ready_mail', ())
    return sorted((row for row in rows if _awaiting(row) and row['id'] in ready), key=key)


def inbound(row, model, *, source=None):
    from . import referral_replies
    referral = referral_replies.marked(row)
    if row['kind'] not in REPLY_KINDS and not referral:
        return ''
    doc = model['received'].get('doc') or {}
    matches = [item for item in doc.get('items') or [] if isinstance(item, dict)
               and (item.get('item_id'), item.get('agency_id'), item.get('request_id')) ==
               (row['item_id'], row['agency_id'], row['request_id'])]
    message = matches[0] if len(matches) == 1 else {}
    date = console_board._day(message.get('received_at'))
    text = message.get('text')
    out = '<section class="draft"><h2>They wrote%s</h2>' % (
        ' on %s %d, %d' % (date.strftime('%b'), date.day, date.year) if date else '')
    if not isinstance(text, str) or not text.strip():
        basis = message.get('mail_basis' if referral else 'kind_basis')
        quote = basis.get('quote') if isinstance(basis, dict) else None
        if referral and isinstance(quote, str) and quote.strip() and referral_replies.bound(row, doc, source=source):
            office = esc(urlquote(row['agency_id'], safe=''))
            return (out + '<p>From their reply</p><blockquote>%s</blockquote>'
                    '<a href="/asks?agency=%s">Read the office history</a></section>' % (esc(quote[:240]), office))
        out += '<p>The full message could not be loaded.</p>'
        if isinstance(quote, str) and quote.strip():
            out += '<p>Part of their message:</p><blockquote>%s</blockquote>' % esc(quote)
    else:
        out += '<pre>%s</pre>' % esc('\n'.join(text.splitlines()[:2]))
        if len(text.splitlines()) > 2:
            out += '<details><summary>Read all</summary><pre>%s</pre></details>' % esc(text)
    return out + '</section>'


def receipt(source, row, office=None):
    """Plain words for the last action on a letter."""
    return _receipt(source, row, office)[0]


def _receipt(source, row, office=None):
    """Return the words for the last action and whether that letter still needs the screen."""
    if row.get('letter') and row['letter']['words']:
        return row['letter']['words'], False
    if row.get('approval_unverified') == 'untrusted':  # its check ran and failed, so never call it G's approval
        return 'An approval is on record, but we could not confirm it came from you, so it was not used.', True
    if row.get('approval_unverified'):  # not verified at all: its origin is unknown
        return 'An approval is on record, but the system cannot check whether it came from you, so it is not used yet.', True
    if row['status'] != 'approved':
        choice = row.get('pending_apply') or ''
        if choice.startswith('not applied: '):
            return console_layout.not_used(choice), True
        if choice == 'pending apply: edit' and row.get('edit_pending'):
            return ('Edit saved for review. Nothing was approved or sent. '
                    'Check again after an independent reader reviews your changes.'), True
        if choice == EDIT_WAITING:
            return ('Edit and approval saved. This letter can go to Drafts only after an independent reader checks '
                    'the edit and today’s checks pass. Nothing was sent.'), False
        if choice in RECORDED:
            return ('Your approval is saved. The system has not checked it yet, and we do not know yet whether it is in '
                    'your mail Drafts.'), False
        return 'This letter is not approved yet.', True
    try:
        mail = Delivery(source, row)
        doubt = mail.doubt
        if doubt == 'send':
            return 'We do not know yet whether this letter was sent. Check Draft history before sending it.', True
        if mail.sent:  # of this version's own mail the note knows the day
            return (mail.sent == 'mail' and mail_drafts.sent_note(mail.copy)
                    or 'This letter, or an earlier version of it, was already sent. Check Draft history before sending again.'), False
        placement = mail.copy  # a malformed entry for this letter is unreadable, even if delivery is uncertain
    except ERRORS:
        return 'Approved. We could not check whether it is in your mail Drafts.', True
    state = None if doubt else placement.get('state')
    if state in COPIED and placement.get('left_drafts'):
        return 'Approved, not sent. The copy we put in your mail Drafts is no longer there.', True
    if state in COPIED:
        return ('In your Drafts. Send it when ready. (%s, at the last check.)' %
                (office or console_layout.words(row['agency_id']))), False
    if state in ('failed', 'refused'):
        reason = {'imap_append_failed': 'The mail service declined the save.',
                  'imap_select_failed': 'The mail service could not open Drafts.',
                  'imap_failed': 'The connection to your mail service failed.',
                  'body_has_draft_residue': 'Remove the template notes and have the letter checked again.',
                  'drafts_checks_not_clear': 'The letter’s current checks did not pass. No new copy was added.',
                  'drafts_copy_unconfirmed': 'A copy may already be there, but we could not confirm its text. No new copy was added.'}.get(
            placement.get('code'), '')
        return ('Approved. Saving it to your mail Drafts %s. Check Drafts first, then open the approved letter for your options.' %
                ('failed' if state == 'failed' else 'was refused') + (' ' + reason if reason else '')), True
    if state == 'superseded':
        return 'Approved. A newer version replaced the copy in your mail Drafts.', True
    # A known result is said plainly. No result is not proof of absence (an interrupted save may have worked).
    return ('Approved. We do not know yet whether it is in your mail Drafts. Look there before you save or send another copy.'), False


def serve(handler):
    from .admin_panel import DRAFT_ID

    try:
        pairs = parse_qsl(handler.path.partition('?')[2], keep_blank_values=True, strict_parsing=True, max_num_fields=1)
    except ValueError:
        return handler._fail(400)
    field, ident = pairs[0] if pairs else ('', '')
    if pairs and (field not in ('id', 'done') or not DRAFT_ID.fullmatch(ident)):
        return handler._fail(400)
    options = handler.options
    source = options['source']
    try:
        rows = {row['id']: row for row in source.queue_rows()}
        if field == 'done' and (ident not in rows or rows[ident]['kind'] not in MAIL_KINDS):
            return handler._fail(404)
        model = (console_board.load(options['project'], options['run_id'], source) if options['run_id'] else
                 {'timeline': {}, 'received': {}})
        model.update(ask_ledger.mail_context(source, rows.values()))
        from .console_page_facts import letter_offices, list_names
        model['mail_offices'] = letter_offices(model['mail_offices'], list_names(options['project'], options['run_id']))
        queue = pending(rows.values(), model, datetime.now(ZoneInfo('America/Los_Angeles')).date())
        ids = [row['id'] for row in queue]
        note = ''
        last_seen = ident if field == 'done' else None
        other_outcomes = outcomes_note(source, rows.values(), model['mail_offices'], last_seen)
        if field == 'done':
            _, office = model['mail_offices'].get(ident, (None, None))
            last = rows[ident]
            words, stay = _receipt(source, last, office)
            approved = last['status'] == 'approved' or (_saved(last) and last.get('pending_apply') != EDIT_WAITING)
            note = ('<p class="draft" role="status">%s</p><p><a href="/review?id=%s">Open the letter%s</a></p>' % (
                esc(words), esc(ident), ' you just approved' if approved and not last.get('letter') else ''))
            if stay and (ident not in ids or last.get('edit_pending')):
                title = 'Letter to ' + (office or console_layout.words(last['agency_id']))
                others = [item for item in ids if item != ident]
                hold = (model.get('held_mail') or {}).get(ident)
                if hold and last['status'] == 'pending' and not last.get('edit_pending'):
                    note += '<p>%s</p>' % esc(hold)
                links = '<a href="/approve?done=%s">Check again</a>' % esc(ident)
                if others:
                    links += ' · <a href="/approve?id=%s">Continue to next letter</a>' % esc(others[0])
                count = '<p>%d left</p>' % len(others) if others else ''
                return handler._send(200, console_layout.shell('Approve', '%s<h1>%s</h1>%s<p>%s</p>%s' % (
                    count, esc(title), note, links, other_outcomes), active='Approve'))
            if stay:
                field = 'id'  # A refused choice can be made again here when the current wording is ready.
        note += other_outcomes
        note += letters_note(rows.values(), model['mail_offices'], last_seen)
        blocked = held_note(rows.values(), queue, model.get('held_mail'), model.get('mail_offices'))
        saved = saved_note(rows.values(), model.get('held_mail'), model.get('mail_offices'),
                           last_seen)  # only when nothing waits: one letter at a time
        if field == 'id' and ident not in ids:
            return handler._fail(404)
        if not queue:
            # AGE-3184 live 12-17 (GET only): with every letter on hold the page read "Approve" then "5 drafts are on
            # hold:", so G had to work out from the list that there was nothing to approve. The answer comes first.
            body = ('<section class="task"><h2>Nothing to approve</h2>%s</section>' % blocked if blocked else
                    '<p>All caught up. No letters wait for your approval.</p>')
            overview = '<p>%s</p>' % console_layout.overview_link('See all tasks')
            return handler._send(200, console_layout.shell('Approve', '<h1>Approve</h1>' + note + body + overview + saved,
                                                           active='Approve'))
        index = ids.index(ident) if field == 'id' else 0
        row = queue[index]
        next_id = ids[(index + 1) % len(ids)] if len(ids) > 1 else None
        links = '<a href="/approve?id=%s">Skip</a> · ' % esc(next_id) if next_id else ''
        links += '<a href="/review?id=%s">Full review</a>' % esc(row['id'])
        # AGE-3184: the order sentence only when there is an order to explain (two letters or more).
        order = ' Most overdue first, then the oldest.' if len(ids) > 1 else ''
        header = (blocked + '<p id="approve-queue">Letter %d of %d.%s</p>' % (index + 1, len(ids), order) +
                  '<nav aria-label="Letters to approve">%s</nav>' % links + inbound(row, model, source=source))
    except ERRORS:
        return handler._fail(503)
    return console_review._show(handler, row['id'], 200, None, queue_header=header, rows=rows,
                                queue_note=note, remaining=len(ids))
