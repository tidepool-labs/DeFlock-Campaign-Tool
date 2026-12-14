"""One pending mail draft at a time, using the existing signed review forms."""
from datetime import datetime
from urllib.parse import parse_qsl
from zoneinfo import ZoneInfo

from . import approval_queue, ask_ledger, console_board, console_layout, console_review, mail_drafts, mail_send
from .ask_gate import MAIL as MAIL_KINDS
from .outcomes.reading import esc

PATHS = ('/approve',)
NAV = None  # already a primary tab
REPLY_KINDS = {'reply-extension', 'appeal-denial', 'fee-reply', 'followup-missing-records'}
RECORDED = {'pending apply: approve', 'pending apply: phone_approve'}
ERRORS = (approval_queue.ApprovalQueueError, mail_drafts.MailDraftError, mail_send.MailSendError,
          OSError, ValueError, KeyError, TypeError)
# AGE-894: one plain guide on the phone review page. Approval never sends; G presses Send in his own mail app.
GUIDE = ('<div class="approve-guide" id="approve-guide"><p><strong>How to send this</strong></p><ol>'
         '<li>Read the draft below. To change it, tap Edit draft, then Save edit.</li>'
         '<li>Tap Approve (your phone asks for Face ID or your passcode).</li>'
         '<li>After the next records run verifies your approval, reopen this draft. Use the copy in your mail '
         'app’s Drafts if it was saved there, or follow the copy instructions. Press Send in your mail app once.</li></ol>'
         '<p>Nothing is ever sent from this console.</p>'
         '<p><a href="#draft-editor">Read and edit</a> <a href="#phone-approval">Approve</a></p></div>')
def send_yourself():
    """Manual handoff only: do not start a new thread or copy addressing into a compose link."""
    return ('<section class="draft" id="send-yourself"><h2>Send it from your mail app</h2>'
            '<p>Copy the approved message body without changing it. In your mail app, check the right '
            'recipient, subject, thread and any attachments before pressing Send once. If any details are '
            'missing, verify them before sending. Nothing is sent from this console.</p>'
            '<p><a class="send-yourself" href="#approved-message">Go to approved message body</a></p></section>')


def _awaiting(row):
    return (row['kind'] in MAIL_KINDS and row['status'] == 'pending'
            and not row.get('approval_unverified') and row.get('pending_apply') not in RECORDED)


def held_note(rows, approvals):
    count = sum(_awaiting(r) for r in rows) - len(approvals)
    if not count:
        return ''
    return ('<p role="status">%d draft%s on hold. <a href="/drafts?state=pending">Review pending drafts</a></p>'
            % (count, 's' if count != 1 else ''))


def pending(rows, model, today):
    """Exact agency/request match; unknown deadlines do not outrank known overdue ones."""
    # Home's oversight module renders navigation at import time. Wait until
    # the route registry has finished discovering this page.
    from . import console_home

    def key(row):
        office = model.get('mail_offices', {}).get(row['id'], (row['agency_id'], None))[0]
        days, _, _ = console_home._overdue(model, office, row['request_id'], today)
        return (days is None, -(days or 0), row.get('created_at') or '9999', row['id'])

    ready = model.get('ready_mail', ())
    return sorted((row for row in rows if _awaiting(row) and row['id'] in ready), key=key)


def inbound(row, model):
    if row['kind'] not in REPLY_KINDS:
        return ''
    doc = model['received'].get('doc') or {}
    matches = [item for item in doc.get('items') or [] if isinstance(item, dict)
               and (item.get('item_id'), item.get('agency_id'), item.get('request_id')) ==
               (row['item_id'], row['agency_id'], row['request_id'])]
    message = matches[0] if len(matches) == 1 else {}
    date = console_board._day(message.get('received_at'))
    text = message.get('text')
    out = '<section class="draft"><h2>They wrote%s</h2>' % (f' ({date.isoformat()})' if date else '')
    if not isinstance(text, str) or not text.strip():
        basis = message.get('kind_basis')
        quote = basis.get('quote') if isinstance(basis, dict) else None
        out += '<p>The full message could not be loaded.</p>'
        if isinstance(quote, str) and quote.strip():
            out += '<p>Excerpt from the records:</p><blockquote>%s</blockquote>' % esc(quote)
    else:
        out += '<pre>%s</pre>' % esc('\n'.join(text.splitlines()[:2]))
        if len(text.splitlines()) > 2:
            out += '<details><summary>Read all</summary><pre>%s</pre></details>' % esc(text)
    return out + '</section>'


