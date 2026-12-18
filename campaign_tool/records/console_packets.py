"""Loopback packet decisions only: no site-change writer, switch changes or transport."""
import hmac
import urllib.parse
from datetime import datetime
from zoneinfo import ZoneInfo

from . import console_journal, public_packets as pp
from .console_oversight import _journal_actor
from .console_snapshot import LiveSource, SnapshotSource
from .outcomes.reading import esc
from . import console_layout
from .console_page_facts import agency_name, agency_names

ROUTES = {"/packets/approve": "signature", "/packets/reject": "reason"}

# ---- plain words for G (AGE-3184) ---------------------------------------------------------------------------
PURPOSE = "Updates proposed for the public site. None goes out without your signature. Signing does not publish it."
KIND_WORDS = {"document": "Document", "summary": "Summary", "finding": "Finding", "site_update": "Site update"}
# The exact text G signs stays visible and word for word: the read-only rehearsal (rehearse_findings) checks it.
STYLE = """
.packet{border-top:1px solid var(--line);padding:.25rem 0 1rem}.says{white-space:pre-wrap}
.packet pre{font-size:.85rem;background:var(--paper);border-radius:.5rem;padding:.75rem}
.decide{display:grid;gap:.75rem;margin-top:1rem}.decide form{display:grid;gap:.4rem}.decide button{width:100%}
.tech{font-size:.9rem;color:var(--muted)}
"""


def _count(n, one, many=None):
    return "%d %s" % (n, one if n == 1 else (many or one + "s"))


def _day(value):
    """An ISO time as a Pacific calendar day ("Dec 10"); None when it is not a time."""
    try:
        moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return None if moment.tzinfo is None else console_layout.day(moment.astimezone(ZoneInfo("America/Los_Angeles")), year=False)


