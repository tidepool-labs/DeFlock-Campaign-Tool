"""Synthetic packet decisions over the real loopback server and packet journal."""
import html
import json
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from campaign_tool.records import console_journal, console_packets, public_packets as pp
from tests.records import test_console_manual_events as http_fixture
from tests.records import test_console_snapshot as snapshot_fixture
from tests.records.export_console import console_for
from tests.records.test_console_copy import banned_words, visible_text
from tests.records.test_public_packets import Base, doc


class Packets(Base):
    on_project = ('test_page_approval', 'test_refused', 'test_reject', 'test_guards')
    request = http_fixture.ManualEvents.request
    close_server = http_fixture.ManualEvents.close_server

    def setUp(self):
        super().setUp()
        self.now = time.time()
        self.ident = pp.propose(self.project, doc(agency_key='alpha-pd'), now=self.now)['id']
        self.journal = Path(self.project) / pp.JOURNAL
        (Path(self.project) / 'run-outputs' / 'run_1').mkdir(parents=True)
        self.server = console_for(self)(self.project, 'run_1', actor='Operator (one)', system=False)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.close_server)
        self.origin = 'http://127.0.0.1:%d' % self.server.server_port
        self.fields = {'csrf_token': self.server.csrf_token, 'id': self.ident, 'revision': '0',
                       'signature': self.sign(pp.payload(self.project, self.ident))}

    def test_page_approval_audit_and_duplicate_never_write_changes(self):
        status, page, _ = self.request('GET', '/packets')
        self.assertEqual(status, 200)
        for value in ('r1', 'doc-1', 'age_hours', pp.pending(self.project)[0]['expires_at'],
                      html.escape(pp.payload(self.project, self.ident).decode()), 'OFF'):
            self.assertIn(value, page)
        with mock.patch.object(pp, 'write_change', side_effect=AssertionError('console must not write')):
            status, _, headers = self.request('POST', '/packets/approve', self.fields)
        self.assertEqual((status, headers['Location']), (303, '/packets'))
        event = json.loads(self.journal.read_text().splitlines()[-1])
        self.assertEqual((event['event'], event['principal'], event['revision']), ('approved', 'g@x', 0))
        self.assertEqual(event['signature'], self.fields['signature'])
        raw = self.journal.read_bytes()
        self.assertEqual(self.request('POST', '/packets/approve', self.fields)[0], 409)
        self.assertEqual(self.journal.read_bytes(), raw)
        self.assertEqual(pp.status(self.project)['packets'][0]['status'], 'approved')
        self.assertFalse((Path(self.project) / pp.OUT).exists())

    def test_empty_queue_is_not_an_evidence_failure(self):
        pp.decide(self.project, self.ident, 'cancelled', 'operator')
        status, page, _ = self.request('GET', '/packets')
        self.assertEqual(status, 200)
        self.assertIn('<h2>Nothing to sign</h2><p>No update waits for you.</p>', page)
        self.assertNotIn('pinned export', page)
        self.assertNotIn('could not be read', page)

    def test_unavailable_evidence_hides_the_entire_queue(self):
        # A generic 503 hides why the queue is unavailable. A late payload
        # failure must also discard earlier rows, payloads and decision forms.
        later = pp.propose(self.project, doc(source='doc-2', title='Second policy'), now=self.now)['id']
        source = console_journal.JournalSource
        exact_payload = pp.payload(self.project, self.ident)
        project = Path(self.project)

        def files():
            return {p.relative_to(project): p.read_bytes() for p in project.rglob('*') if p.is_file()}

        before = files()
        for reader, failure in (
            ('packets_pending', pp.PacketError('fixture-journal-error')),
            ('packets_status', OSError('fixture-switch-error')),
            ('packet_payload', [exact_payload, pp.PacketError('fixture-payload-error')]),
        ):
            with self.subTest(reader=reader):
                with mock.patch.object(source, reader, side_effect=failure) as read:
                    status, page, _ = self.request('GET', '/packets')
                self.assertEqual(status, 503)
                if reader == 'packet_payload':
                    self.assertEqual(read.call_args_list, [mock.call(self.ident), mock.call(later)])
                self.assertEqual(files(), before)
                self.assertFalse((project / pp.OUT).exists())
                for hidden in ('fixture-', self.ident, later, 'Policy released', 'Second policy',
                               'Text to sign', html.escape(exact_payload.decode()),
                               '<form', 'Nothing to sign', self.server.csrf_token):
                    self.assertNotIn(hidden, page)
                self.assertIn('The update packets could not be read. This does not mean there are none.', page)
                self.assertIn('<h1>Update packets</h1>', page)
                self.assertIn('<main id="content"', page)

    def test_refused_signatures_stale_cancelled_expired_leave_journal_unchanged(self):
        raw = self.journal.read_bytes()
        self.assertEqual(self.request('POST', '/packets/approve', self.fields | {'signature': self.sign(b'other')})[0], 403)
        self.assertEqual(self.journal.read_bytes(), raw)
        pp.propose(self.project, doc(agency_key='alpha-pd', text='Changed policy released.'), now=self.now)
        raw = self.journal.read_bytes()
        self.assertEqual(self.request('POST', '/packets/approve', self.fields)[0], 409)
        self.assertEqual(self.request('POST', '/packets/reject', self.reject_fields())[0], 409)
        self.assertEqual(self.journal.read_bytes(), raw)
        current = self.fields | {'revision': '1', 'signature': self.sign(pp.payload(self.project, self.ident))}
        with mock.patch.object(pp.time, 'time', return_value=self.now + pp.EXPIRY_SECONDS + 1):
            self.assertEqual(self.request('POST', '/packets/approve', current)[0], 409)
        self.assertEqual(self.journal.read_bytes(), raw)
        pp.decide(self.project, self.ident, 'cancelled', 'operator')
        raw = self.journal.read_bytes()
        self.assertEqual(self.request('POST', '/packets/approve', current)[0], 409)
        self.assertEqual(self.journal.read_bytes(), raw)

    def reject_fields(self):
        return {k: v for k, v in self.fields.items() if k != 'signature'} | {'reason': 'Needs source review'}

    def test_reject_reason_and_duplicate(self):
        fields = self.reject_fields()
        self.assertEqual(self.request('POST', '/packets/reject', fields | {'reason': ''})[0], 400)
        self.assertEqual(self.request('POST', '/packets/reject', fields)[0], 303)
        event = json.loads(self.journal.read_text().splitlines()[-1])
        self.assertEqual((event['event'], event['actor'], event['reason']),
                         ('rejected', 'Operator -one-', 'Needs source review'))
        raw = self.journal.read_bytes()
        self.assertEqual(self.request('POST', '/packets/reject', fields)[0], 409)
        self.assertEqual(self.journal.read_bytes(), raw)

    def test_guards_and_cancel_navigation_do_not_append(self):
        raw = self.journal.read_bytes()
        for route, fields in (('/packets/approve', self.fields), ('/packets/reject', self.reject_fields())):
            for changes, headers, expected in (({'csrf_token': 'bad'}, {}, 403),
                                                ({}, {'Origin': 'http://evil.test'}, 403),
                                                ({}, {'Host': 'evil.test'}, 403),
                                                ({'revision': 'x'}, {}, 400), ({'extra': 'x'}, {}, 400)):
                self.assertEqual(self.request('POST', route, fields | changes, headers)[0], expected)
        self.assertEqual(self.request('GET', '/packets', headers={'Host': 'evil.test'})[0], 403)
        self.request('GET', '/')  # navigating away cancels without a decision
        self.assertEqual(self.journal.read_bytes(), raw)

    def test_screen_f_and_home_use_packets_source_and_link(self):
        for path in ('/public-updates', '/'):
            status, page, _ = self.request('GET', path)
            self.assertEqual(status, 200)
            self.assertIn(self.ident[:12] if path == '/public-updates' else 'Update packet', page)
            self.assertIn('href="/packets"', page)

    def test_revision_checked_inside_decision_lock(self):
        # A new revision appearing after the form was rendered cannot be rejected or approved by that form.
        pp.propose(self.project, doc(agency_key='alpha-pd', text='Revised policy.'), now=self.now)
        for fn, args in ((pp.approve, (self.fields['signature'],)), (pp.decide, ('rejected', 'operator'))):
            self.assertEqual(self.code(fn, self.project, self.ident, *args, revision=0), 'packet_stale')

    def test_plain_words_one_task_and_the_exact_text_to_sign(self):
        # AGE-3184 contract: G reads what the update says and the task in plain words; the exact text to sign
        # stays visible word for word, and the ids, keys and codes sit only under Technical details.
        # Believable bug: raw field names (agency_key, age_hours), the run's switch wording or the payload's
        # hash lines printed as the page's own words.
        status, page, _ = self.request('GET', '/packets')
        self.assertEqual(status, 200)
        exact = html.escape(pp.payload(self.project, self.ident).decode())
        self.assertEqual(page.count('<pre>%s</pre>' % exact), 1)
        self.assertEqual(banned_words(page.replace(exact, '')), [])
        self.assertIn('<h2>1 update to sign</h2>', page)
        self.assertEqual(page.count('class="task-primary"'), 1)
        self.assertIn('<p>Read it, then sign it or say why not.</p><a class="task-primary" href="#packet-1">'
                      'Read the update</a>', page)
        self.assertIn('<section class="packet" id="packet-1"><h2>Policy released</h2>'
                      '<p>Document about Alpha pd, request r1. Proposed ', page)
        self.assertRegex(page, r'sign within 1[34] days\.')
        self.assertIn('<h3>What it says</h3><p class="says">Example PD released its ALPR policy on 2026-11-03.</p>', page)
        self.assertIn('To approve: sign the text above and paste your signature here', page)
        self.assertIn('To turn it down: say why (only you see this)', page)
        self.assertIn('<button type="submit">Turn down</button>', page)
        self.assertNotIn('Reject', visible_text(page))
        tech = page.split('<summary>Technical details</summary>', 1)[1].split('</details>', 1)[0]
        self.assertIn('<dt>id</dt><dd>%s</dd>' % self.ident, tech)
        self.assertNotIn(self.ident, page.replace(tech, '').replace(exact, '').replace(
            'value="%s"' % self.ident, ''))  # the id appears only in the box, the text to sign and the forms
        about = page.split('<summary>About this data</summary>', 1)[1]
        self.assertIn('</details>\n<details class="tech"><summary>Technical details</summary><p>Packets switch: OFF.</p>',
                      about)  # its own fold right after the box: the findings rehearsal allows no fold in a fold
        # AGE-3184 census 12-16: G's own words in the box, never "G's signed decision", "site-changes" or "CLI".
        self.assertIn('<p>Approve saves your signed choice only. Nothing is sent or published from this page, and '
                      'nothing goes to the website. That is a separate step the team takes.</p>', about)
        self.assertNotRegex(about.split('</details>', 1)[0], r"G's|site-changes|CLI|switch")


