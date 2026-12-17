"""Synthetic Settings acceptance: no live files, transport or decisions."""
import json
import re
import sqlite3
import threading
from contextlib import closing
from datetime import datetime, timezone
from unittest import mock

from campaign_tool.records import console_settings as cs, console_snapshot, public_updates as pu, public_packets as pp
from tests.records.test_admin_panel import Base, Http, RUN, ap
from tests.records.test_console_copy import banned_words
from tests.records.test_console_model import RUN as MODEL_RUN
from tests.records.test_console_snapshot import Panel, RUN2, RUN3, RUN4, tree_state
from tests.approval_signing import Signer

UNREAD_DRAFTS = 'The drafts folder settings could not be read, so approved letters cannot go to your Drafts.'


class SettingsTests(Base):
    def snapshot(self):
        return {str(p.relative_to(self.project)): p.read_bytes()
                for p in self.project.rglob('*') if p.is_file()}

    def render(self, config=None, drafts=None, source=None):
        before = self.snapshot()
        html = cs.render(self.project, config, drafts, source=source)
        self.assertEqual(self.snapshot(), before)
        self.assertNotIn('<form', html)
        self.assertEqual(banned_words(html), [])  # every variant in plain words (AGE-3184); codes only in Technical details
        return html

    def sending(self, html):
        """The Sending rows as {label: value}."""
        rows = html.split('<h2>Sending</h2><dl>', 1)[1].split('</dl>', 1)[0]
        return dict(pair.split('</dt><dd>') for pair in rows.replace('<dt>', '').split('</dd>') if pair)

    def config(self, **changes):
        secret = self.write(self.project / 'password-canary', 'SYNTHETIC-CANARY-CONTENT')
        data = dict(enabled=False, live=False, daily_cap=5, test_recipient='owner@example.invalid',
                    smtp_host='smtp.example.invalid', smtp_user='fixture', smtp_password_file=str(secret),
                    imap_config=str(self.project / 'not-read'), outbox_path=str(self.project / 'outbox.sqlite'))
        data.update(changes)
        return self.write(self.project / 'approvals' / 'send.json', data)

    def test_plain_sentence_at_the_top(self):
        html = self.render()
        task = html.split('<section class="task">', 1)[1].split('</section>', 1)[0]
        self.assertIn('Sending is not set up. Nothing can be sent from here.', task)
        self.assertNotIn('class="task-primary"', html)  # a read-only page has no main button
        self.assertIn('<p role="status">Sending is off. Nothing can be sent now.</p>', self.render(self.config()))

    def test_approval_anchor_status_for_a_live_source_sits_in_run_details_and_keeps_sending_markup(self):
        html = self.render()
        fragment = '<p role="status" id="approval-anchor">Approval anchor state: unknown (no pinned export).</p>'
        self.assertLess(html.index('<details class="run-details">'), html.index(fragment))
        self.assertIn('<h2>Your approvals</h2><p>%s</p>' % cs._UNPINNED, html)
        # AGE-3184 census 12-16: "Emergency stop: Off" read as if sending were off; the row says whether it is in use.
        self.assertEqual(self.sending(html), {'Emergency stop': 'Not in use'})
        self.assertNotIn('approvals verify', html)
        self.assertNotIn('take effect', html)

    def test_working_approvals_say_approval_once_on_settings_and_home(self):
        # AGE-3184 live 12-17: Settings read "Your approvals" over "Your approvals can be checked and take effect.",
        # and Home's System line "Approvals: Your approvals can be checked and take effect." Say it once, plainly.
        from campaign_tool.records import approval_anchor_status as anchor, console_home as home
        working = home.approval_words({'approval_anchor': anchor.OK, 'approval_anchor_pinned': True})
        self.assertEqual(working, 'Working. Each one is checked before it is used.')
        line = home.render_system({'queue': {'state': 'unavailable'}, 'approval_anchor': anchor.OK,
                                   'approval_anchor_pinned': True})
        self.assertIn('<li id="approval-anchor">Approvals: Working. Each one is checked before it is used.</li>', line)
        for state in (anchor.OK, anchor.UNAVAILABLE, anchor.UNKNOWN):  # the other two keep their words
            words = home.approval_words({'approval_anchor': state, 'approval_anchor_pinned': True})
            self.assertEqual(words.lower().count('your approvals'), 0 if state != anchor.UNAVAILABLE else 1, state)
        self.assertEqual(home.approval_words({'approval_anchor': anchor.OK, 'approval_anchor_pinned': False}),
                         cs._UNPINNED)  # a live source still cannot tell

    def test_missing_and_invalid_send_config(self):
        html = self.render()
        for text in ('not given to the console', '<dt>Public updates</dt><dd>Off</dd>',
                     '<dt>Update packets</dt><dd>Off</dd>', 'Public status lines switch: OFF',
                     'records public-updates off', 'records public-packets enable', 'followup-settings.json'):
            self.assertIn(text, html)
        html = self.render(self.project / 'missing.json')
        self.assertIn('We could not read the send settings, so nothing can be sent.', html)
        self.assertEqual(self.sending(html), {'Send settings': 'Could not be read', 'Emergency stop': 'Not known'})
        self.assertIn('the settings file’s own stop file is unknown', html)
        self.assertNotIn(str(self.project), html)

    def test_sending_stops_modes_and_no_password_disclosure(self):
        custom = self.write(self.project / '<stop>', '')
        config = self.config(kill_file=str(custom))
        self.write(self.project / 'approvals' / 'SEND-STOP', '')
        self.write(self.project / 'modes' / 'RECORDS-SEND-STOP', '')
        html = self.render(config, self.project / 'not-read-mailbox')
        self.assertEqual(self.sending(html), dict((  # label/value pairs, not key: value, so the secret scan stays quiet
            ('Turned on', 'No'), ('Can send now', 'No'), ('Daily limit', '5'), ('Sent today', '0'),
            ('Sending mode', 'Test only'), ('Test address', 'owner@example.invalid'), ('Email password', 'Saved'),
            ('Emergency stop', 'In use: nothing can be sent'))))
        for text in ('Stop files present: approvals/SEND-STOP, modes/RECORDS-SEND-STOP, &lt;stop&gt;.',
                     'Sending is off. Nothing can be sent now.', '<p>%s</p>' % UNREAD_DRAFTS):
            self.assertIn(text, html)
        for text in ('SYNTHETIC-CANARY-CONTENT', 'password-canary', str(self.project), '<stop>', 'Set up.'):
            self.assertNotIn(text, html)
        config = self.config(enabled=True, live=True)
        html = self.render(config)
        self.assertEqual((self.sending(html)['Sending mode'], self.sending(html)['Turned on']), ('Real emails', 'Yes'))
        self.assertIn('The emergency stop is on. Nothing can be sent now.', html)  # the stop files still win
        self.assertIn('<p>Not set up. Approved letters are not put in your email Drafts.</p>', html)

    def drafts_box(self, html):
        return html.split('<h2>Email drafts folder</h2>', 1)[1].split('</section>', 1)[0]

    def test_drafts_folder_says_set_up_only_for_a_readable_setting(self):
        # Believable bug: any supplied --mail-drafts-config path read "Connected", even a missing or
        # loose file that makes every placement fail. Only a setting that loads may read "Set up".
        password = self.write(self.project / 'private' / 'pw', 'SYNTHETIC-DRAFTS-CANARY')
        good = self.write(self.project / 'private' / 'drafts.json', dict(
            host='imap.example.invalid', user='owner@example.invalid', password_file=str(password), folder='Drafts'))
        loose = self.write(self.project / 'private' / 'loose.json', good.read_text())
        loose.chmod(0o644)
        inbox = self.write(self.project / 'private' / 'inbox.json', dict(
            host='imap.example.invalid', user='owner@example.invalid', password_file=str(password), folder='INBOX'))
        bad = 'given but invalid or unavailable'
        cases = ((None, 'Not set up. Approved letters are not put in your email Drafts.', 'not given'),
                 (good, 'Set up. Approved letters go to your email Drafts. The mailbox is only checked when a letter '
                        'is placed, and you are told if that fails.', 'given and valid'),
                 (self.project / 'private' / 'missing.json', UNREAD_DRAFTS, bad), (loose, UNREAD_DRAFTS, bad),
                 (inbox, UNREAD_DRAFTS, bad))
        for path, line, tech in cases:
            with self.subTest(path=path):
                box = self.drafts_box(self.render(drafts=path))
                self.assertIn('<p>%s</p>' % line, box)
                self.assertIn('Drafts settings file: %s.' % tech, box)
                self.assertNotIn('Connected', box)
                for hidden in ('SYNTHETIC-DRAFTS-CANARY', str(self.project), 'imap.example.invalid'):
                    self.assertNotIn(hidden, box)
                if path is not good:
                    self.assertNotIn('Set up.', box)

    def test_drafts_folder_says_what_the_records_update_put_there(self):
        # AGE-3184 live 12-17 (GET only): with no drafts setting given to the console this box said "Not set up.
        # Approved letters are not put in your email Drafts." while Home and three letter pages said a copy went to
        # G's Drafts folder: the records update put them there. Contract: with no console setting, the box reads the
        # same copy log those pages read; a copy placed or found there says records updates have put letters there
        # and the last day one went (Pacific, latest placed copy, any order); a failed try after that copy is said
        # with its day (#2581 review: an old copy never promises the next update will place one); none keeps the old
        # line; an unreadable log claims neither; a console setting keeps its own line. Fails if the box says "Not
        # set up" while the log shows copies in Drafts, claims a copy the log does not show, or promises the next
        # records update puts letters there.
        class Placed(console_snapshot.LiveSource):
            def __init__(self, project, rows=(), error=None):
                super().__init__(project)
                self.rows, self.error = list(rows), error

            def mail_drafts(self):
                if self.error:
                    raise self.error
                return self.rows

        def copy(state='placed', at='2026-11-04T20:00:00Z', **extra):
            return {'queue_id': 'q', 'revision': 1, 'state': state, 'at': at, **extra}

        goes = ('Approved letters are not put in your email Drafts right after you approve. '
                'Records updates have put them there.')
        old = 'Not set up. Approved letters are not put in your email Drafts.'
        cases = (  # copy log rows, the box's line
            ([], old),
            ([copy('failed', code='mailbox_unavailable')], old),
            ([copy()], goes + ' The last one went there on Nov 4.'),
            ([copy('found_existing', at='2026-11-05T03:00:00Z')], goes + ' The last one went there on Nov 4.'),  # 7 PM PST
            ([copy(at='2026-11-02T20:00:00Z'), copy('found_existing', at='2026-11-06T20:00:00Z'),
              copy('failed', at='2026-11-09T20:00:00Z', code='mailbox_unavailable')],
             goes + ' The last one went there on Nov 6. A later try on Nov 9 did not work.'),
            # An older success and a newer config failure: the failure is said, nothing is promised.
            ([copy(at='2026-11-02T20:00:00Z'), copy('failed', at='2026-11-03T20:00:00Z', code='config_unavailable'),
              copy('failed', at='2026-11-08T20:00:00Z', code='config_unavailable')],
             goes + ' The last one went there on Nov 2. A later try on Nov 8 did not work.'),
            # A failure before the last copy, or with no readable time, is not called later.
            ([copy('failed', at='2026-11-01T20:00:00Z'), copy(at='2026-11-04T20:00:00Z'), copy('failed', at='bad')],
             goes + ' The last one went there on Nov 4.'),
            ([copy('superseded', at='2026-11-08T20:00:00Z'), copy()], goes + ' The last one went there on Nov 4.'),
            ([copy(sent_from_mail={'at': '2026-11-05T20:00:00Z'})], goes + ' The last one went there on Nov 4.'),
            ([copy(at='2025-12-16T20:00:00Z')], goes + ' The last one went there on Dec 16, 2025.'),
            ([copy(at='not a time')], goes),
            ([copy(at='not a time'), copy('failed', at='2026-11-08T20:00:00Z')], goes),
        )
        with mock.patch.object(cs, 'datetime', wraps=datetime, create=True) as clock:
            clock.now.return_value = datetime(2026, 11, 10, 20, tzinfo=timezone.utc)
            for rows, line in cases:
                for order in (1, -1):
                    with self.subTest(rows=rows, order=order):
                        box = self.drafts_box(self.render(source=Placed(self.project, rows[::order])))
                        self.assertIn('<p>%s</p>' % line, box)
                        self.assertIn('Drafts settings file: not given.', box)
                        self.assertNotIn('Set up.', box)
                        self.assertNotIn('next records update', box)
                        self.assertNotIn('go to your email Drafts', box)
            box = self.drafts_box(self.render(source=Placed(self.project, error=cs.mail_drafts.MailDraftError('x'))))
            self.assertIn('<p>Approved letters are not put in your email Drafts right after you approve. We could not '
                          'read whether a records update put any there.</p>', box)
            self.assertNotIn(old, box)
            self.assertNotIn(goes, box)
            # A console setting keeps its own line whatever the log shows.
            box = self.drafts_box(self.render(drafts=self.project / 'missing.json', source=Placed(self.project, [copy()])))
            self.assertIn('<p>%s</p>' % UNREAD_DRAFTS, box)
            self.assertNotIn(goes, box)

    def test_cap_today_count_and_unavailable_outbox(self):
        config = self.config(enabled=True, live=True, daily_cap=1)
        with closing(sqlite3.connect(self.project / 'outbox.sqlite')) as con:
            con.execute('CREATE TABLE outbox(kind,state,draft_json,sent_at,sending_at)')
            con.executemany('INSERT INTO outbox VALUES(?,?,?,?,?)', [
                ('send_followup', 'sent', '{"intent_id":"recq-a"}', '2026-11-06T12:00:00Z', None),
                ('send_followup', 'sent', '{"intent_id":"recq-b"}', '2026-11-05T12:00:00Z', None)])
            con.commit()
        with mock.patch.object(cs.mail_send, 'datetime', wraps=datetime) as clock:
            clock.now.return_value = datetime(2026, 11, 6, 20, tzinfo=timezone.utc)
            html = self.render(config)
        rows = self.sending(html)
        self.assertEqual((rows['Daily limit'], rows['Sent today'], rows['Can send now']), ('1', '1', 'No'))
        self.assertIn('Today’s limit is reached. Nothing more can be sent today.', html)
        self.write(self.project / 'outbox.sqlite', 'invalid')
        html = self.render(config)
        self.assertEqual(self.sending(html)['Sent today'], 'Not known')
        self.assertIn('We could not check sending, so nothing can be sent now.', html)

    def seed_outbox(self, *stamps):
        with closing(sqlite3.connect(self.project / 'outbox.sqlite')) as con:
            con.execute('CREATE TABLE outbox(kind,state,draft_json,sent_at,sending_at)')
            con.executemany('INSERT INTO outbox VALUES(?,?,?,?,?)', [
                ('send_followup', 'sent', '{"intent_id":"recq-%d"}' % i, stamp, None) for i, stamp in enumerate(stamps)])
            con.commit()

    def test_settings_budget_zone_matches_count(self):
        config = self.config(enabled=True, live=True, daily_cap=5)
        self.seed_outbox('2026-11-04T23:00:00Z')  # Nov 4 15:00 Pacific, Nov 4 23:00 UTC
        counts = {}
        for zone, label in ((None, 'America/Los_Angeles'), ('UTC', 'UTC')):
            if zone:
                self.write(self.project / 'campaign.json', dict(schema_version=1, timezone=zone))
            with mock.patch.object(cs.mail_send, 'datetime', wraps=datetime) as clock:
                clock.now.return_value = datetime(2026, 11, 5, 1, tzinfo=timezone.utc)
                html = self.render(config)
            self.assertIn('Today is counted in %s time' % label, html)
            counts[label] = self.sending(html)['Sent today']
        self.assertEqual(counts, {'America/Los_Angeles': '1', 'UTC': '0'})
        self.write(self.project / 'campaign.json', dict(schema_version=1, timezone='No/Such_Zone'))
        html = self.render(config)
        rows = self.sending(html)
        self.assertEqual((rows['Sent today'], rows['Can send now'], rows['Daily limit']), ('Not known', 'No', 'Not known'))
        self.assertIn('Today’s count is not known', html)
        for text in ('America/Los_Angeles', 'No/Such_Zone', 'SYNTHETIC-CANARY-CONTENT', str(self.project)):
            self.assertNotIn(text, html)

    def test_reminder_overrides_and_invalid_duplicate_settings(self):
        path = self.project / 'followup-settings.json'
        source = console_snapshot.LiveSource(self.project)
        html = self.render(source=source)
        self.assertIn('<li><strong>All agencies:</strong> Off. No reminder drafts.</li>', html)
        self.assertIn('default, off, 0, 10', html)
        self.write(path, dict(schema=cs.followup_clock.SETTINGS_SCHEMA,
                             default=dict(notice_after_days=12),
                             agencies={'alpha-pd': dict(autonomy='draft', silence_after_days=3)}))
        html = self.render(source=source)
        self.assertIn('<li><strong>Alpha pd:</strong> Drafts a reminder 4 days after a missed date, then a formal '
                      'notice 12 days after you approve the reminder.</li>', html)
        self.assertIn('<li><strong>All other agencies:</strong> Off. No reminder drafts.</li>', html)
        self.assertIn('alpha-pd, draft, 3, 12', html)
        for raw in ('invalid', '{"schema":"records-followup-settings-v1","default":{},"default":{}}'):
            self.write(path, raw)
            html = self.render(source=source)
            self.assertIn('The reminder settings could not be read, so all reminders are off.', html)
            self.assertIn('followup-settings.json</code> is invalid: all reminders off', html)

    def switches(self, html):
        rows = html.split('<h2>Publishing</h2><dl>', 1)[1].split('</dl>', 1)[0]
        self.assertNotIn('<h2>Public updates</h2>', html)  # the heading never repeats the first row's name
        return rows.count('<dd>'), [rows.split('<dt>%s</dt><dd>' % name, 1)[1].split('</dd>', 1)[0]
                                    for name in ('Public updates', 'Update packets')]

    def test_public_switches_signed_on_stale_and_killed_are_read_only(self):
        signer = Signer()
        self.addCleanup(signer.close)
        with signer.trust():
            for module in (pu, pp):
                module.init(self.project)
                module.enable(self.project, signer.sign(module.switch_payload(self.project)))
            html = self.render()
            self.assertEqual(self.switches(html), (2, ['On', 'On']))
            self.assertEqual(html.count('switch: ON.'), 2)
            for module in (pu, pp):
                self.write(self.project / module.KILL, '')
            html = self.render()
            self.assertEqual(self.switches(html), (2, ['Stopped by the emergency stop'] * 2))
            self.assertEqual(html.count('switch: KILLED.'), 2)
            for module in (pu, pp):
                (self.project / module.KILL).unlink()
                self.write(self.project / module.JOURNAL, 'invalid\n')
            html = self.render()
            self.assertEqual(self.switches(html), (2, ['Not known', 'Not known']))
            self.assertEqual(html.count('not confirmed ON or OFF'), 2)
        for module in (pu, pp):
            (self.project / module.LOCK).unlink()
        html = self.render()
        self.assertEqual(self.switches(html), (2, ['Not known', 'Not known']))
        self.assertEqual(html.count('not confirmed ON or OFF'), 2)

    def test_http_get_only_query_rejected_no_mutation(self):
        server = ap.build_server(self.project, RUN, actor='operator-1', system=False)
        thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': 0.01}, daemon=True)
        thread.start()
        try:
            before = self.snapshot()
            client = Http(server.server_address[1])
            status, _, html = client.send('GET', '/settings')
            self.assertEqual(status, 200)
            self.assertIn('aria-current="page">Settings', html)
            self.assertNotIn('Pinned export readings:', html)
            self.assertNotIn('<form', html)
            self.assertEqual(client.send('GET', '/settings?x=1')[0], 404)
            self.assertEqual(client.send('POST', '/settings')[0], 404)
            self.assertEqual(self.snapshot(), before)
        finally:
            server.shutdown()
            thread.join(5)
            server.server_close()