def _ends(row):
    """The signing deadline, from the hours left (newer rows) or the end time (older ones)."""
    hours = row.get("hours_to_expiry")
    if type(hours) is int:
        return "sign today" if hours < 24 else "sign within " + _count(hours // 24, "day")
    day = _day(row.get("expires_at"))
    return "sign by " + day if day else ""


def _says(payload, title):
    """The update's own text, read out of the exact text to sign; None when it cannot be found there."""
    _, mark, content = payload.partition("\n--- exact text being approved ---\n")
    head = "\ntitle: %s\ntext:\n" % title
    start, end = content.find(head), content.rfind("\ndocuments:\n")
    if not mark or start < 0 or end < start + len(head):
        return None
    return content[start + len(head):end] or None


def _saved(note):
    """A decision recorded on this console but not yet applied, in plain words. A records update can defer it
    with no reason or refuse it (a stale revision), so no result or reason is promised."""
    if not note:
        return ""
    if str(note).startswith("not applied:"):
        return console_layout.not_used(note, "Your last decision could not be used.")
    return "Your decision is saved but not used yet. A later records update may use it or turn it down."


def _waiting(row):
    """Still needs G: proposed, and no decision of his is saved and waiting to be applied (a refused one is not)."""
    note = str(row.get("pending_apply") or "")
    return row["status"] == "proposed" and (not note or note.startswith("not applied:"))


def _task(rows, token, pinned):
    if pinned or token is None:
        title = "Read-only copy"
        if pinned:
            text = ("%s waiting when this copy was saved." % _count(len(rows), "update was", "updates were")
                    if rows else "Nothing was waiting when this copy was saved.")
        else:
            text = "%s listed. Nothing can be signed on this page." % _count(len(rows), "update")
        return '<section class="task"><h2>%s</h2><p>%s</p></section>' % (title, esc(text))
    waiting = [i for i, row in enumerate(rows, 1) if _waiting(row)]
    if not waiting:
        signed = sum(1 for row in rows if row["status"] == "approved")
        text = ("You signed %s. %s not on the site yet." % (_count(signed, "update"), "It is" if signed == 1 else "They are")
                if signed else "No update waits for you.")
        return '<section class="task"><h2>Nothing to sign</h2><p>%s</p></section>' % esc(text)
    one = len(waiting) == 1
    return ('<section class="task"><h2>%s</h2><p>%s</p><a class="task-primary" href="#packet-%d">%s</a></section>'
            % (esc(_count(len(waiting), "update") + " to sign"),
               "Read it, then sign it or say why not." if one else "Read each one, then sign it or say why not.",
               waiting[0], "Read the update" if one else "Read the first one"))


def _forms(token, row, number):
    hidden = ''.join('<input type="hidden" name="%s" value="%s">' % (k, esc(v))
                     for k, v in (('csrf_token', token), ('id', row['id']), ('revision', row['revision'])))
    out = ['<div class="decide">']
    if row['status'] == 'proposed':
        out.append('<form method="post" action="/packets/approve">%s<label for="sig-%d">To approve: sign the text above '
                   'and paste your signature here</label><textarea id="sig-%d" name="signature" rows="6" required>'
                   '</textarea><button type="submit">Approve</button></form>' % (hidden, number, number))
    out.append('<form method="post" action="/packets/reject">%s<label for="why-%d">To turn it down: say why (only you '
               'see this)</label><textarea id="why-%d" name="reason" rows="3" required></textarea>'
               '<button type="submit">Turn down</button></form>' % (hidden, number, number))
    return ''.join(out) + '</div>'


def _title(title):
    """A written packet title, or "" when the title is one code ("deployment-authorization"): the heading then says
    what the update is about instead (AGE-3184 census 12-16: "Deployment authorization" over "Finding about ...").
    The exact text to sign below keeps the title word for word (AGE-3184 live census 12-15)."""
    text = str(title or "")
    return "" if text and " " not in text and ("-" in text or "_" in text) else text


def _signed_line(rows, token, pinned):
    """The line a signed packet carries under its heading. AGE-3184 census of main 6678b5a6 (12-18, throwaway copy, GET
    only): with nothing to sign the box read "You signed 1 update. It is not on the site yet." and the one packet below
    it said "You signed this. It is not on the site yet." again. When the box has said it (nothing waits for G), a list
    of signed packets says nothing more; beside a packet whose decision is saved, each signed one keeps "You signed
    this." so G can tell them apart. While a packet still waits, the box does not say it, so the row keeps both."""
    if pinned or token is None or any(_waiting(row) for row in rows):
        return 'You signed this. It is not on the site yet.'
    return '' if all(row['status'] == 'approved' for row in rows) else 'You signed this.'


def _packet(row, number, token, source, names=None, signed_line='You signed this. It is not on the site yet.'):
    kind = KIND_WORDS.get(row['kind']) or console_layout.words(row['kind']) or 'Update'
    what = kind + (" about " + agency_name(row['agency_key'], names) if row.get('agency_key') else "")
    if row.get('request_id'):
        what += ", request " + str(row['request_id'])
    proposed = _day(row.get('proposed_at'))
    when = "; ".join(bit for bit in ("proposed " + proposed if proposed else "",
                                     _ends(row) if row['status'] == 'proposed' else "") if bit)
    when = when[:1].upper() + when[1:] + "." if when else ""
    title = _title(row['title'])
    line = " ".join(bit for bit in (what + "." if title else "", when) if bit)
    out = ['<section class="packet" id="packet-%d"><h2>%s</h2>%s' % (
        number, esc(title or what), "<p>%s</p>" % esc(line) if line else "")]
    if row['status'] == 'approved' and signed_line:
        out.append('<p>%s</p>' % signed_line)
    if row.get('pending_apply'):
        out.append('<p role="status">%s</p>' % esc(_saved(row['pending_apply'])))
    if row['status'] == 'proposed':
        payload = source.packet_payload(row['id']).decode('utf-8')
        says = _says(payload, row['title'])
        if says:
            out.append('<h3>What it says</h3><p class="says">%s</p>' % esc(says))
        out.append('<h3>Text to sign</h3><pre>%s</pre>' % esc(payload))
    if token is not None:
        out.append(_forms(token, row, number))
    out.append('<details class="tech"><summary>Technical details</summary><dl>%s</dl>%s</details>' % (''.join(
        '<dt>%s</dt><dd>%s</dd>' % (esc(k), esc(row[k])) for k in (
            'id', 'kind', 'agency_key', 'request_id', 'source', 'revision', 'status',
            'proposed_at', 'age_hours', 'expires_at')),
        '<p>%s</p>' % esc(row['pending_apply']) if row.get('pending_apply') else ''))
    return ''.join(out) + '</section>'


def render(project, token, source=None, names=None):
    """token None (a read-only export) renders the packets and their exact payloads without any form. names:
    console_page_facts.agency_names(), so each agency reads by its own name; None or {} keeps the key as words."""
    source = source or LiveSource(project)
    rows = source.packets_pending()
    switch = source.packets_status()["switch"]
    pinned_read_only = token is None and isinstance(source, SnapshotSource)
    out = [console_layout.start("Update packets", "Packets", page_style=STYLE, task=True), '<h1>Update packets</h1>',
           '<p class="purpose">%s</p>' % esc(PURPOSE), _task(rows, token, pinned_read_only)]
    signed_line = _signed_line(rows, token, pinned_read_only)
    out += [_packet(row, number, token, source, names, signed_line) for number, row in enumerate(rows, 1)]
    # AGE-3184 census 12-16: the box read "Packets switch: OFF. Approve records G's signed decision only. Nothing is sent,
    # published or written to site-changes. Writing remains a separate CLI step." G reads it in his own words now; the
    # switch's raw value stays for checking in its own fold after the box (the findings rehearsal's packet-page grammar
    # allows no fold inside a fold, and reads "Packets switch: OFF.").
    # A read-only copy has no Approve button, and its task box already says it is a copy: say neither again.
    out.append(console_layout.run_details(
        '<p>Nothing is sent or published from this page, and nothing goes to the website.</p>' if token is None else
        '<p>Approve saves your signed choice only. Nothing is sent or published from this page, and nothing goes to '
        'the website. That is a separate step the team takes.</p>'))
    out.append('<details class="tech"><summary>Technical details</summary><p>Packets switch: %s.</p>%s</details>' % (
        esc(switch), '<p>Pending packets from the pinned export (not the live queue).</p>' if pinned_read_only else ''))
    return '\n'.join(out + ['</main></body></html>'])


def _names(options):
    """The agencies' own names for this run, or {} (keys read as words). A fact sheet that cannot be read never
    stops the packets page from showing what waits for G."""
    if not options.get('run_id'):
        return {}
    try:
        return agency_names(options['project'], options['run_id'])
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {}


def serve(handler):
    path = urllib.parse.urlsplit(handler.path)
    if path.path != '/packets' or path.query:
        return False
    try:
        options = handler.options
        page = render(options['project'], handler.csrf_token(), options['source'], _names(options))
    except (pp.PacketError, OSError, ValueError, KeyError, TypeError):
        handler._send(503, console_layout.start('Update packets', 'Packets', task=True) +
                      '<h1>Update packets</h1><p class="diag" role="status">The update packets could not be read. '
                      'This does not mean there are none. Try again after the next records update.</p>'
                      + console_layout.END + '\n')
    else:
        handler._send(200, page)
    return True


def post(handler):
    if handler.path not in ROUTES:
        return False
    from . import console_origin
    if not console_origin.request_ok(handler, post=True):
        handler._fail(403)
        return True
    fields = handler._body()
    if isinstance(fields, int):
        handler._fail(fields)
        return True
    field = ROUTES[handler.path]
    if set(fields) != {'csrf_token', 'id', 'revision', field}:
        handler._fail(400)
        return True
    if not hmac.compare_digest(fields['csrf_token'].encode('utf-8'), handler.server.csrf_token.encode('ascii')):
        handler._fail(403)
        return True
    if not pp.PACKET_ID.fullmatch(fields['id']) or not fields['revision'].isascii() or not fields['revision'].isdigit() or len(fields['revision']) > 10:
        handler._fail(400)
        return True
    if handler.server.decisions_dir is not None:  # journal mode: checked against the snapshot, journaled, never written
        if console_journal.packet(handler, field, fields['id'], int(fields['revision']), fields[field].replace('\r\n', '\n')):
            handler._send(303, '', location='/packets')
        return True
    try:
        project, revision = handler.server.options['project'], int(fields['revision'])
        if field == 'signature':
            pp.approve(project, fields['id'], fields[field].replace('\r\n', '\n'), revision=revision)
        else:
            pp.decide(project, fields['id'], 'rejected', _journal_actor(handler.actor or handler.server.actor),
                      revision=revision, reason=fields[field])
    except pp.PacketError as error:
        handler._fail(403 if error.code == 'approval_required' else 400 if error.code == 'reason_invalid' else
                      409 if error.code in ('packet_unknown', 'packet_stale', 'packet_not_open', 'packet_expired') else 503)
    except OSError:
        handler._fail(503)
    else:
        handler._send(303, '', location='/packets')
    return True