class PacketWords(unittest.TestCase):
    """The task box and status lines over rows the live reader never produces (older exports, saved decisions)."""

    PAYLOAD = (b'header\n--- exact text being approved ---\nproject: p\nid: x\nkind: summary\nagency: beta-so\nrequest: \n'
               b'title: Beta summary\ntext:\nLine one.\ndocuments:\nfake\ndocuments:\n[]\ncitations:\n[]')

    def page(self, rows, token='T'):
        source = SimpleNamespace(packets_pending=lambda: rows, packets_status=lambda: {'switch': 'OFF'},
                                 packet_payload=lambda _: self.PAYLOAD)
        return console_packets.render('/nonexistent', token, source)

    def row(self, **extra):
        return {'id': 'p1', 'revision': 0, 'status': 'proposed', 'kind': 'summary', 'agency_key': 'beta-so',
                'title': 'Beta summary', 'request_id': '', 'source': 's', 'proposed_at': '2026-12-01T20:00:00Z',
                'age_hours': 1, 'expires_at': '2026-12-15T20:00:00Z', **extra}

    def test_an_older_row_without_hours_left_reads_its_end_day(self):
        # Failure a live fixture hides: an export written before hours_to_expiry existed must not 503 the page.
        page = self.page([self.row()])
        self.assertIn('<p>Summary about Beta so. Proposed Dec 1; sign by Dec 15.</p>', page)
        # The update's text runs to the last "documents:" label, so its own lines are kept whole.
        self.assertIn('<p class="says">Line one.\ndocuments:\nfake</p>', page)
        self.assertEqual(banned_words(page.replace(html.escape(self.PAYLOAD.decode()), '')), [])

    def test_saved_and_refused_decisions(self):
        saved = self.page([self.row(pending_apply='pending apply: packet_approve')])
        self.assertIn('<h2>Nothing to sign</h2><p>No update waits for you.</p>', saved)
        self.assertIn('<p role="status">Your decision is saved but not used yet. A later records update may use it or '
                      'turn it down.</p>', saved)
        self.assertNotIn('takes effect', saved)  # the next update can still refuse it (a stale revision)
        refused = self.page([self.row(pending_apply='not applied: packet_stale')])
        self.assertIn('<h2>1 update to sign</h2>', refused)
        self.assertIn('Your last decision could not be used. Technical details say why.', refused)
        signed = self.page([self.row(status='approved', hours_to_expiry=5)])
        self.assertIn('<p>You signed 1 update. It is not on the site yet.</p>', signed)
        self.assertNotRegex(signed, r'sign (within|by|today)')
        for page in (saved, refused, signed):
            self.assertEqual(banned_words(page.replace(html.escape(self.PAYLOAD.decode()), '')), [])

    def test_a_signed_update_is_said_once(self):
        # AGE-3184 census of main 6678b5a6 (12-18, throwaway copy, GET only): "You signed 1 update. It is not on the
        # site yet." in the box, then "You signed this. It is not on the site yet." on the one packet below it. Fails if
        # a signed packet repeats what the box said. Nearest allowed: beside a saved decision (either order) each
        # signed packet still says "You signed this."; while a packet waits, or on a copy, it keeps the whole line.
        def body(page):
            return page.split('<section class="packet"', 1)[1]

        one = self.page([self.row(status='approved')])
        self.assertIn('<p>You signed 1 update. It is not on the site yet.</p>', one)
        self.assertEqual(one.count('not on the site yet'), 1, one)
        self.assertNotIn('You signed this', one)
        two = self.page([self.row(status='approved'), self.row(id='p2', status='approved')])
        self.assertIn('<p>You signed 2 updates. They are not on the site yet.</p>', two)
        self.assertNotIn('You signed this', two)
        signed, saved = self.row(status='approved'), self.row(id='p2', pending_apply='pending apply: packet_approve')
        for rows in ([signed, saved], [saved, signed]):
            page = self.page(rows)
            self.assertIn('<p>You signed 1 update. It is not on the site yet.</p>', page)
            self.assertEqual(body(page).count('<p>You signed this.</p>'), 1, page)
            self.assertEqual(page.count('not on the site yet'), 1, page)
        waiting = self.row(id='p2')
        for rows in ([signed, waiting], [waiting, signed]):
            page = self.page(rows)
            self.assertIn('<h2>1 update to sign</h2>', page)
            self.assertEqual(body(page).count('<p>You signed this. It is not on the site yet.</p>'), 1, page)
        copy = self.page([signed], token=None)
        self.assertIn('<p>You signed this. It is not on the site yet.</p>', copy)

    def test_the_button_goes_to_the_first_packet_that_still_waits_in_either_order(self):
        saved = self.row(id='p1', title='Saved one', pending_apply='pending apply: packet_reject')
        waiting = self.row(id='p2', title='Waiting one')
        for rows, target in (([saved, waiting], 2), ([waiting, saved], 1)):
            page = self.page(rows)
            self.assertIn('<h2>1 update to sign</h2>', page)
            self.assertIn('<a class="task-primary" href="#packet-%d">Read the update</a>' % target, page)
            self.assertIn('<section class="packet" id="packet-%d"><h2>Waiting one</h2>' % target, page)

    def test_agency_name_and_a_code_title_read_as_words(self):
        # AGE-3184 live census 12-15: /packets read "deployment-authorization / Finding about Slo sheriff". Fails if the
        # agency's own name is not used when the run's fact sheets know it, or a one-code title stays a code. Nearest
        # allowed: a written title and an unknown agency keep their old words; the text to sign is unchanged.
        def page(rows, names=None):
            source = SimpleNamespace(packets_pending=lambda: rows, packets_status=lambda: {'switch': 'OFF'},
                                     packet_payload=lambda _: self.PAYLOAD)
            return console_packets.render('/nonexistent', 'T', source, names)

        coded = self.row(id='p1', title='deployment-authorization')
        other = self.row(id='p2', title='Beta summary', agency_key='gamma-pd')
        named = page([coded, other], {'beta-so': 'Beta County Sheriff'})
        # AGE-3184 census 12-16: a one-code title read "Deployment authorization" over "Finding about ...": the heading
        # now says what the update is about, said once; a written title keeps it as the heading with the line below.
        self.assertIn('<h2>Summary about Beta County Sheriff</h2><p>Proposed ', named)
        self.assertEqual(named.count('Summary about Beta County Sheriff'), 1)
        self.assertNotIn('Deployment authorization', named)
        self.assertIn('<h2>Beta summary</h2><p>Summary about Gamma pd. Proposed ', named)
        self.assertEqual(named.count('<pre>%s</pre>' % html.escape(self.PAYLOAD.decode())), 2)
        self.assertNotIn('deployment-authorization</h2>', named)
        self.assertIn('<h2>Summary about Beta so</h2>', page([coded]))  # no names known: the old words
        for missing in ('', None):  # an older record with no title: never an empty heading
            self.assertIn('<h2>Summary about Beta so</h2>', page([self.row(id='p3', title=missing)]))
        self.assertEqual(banned_words(named.replace(html.escape(self.PAYLOAD.decode()), '')), [])

    def test_unreadable_fact_sheets_never_stop_the_page(self):
        with mock.patch.object(console_packets, 'agency_names', side_effect=OSError('unreadable')):
            self.assertEqual(console_packets._names({'project': '/nonexistent', 'run_id': 'run_1'}), {})
        with mock.patch.object(console_packets, 'agency_names', return_value={'a': 'A'}) as names:
            self.assertEqual(console_packets._names({'project': '/p', 'run_id': None}), {})
            names.assert_not_called()
            self.assertEqual(console_packets._names({'project': '/p', 'run_id': 'r'}), {'a': 'A'})

    def test_a_read_only_page_has_no_button_or_form(self):
        page = self.page([self.row(hours_to_expiry=30)], token=None)
        self.assertIn('<h2>Read-only copy</h2><p>1 update listed. Nothing can be signed on this page.</p>', page)
        self.assertIn('sign within 1 day.', page)
        for absent in ('<form', 'class="task-primary"', '<button'):
            self.assertNotIn(absent, page)