def receipt(source, row, office=None):
    if row.get('approval_unverified'):
        return 'Approval recorded. It still needs verification.'
    if row['status'] != 'approved':
        return ('Approval recorded. It still needs verification. No Drafts placement confirmed.'
                if row.get('pending_apply') in RECORDED else 'No verified approval for this draft yet.')
    try:
        revision = row['revision']
        sends = [event for event in source.send_results() if event['queue_id'] == row['id']]
        if any(event['state'] == 'sent' for event in sends):
            return 'This request has a recorded delivery for this draft or an earlier revision. Review the draft history.'
        if any(event['state'] not in ('failed', 'refused') for event in sends):
            return 'Delivery is unresolved. Review the draft history.'
        placed = [event for event in source.mail_drafts()
                  if event['queue_id'] == row['id'] and event['revision'] == revision]
        placements = [event['state'] for event in placed]
    except ERRORS:
        return 'Approved. We could not confirm Drafts placement.'
    if placed and mail_drafts.sent_note(placed[-1]):
        return mail_drafts.sent_note(placed[-1])
    if placements and placements[-1] in ('placed', 'found_existing'):
        return 'In Drafts ✓ %s / %s (as of the last check).' % (office or row['agency_id'], row['request_id'])
    reason = {'failed': 'placement failed', 'refused': 'placement was refused',
              'superseded': 'the mailbox copy was superseded'}.get(placements[-1] if placements else '',
                                                                 'no placement has been confirmed')
    return 'Approved. Not yet in Drafts — %s.' % reason


def serve(handler):
    from .admin_panel import DRAFT_ID

    try:
        pairs = parse_qsl(handler.path.partition('?')[2], keep_blank_values=True, strict_parsing=True, max_num_fields=1)
    except ValueError:
        return handler._fail(400) or True
    field, ident = pairs[0] if pairs else ('', '')
    if pairs and (field not in ('id', 'done') or not DRAFT_ID.fullmatch(ident)):
        return handler._fail(400) or True
    options = handler.options
    source = options['source']
    try:
        rows = {row['id']: row for row in source.queue_rows()}
        if field == 'done' and (ident not in rows or rows[ident]['kind'] not in MAIL_KINDS):
            return handler._fail(404) or True
        model = (console_board.load(options['project'], options['run_id']) if options['run_id'] else
                 {'timeline': {}, 'received': {}})
        model.update(ask_ledger.mail_context(source, rows.values()))
        note = ''
        if field == 'done':
            _, office = model['mail_offices'].get(ident, (None, None))
            note = '<p class="draft" role="status">%s</p>' % esc(receipt(source, rows[ident], office))
        queue = pending(rows.values(), model, datetime.now(ZoneInfo('America/Los_Angeles')).date())
        blocked = held_note(rows.values(), queue)
        ids = [row['id'] for row in queue]
        if field == 'id' and ident not in ids:
            return handler._fail(404) or True
        if not queue:
            handler._send(200, console_layout.shell('Approve', '<h1>Approve</h1>' + note +
                          (blocked or '<p>All caught up. No mail drafts need approval.</p>'), active='Approve'))
            return True
        index = ids.index(ident) if field == 'id' else 0
        row = queue[index]
        next_id = ids[(index + 1) % len(ids)] if len(ids) > 1 else None
        links = '<a href="/approve?id=%s">Skip</a> · ' % esc(next_id) if next_id else ''
        links += '<a href="/review?id=%s">Full review</a>' % esc(row['id'])
        header = (note + blocked + '<p id="approve-queue">%d of %d · most overdue first, then oldest draft</p>' % (index + 1, len(ids)) +
                  '<nav aria-label="Approval queue">%s</nav>' % links + inbound(row, model))
    except ERRORS:
        handler._fail(503)
        return True
    return console_review._show(handler, row['id'], 200, None, queue_header=header, rows=rows)
