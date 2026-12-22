"""Settings: what the console may send and when it drafts reminders. Read-only; no transports.

G-facing text is plain English (AGE-3184). File names, commands, the time zone and the approval-check wording
stay in the collapsed "Technical details" and "About this data" boxes.
"""
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from . import approval_anchor_status, console_layout, console_snapshot, followup_clock, mail_drafts, mail_send, public_packets, public_updates
from .outcomes.reading import esc

PURPOSE = "What this console may send, and when it drafts reminders. Nothing can be changed on this page."
STYLE = """
.settings dl{display:grid;grid-template-columns:minmax(8rem,auto) 1fr;gap:.35rem 1rem;margin:.5rem 0}
.settings dt{color:var(--muted)}.settings dd{margin:0;font-weight:600}
.settings ul{padding-left:1.2rem}.settings li{margin:.35rem 0}
.settings details{border-top:1px solid var(--line);font-size:.93rem}
@media(max-width:420px){.settings dl{grid-template-columns:1fr;gap:0}.settings dd{margin-bottom:.5rem}}
"""
_SWITCH = {"ON": "On", "OFF": "Off", "KILLED": "Stopped by the emergency stop"}
# AGE-3184 live 12-17: "Your approvals" (heading, or Home's "Approvals:") over "Your approvals can be checked and take
# effect." said it twice in stiff words. The wait sentence keeps its subject: Home also shows it alone at the top.
_APPROVALS = {approval_anchor_status.OK: "Working. Each one is checked before it is used.",
              approval_anchor_status.UNAVAILABLE:
                  "Your approvals are saved, but they wait until the approval check works again.",
              # An older or unreadable saved copy is not proof that the check is broken (AGE-3184 review).
              approval_anchor_status.UNKNOWN: "Not known. This saved copy does not show whether the approval check works."}
_UNPINNED = "This page cannot tell. Each approval is still checked when it is used."
# A supplied drafts setting is not a checked mailbox: only placing a letter touches the mailbox.
_DRAFTS = {None: "Not set up. Approved letters are not put in your email Drafts.",
           True: "Set up. Approved letters go to your email Drafts. The mailbox is only checked when a letter "
                 "is placed, and you are told if that fails.",
           False: "The drafts folder settings could not be read, so approved letters cannot go to your Drafts."}
# AGE-3184 live 12-17: the live console reads a pinned copy, so G read "This saved copy of the records does not include
# the reminder settings." on every visit: the internal copy, not the fact he needs.
NO_SAVED_REMINDERS = "This page cannot show the reminder settings."


def _row(label, value):
    return '<dt>%s</dt><dd>%s</dd>' % (esc(label), esc(value))


def _tech(*paragraphs):
    """Collapsed debugging box; each paragraph is trusted HTML (record text already escaped)."""
    return ('<details class="tech"><summary>Technical details</summary>%s</details>'
            % ''.join('<p>%s</p>' % p for p in paragraphs))


def _reminder(effective):
    if effective['autonomy'] != 'draft':
        return 'Off. No reminder drafts.'
    wait, notice = effective['silence_after_days'] + 1, effective['notice_after_days']
    return ('Drafts a reminder %s after a missed date, then a formal notice %d day%s after you approve the reminder.'
            % ('the day' if wait == 1 else '%d days' % wait, notice, '' if notice == 1 else 's'))


def _reminders(project, source):
    if getattr(source, 'snapshot', False):  # a pinned copy has no sealed settings; never read the local file
        return '<p>%s</p>' % esc(NO_SAVED_REMINDERS)
    settings = followup_clock.load_settings(project)
    everyone = 'All other agencies' if settings['agencies'] else 'All agencies'
    lines = [(everyone, 'default', settings['default'])] + [
        (console_layout.words(key), key, dict(settings['default'], **override))
        for key, override in sorted(settings['agencies'].items())]
    out = ['<p class="diag" role="status">The reminder settings could not be read, so all reminders are off.</p>'
           if settings['invalid'] else '', '<ul>']
    out += ['<li><strong>%s:</strong> %s</li>' % (esc(name), esc(_reminder(effective))) for name, _, effective in lines]
    out.append('</ul>')
    out.append(_tech('Owner-only file <code>followup-settings.json</code>%s; <code>draft</code> makes reminder drafts, '
                     'there is no send value. Agency, autonomy, silence_after_days, notice_after_days:'
                     % (' is invalid: all reminders off' if settings['invalid'] else ''),
                     '<br>'.join('%s, %s, %s, %s' % (esc(key), esc(e['autonomy']), esc(e['silence_after_days']),
                                                     esc(e['notice_after_days'])) for _, key, e in lines)))
    return ''.join(out)


def _switches(source):
    rows, tech = [], []
    for title, label, switch_state, command, payload in (
            ('Public status lines', 'Public updates', source.public_updates_switch, 'public-updates', 'payload'),
            ('Packets', 'Update packets', source.packets_switch, 'public-packets', 'switch-payload')):
        try:
            state = switch_state()
        except (public_updates.PublicUpdatesError, public_packets.PacketError, OSError, ValueError, KeyError, TypeError):
            state = None
        rows.append(_row(label, _SWITCH.get(state, 'Not known')))
        tech.append('%s switch: %s. G uses <code>records %s off --project PROJECT</code> to turn off. To turn on, '
                    'obtain <code>records %s %s --project PROJECT</code>, sign it, then <code>records %s enable '
                    '--project PROJECT --signature-file SIGNATURE</code>. Existing stop files and approval gates '
                    'still apply; this page changes nothing.' % (
                        esc(title), esc(state if state in _SWITCH else 'unavailable (not confirmed ON or OFF)'),
                        command, command, payload, command))
    return rows, tech