class PinnedPackets(snapshot_fixture.Panel):
    def test_packet_list_describes_the_pinned_export_not_the_live_queue(self):
        # Reusing the loopback empty message would imply the live queue is empty
        # even though only this export's admitted pending list is empty.
        def pending_list(rows):
            def replace_pending(dest):
                path = dest / 'console-model' / 'packets.json'
                model = json.loads(path.read_text())
                self.assertEqual(model['state'], 'ok')
                self.assertTrue(model['pending'])
                model['pending'] = rows
                path.write_text(json.dumps(model))
            return replace_pending

        self.make_export(snapshot_fixture.RUN, pending_list(None))
        self.up()
        unreadable = self.get('/packets', 503)
        self.assertIn('The update packets could not be read.', unreadable)
        self.assertNotIn('when this copy was saved', unreadable)

        self.make_export(snapshot_fixture.RUN2, pending_list([]))
        empty = self.get('/packets')
        self.assertNotIn(self.proposed, empty)
        self.assertIn('Pending packets from the pinned export', empty)
        self.assertIn('Nothing was waiting when this copy was saved.', empty)
        self.assertNotIn('No update waits for you.', empty)

        self.make_export(snapshot_fixture.RUN3)
        populated = self.get('/packets')
        self.assertIn(self.proposed, populated)
        self.assertIn('Pending packets from the pinned export', populated)
        self.assertRegex(populated, r'\d+ updates? (was|were) waiting when this copy was saved\.')
        self.assertNotIn('Nothing was waiting', populated)