class PinnedSettingsTests(Panel):
    def test_settings_names_the_export_pinned_for_each_request(self):
        # A generic reminder warning or a stale run label leaves the operator
        # unable to tell which saved readings Settings is showing.
        self.up()
        for run, stamp, shown in (
                (MODEL_RUN, '2026-11-10T15:01:00Z', '2026-11-10T15:01:00Z'),
                (RUN2, '2026-11-11T16:02:00Z', '2026-11-11T16:02:00Z'),
                (RUN3, None, 'unavailable'),
                (RUN4, '<fixture> & time', '&lt;fixture&gt; &amp; time')):
            with self.subTest(run=run):
                def set_stamp(dest):
                    path = dest / 'EXPORT.json'
                    manifest = json.loads(path.read_text())
                    if stamp is None:
                        manifest.pop('exported_at')
                    else:
                        manifest['exported_at'] = stamp
                    path.write_text(json.dumps(manifest))

                name = self.make_export(run, set_stamp)
                before = tree_state(self.root)
                page = self.get('/settings')
                self.assertEqual(tree_state(self.root), before)
                self.assertEqual(page.count('Pinned export readings:'), 1, page)
                details = page.split('<details class="run-details">', 1)[1].split('</main>', 1)[0]  # the whole box
                self.assertIn(f'<p>Pinned export readings: run {run}; export time: {shown}.</p>', details)
                # AGE-3184 census 12-16: folded under Technical details inside the box, not in its open words; the
                # run line from the footer shares that one fold.
                fold = '<details class="tech"><summary>Technical details</summary><footer class="muted"><p>Run '
                self.assertEqual(details.count('<details class="tech">'), 1, details)
                self.assertRegex(details, re.escape(fold) + r'[^<]*</p></footer><p>Pinned export readings:')
                self.assertEqual(banned_words(page), [])  # the run and time stay in Run details
                top = page.split('<h1>Settings</h1>', 1)[1].split('<details class="run-details">', 1)[0]
                for hidden in (self.pid, str(self.root), name):
                    self.assertNotIn(hidden, top)

    def test_pinned_reminders_are_unobserved_without_reading_local_settings(self):
        # C1: a pinned export has no sealed reminder settings model. Reading the
        # project view would substitute local defaults for an operator's settings.
        self.make_export()
        pin = console_snapshot.Pinner(str(self.root)).pin()
        source = console_snapshot.SnapshotSource(pin)
        before = tree_state(self.root)
        with mock.patch.object(cs.followup_clock, 'load_settings',
                               side_effect=AssertionError('Pinned reminders invoked the local settings reader')) as reader:
            html = cs.render(pin.path, source=source)
        reader.assert_not_called()
        self.assertEqual(tree_state(self.root), before)
        reminders = html.split('<h2>Reminders</h2>', 1)[1].split('<h2>', 1)[0]
        self.assertIn(cs.NO_SAVED_REMINDERS, reminders)
        # AGE-3184 live 12-17: the plain fact, not the internal copy ("This saved copy of the records ...").
        self.assertEqual(reminders.split('</section>', 1)[0], '<p>This page cannot show the reminder settings.</p>')
        self.assertNotIn('saved copy', html.split('<details class="run-details">', 1)[0])
        self.assertNotIn('<ul', reminders)
        self.assertNotIn('followup-settings.json', reminders)
        self.assertNotIn('could not be read', reminders)