def _drafts_readable(drafts_config):
    """None when no drafts setting was given, else whether it loads. Reads the settings file only: no mailbox,
    no password file contents."""
    if not drafts_config:
        return None
    try:
        mail_drafts.load_config(drafts_config)
    except mail_drafts.MailDraftError:
        return False
    return True


def _drafts_text(drafts, source):
    """The Email drafts folder sentence. Without the console's own drafts setting, approved letters can still reach
    G's Drafts at a records update: AGE-3184 live 12-17 this section said "Not set up. Approved letters are not put
    in your email Drafts." while Home and three letter pages said a copy went to his Drafts folder. The records
    update's own copy log (the one those pages read) says which it is; an unreadable log claims neither."""
    if drafts is not None:
        return _DRAFTS[drafts]
    # It says what the log shows, never what the next records update will do (#2581 review): the mailbox or the
    # settings can fail after a copy went there, so a later failed try is said too.
    try:
        rows = source.mail_drafts()
        placed = [row["at"] for row in rows if row.get("state") in ("placed", "found_existing")]
        failed = [row.get("at") for row in rows if row.get("state") == "failed"]
    except (mail_drafts.MailDraftError, OSError, ValueError, KeyError, TypeError, AttributeError):
        return ("Approved letters are not put in your email Drafts right after you approve. We could not read "
                "whether a records update put any there.")
    if not placed:
        return _DRAFTS[None]
    text = ("Approved letters are not put in your email Drafts right after you approve. "
            "Records updates have put them there.")

    def when(at):
        return datetime.strptime(at, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).astimezone(
            ZoneInfo(mail_send.TZ))

    try:
        last, now = max(when(at) for at in placed), datetime.now(ZoneInfo(mail_send.TZ))
    except (TypeError, ValueError, OverflowError):
        return text  # a copy with no readable time: its day is not guessed, nor which try came after it
    text = "%s The last one went there on %s." % (text, console_layout.day(last, year=last.year != now.year))
    later = []
    for at in failed:
        try:
            moment = when(at)
        except (TypeError, ValueError, OverflowError):
            continue  # a failed try with no readable time cannot be put after the last copy
        if moment > last:
            later.append(moment)
    if not later:
        return text
    tried = max(later)
    return "%s A later try on %s did not work." % (text, console_layout.day(tried, year=tried.year != now.year))


def render(project, drafts_config=None, source=None):
    source = source or console_snapshot.LiveSource(project)
    anchor, pinned = approval_anchor_status.from_source(source), approval_anchor_status.pinned(source)
    switch_rows, switch_tech = _switches(source)
    drafts = _drafts_readable(drafts_config)
    out = [console_layout.start('Settings', 'Settings', task=True, page_style=STYLE),
           '<h1>Settings</h1><p class="purpose">%s</p>' % esc(PURPOSE),
           '<section class="task"><h2>Right now</h2><p role="status">Sending is not set up. Nothing can be sent from '
           'here.</p></section>',
           '<section class="task-list settings"><h2>Sending</h2>%s</section>' % _tech(
               'Send settings file: not given to the console.'),
           '<section class="task-list settings"><h2>Your approvals</h2><p>%s</p></section>' % esc(
               _APPROVALS[anchor] if pinned else _UNPINNED),
           '<section class="task-list settings"><h2>Email drafts folder</h2><p>%s</p>%s</section>' % (
               esc(_drafts_text(drafts, source)),
               _tech('Drafts settings file: %s. Change the console\u2019s <code>records panel '
                                           '--mail-drafts-config ...</code> option.' % (
                                               'not given' if drafts is None else 'given and valid' if drafts
                                               else 'given but invalid or unavailable'))),
           '<section class="task-list settings"><h2>Reminders</h2>%s</section>' % _reminders(project, source),
           # AGE-3184 live 12-15: "Public updates / Public updates Off" said the same words twice in a row.
           '<section class="task-list settings"><h2>Publishing</h2><dl>%s</dl>%s</section>' % (
               ''.join(switch_rows), _tech(*switch_tech))]
    details = ['<p role="status" id="approval-anchor">%s</p>' % esc(approval_anchor_status.paragraph(anchor, pinned))]
    if isinstance(source, console_snapshot.SnapshotSource):
        pin = source.pin
        stamp = pin.exported_at
        details.insert(0, '<p>Pinned export readings: run %s; export time: %s.</p>' % (
            esc(pin.run_id), esc(stamp if stamp and stamp != 'unknown time' else 'unavailable')))
    # AGE-3184 census 12-16: the box read "Pinned export readings: run run_...; export time: 2026-...Z. approvals verify.
    # Approval anchor state from the pinned export; ..." Your approvals (above) says it in words; this stays for checking.
    out.append(console_layout.run_details('<details class="tech"><summary>Technical details</summary>%s</details>'
                                          % ''.join(details)))
    return ''.join(out) + console_layout.END + '\n'


def serve(handler):
    if handler.path != '/settings':
        return False
    options = handler.options
    handler._send(200, render(options['project'], handler.server.mail_drafts_config, options['source']))
    return True
