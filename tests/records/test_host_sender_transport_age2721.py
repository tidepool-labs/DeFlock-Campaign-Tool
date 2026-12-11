"""Host schedule to existing sender with synthetic Drafts and fake SMTP."""
import contextlib
import io
import json
from datetime import timedelta
from email import policy
from email.parser import BytesParser
from email.utils import getaddresses
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

from campaign_tool.records import approval_queue as aq, console_apply, console_journal as journal
from campaign_tool.records import host_send_claim as host, host_scheduled_sender as sender
from campaign_tool.records import draft_import, mail_drafts, scheduled_recipients
from campaign_tool.records.outcomes import received_items
from tests.records.test_draft_import import document
from tests.records.test_mail_drafts import AGENCY_MID, DOC, NOW, Base as DraftsBase
from tests.records.test_mail_send import SendBase


class ClaimedPlacementTests(DraftsBase):
    def test_claimed_edit_places_exact_revision_once_with_fake_mailbox(self):
        self.build_ledger()
        doc = document()
        item = received_items.item_id(DOC)
        doc['envelope'] = {'to': 'records-desk@agency.example', 'subject': 'Re: Your request 4471',
                           'thread_item_id': item, 'recipient_basis': {'source_type': 'source-header',
                           'source_id': item, 'locator': 'Reply-To', 'checked': True}}
        path = self.root / 'synthetic-draft.json'
        path.write_text(json.dumps(doc))
        with contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(draft_import.main(['--project', str(self.project), '--file', str(path), '--apply']), 0)
        row = next(r for r in aq.load_queue(self.project) if r['id'] == json.loads(output.getvalue())['id'])
        host_dir = self.root / 'claim-host'
        host_dir.mkdir(mode=0o700)
        pin = SimpleNamespace(source_project_id=aq._project_id(self.project), run_id='r', name='n')
        claims = {'sub': 'synthetic', 'email': 'owner@example.invalid', 'iat': 1, 'token_sha256': 'c' * 64}
        ident = host.schedule_displayed_content(str(host_dir), pin, row, claims['email'], 'Edited letter.\n',
                                                ('records-desk@agency.example',), (), 'Re: Your request 4471',
                                                claims, NOW, NOW)
        host.claim(str(host_dir), pin, ident, NOW + timedelta(minutes=30))
        entry = host.claimed_schedules(journal.read(str(host_dir)), pin)[0]
        for _ in range(2):
            result = sender.place_claimed_draft(self.project, entry, self.config,
                                                factory=self.fake.factory, now=NOW + timedelta(minutes=30))
            self.assertEqual(result['failed'], 0)
        self.assertEqual(len(self.fake.messages), 1)
        message = BytesParser(policy=policy.default).parsebytes(self.fake.messages[0]['raw'])
        self.assertEqual(str(message['In-Reply-To']), AGENCY_MID)
        self.assertEqual(str(message['From']), self.config['user'])
        self.assertEqual(message.get_content().replace('\r\n', '\n'), 'Edited letter.\n')
        placement = mail_drafts.placements(self.project)[-1]
        self.assertEqual(placement['revision'], row['revision'] + 2)
        self.assertEqual(placement['fingerprint'], mail_drafts.fingerprint(self.fake.messages[0]['raw']))


class HostSenderTransportTests(SendBase):
    def test_runner_dispatch_excludes_old_intents_and_sends_new_once(self):
        from unittest import mock
        from campaign_tool.records import scheduled_host_runner as runner
        row, address = self.prepare_pending_schedule()
        host.cancel(str(self.host), self.pin, self.schedule_id, self.signer.principal)
        claims = {'sub': 'synthetic', 'email': self.signer.principal, 'iat': 1, 'token_sha256': 'c' * 64}
        def schedule(ident):
            target = {'id': ident, 'status': 'pending', 'revision': row['revision']}
            return host.schedule_displayed_content(str(self.host), self.pin, target, self.signer.principal,
                'Reviewed synthetic letter.\n', (address,), (), 'Re: Your request 4471', claims,
                self.clock, self.clock)
        old_due = schedule('old-unclaimed')
        old_claimed = schedule('old-claimed')
        self.clock += timedelta(minutes=30)
        host.claim(str(self.host), self.pin, old_claimed, self.clock)
        host.capture_activation(str(self.host), self.pin)
        new = schedule(row['id'])
        self.clock += timedelta(minutes=30)
        actual_run = runner.subprocess.run
        def dispatch(command, **kwargs):
            if command[0] != 'docker':
                return actual_run(command, **kwargs)
            result = sender.consume_envelope(self.project, self.send_path, BytesIO(kwargs['input']),
                clock=lambda: self.clock, imap_factory=self.imap(), smtp_factory=self.smtp)
            self.assertEqual(set(result), {new})
            return SimpleNamespace(returncode=0)
        options = dict(decisions_dir=str(self.host), export_root='/synthetic/export', docker='docker',
                       container='synthetic', user='synthetic', engine='/engine', python='python',
                       project=str(self.project))
        with mock.patch.object(runner.journal, 'check_dir'), \
             mock.patch.object(runner.journal.snap, 'Pinner') as pinner, \
             mock.patch.object(runner, 'datetime') as clock, \
             mock.patch.object(runner.subprocess, 'run', side_effect=dispatch), \
             mock.patch.object(runner, '_read_refusals', return_value=[]):
            pinner.return_value.pin.return_value = self.pin
            clock.now.return_value = self.clock
            self.assertEqual(runner.run(**options), 0)
            self.assertEqual(runner.run(**options), 0)
        entries = journal.read(str(self.host))
        self.assertEqual({e['target_id'] for e in entries if e['action'] == host.CLAIM}, {old_claimed, new})
        self.assertNotIn(old_due, {e['target_id'] for e in entries if e['action'] == host.CLAIM})
        self.assertEqual(len(self.smtp.messages), 1)

    def test_boundary_envelope_excludes_old_claim_and_replays_new_once(self):
        row, address = self.prepare_pending_schedule()
        old = self.schedule_id
        self.clock += timedelta(minutes=30)
        host.claim(str(self.host), self.pin, old, self.clock)
        boundary = host.capture_activation(str(self.host), self.pin)
        claims = {'sub': 'synthetic', 'email': self.signer.principal, 'iat': 1, 'token_sha256': 'c' * 64}
        new = host.schedule_displayed_content(str(self.host), self.pin,
            {'id': 'other-synthetic', 'status': 'pending', 'revision': row['revision']},
            self.signer.principal, 'New letter.\n', (address,), (), 'Subject', claims,
            self.clock, self.clock)
        self.clock += timedelta(minutes=30)
        raw = host.claim_and_snapshot(str(self.host), self.pin, self.clock, boundary=boundary)
        envelope = json.dumps({'boundary': boundary, 'journal': raw.decode('utf-8')}).encode()
        calls = []
        def fake_consume(project, config, entries, pin, **kwargs):
            calls.extend(entry['entry_id'] for entry in host.claimed_schedules(entries, pin, boundary=kwargs['boundary']))
            return {}
        from unittest import mock
        with mock.patch.object(sender, 'consume', side_effect=fake_consume):
            sender.consume_envelope(self.project, self.send_path, BytesIO(envelope))
        self.assertEqual(calls, [new])
        with self.assertRaises(sender.PreflightError):
            sender.consume_envelope(self.project, self.send_path, BytesIO(b'{"journal":""}'))
        altered = json.dumps({'boundary': dict(boundary, count=999), 'journal': raw.decode('utf-8')}).encode()
        with self.assertRaisesRegex(sender.PreflightError, 'activation_invalid'):
            sender.consume_envelope(self.project, self.send_path, BytesIO(altered))

    def prepare_pending_schedule(self):
        doc = document()
        item = received_items.item_id(DOC)
        doc['envelope'] = {'to': 'records-desk@agency.example', 'subject': 'Re: Your request 4471',
                           'thread_item_id': item, 'recipient_basis': {'source_type': 'source-header',
                           'source_id': item, 'locator': 'Reply-To', 'checked': True}}
        path = self.root / 'pending-scheduled-draft.json'
        path.write_text(json.dumps(doc))
        with contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(draft_import.main(['--project', str(self.project), '--file', str(path), '--apply']), 0)
        row = next(r for r in aq.load_queue(self.project) if r['id'] == json.loads(output.getvalue())['id'])
        address = 'records-desk@agency.example'
        self.on(live=False, test_recipient=address, agency_addresses=[address])
        self.host = Path(self.root) / 'pending-host-journal'
        self.host.mkdir(mode=0o700)
        self.pin = SimpleNamespace(source_project_id=aq._project_id(self.project), run_id='r', name='n')
        self.clock = NOW
        claims = {'sub': 'synthetic', 'email': self.signer.principal, 'iat': 1, 'token_sha256': 'c' * 64}
        self.schedule_id = host.schedule_displayed_content(str(self.host), self.pin, row, self.signer.principal,
            'Reviewed synthetic letter.\n', (address,), (), 'Re: Your request 4471', claims, self.clock, self.clock)
        return row, address

    def test_pending_content_schedule_places_and_delivers_once_without_records_tick(self):
        row, address = self.prepare_pending_schedule()
        self.assertEqual(self.bridge(), {})
        self.assertEqual(self.smtp.connections, 0)
        self.clock += timedelta(minutes=30)
        host.claim(str(self.host), self.pin, self.schedule_id, self.clock)
        self.assertEqual(self.bridge()[self.schedule_id]['state'], 'sent')
        self.assertEqual(self.bridge()[self.schedule_id]['state'], 'sent')
        self.assertEqual(len(self.smtp.messages), 1)
        message = self.smtp.messages[0]
        self.assertEqual(getaddresses([str(message['To'])])[0][1], address)
        self.assertEqual(message.get_content().replace('\r\n', '\n'), 'Reviewed synthetic letter.\n')

    def test_cancel_pending_schedule_never_places_or_sends_after_reopen(self):
        row, _ = self.prepare_pending_schedule()
        placements_before = len(mail_drafts.placements(self.project))
        def ordinary_tick():
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(console_apply.main(['--project', str(self.project), '--from-journal',
                                                     str(self.host / journal.FILE)]), 0)
            current = next(r for r in aq.load_queue(self.project) if r['id'] == row['id'])
            self.assertEqual((current['status'], current['revision'], current['body']),
                             (row['status'], row['revision'], row['body']))
        ordinary_tick()  # unclaimed intents must not approve or place a draft
        host.cancel(str(self.host), self.pin, self.schedule_id, self.signer.principal)
        ordinary_tick()  # cancellation must not be undone by the ordinary reader
        self.clock += timedelta(minutes=30)
        for _ in range(2):
            raw = host.claim_and_snapshot(str(self.host), self.pin, self.clock)
            self.assertEqual(sender.consume_stream(self.project, self.send_path, BytesIO(raw),
                clock=lambda: self.clock, imap_factory=self.imap(), smtp_factory=self.smtp), {})
        self.assertEqual(len(mail_drafts.placements(self.project)), placements_before)
        self.assertEqual(next(r for r in aq.load_queue(self.project) if r['id'] == row['id'])['status'], 'pending')
        self.assertEqual(self.smtp.connections, 0)

    def test_pending_interrupted_send_is_not_retried_after_reopen(self):
        self.prepare_pending_schedule()
        self.clock += timedelta(minutes=30)
        raw = host.claim_and_snapshot(str(self.host), self.pin, self.clock)
        self.smtp.drop = True
        def consume(snapshot):
            return sender.consume_stream(self.project, self.send_path, BytesIO(snapshot),
                clock=lambda: self.clock, imap_factory=self.imap(), smtp_factory=self.smtp)
        self.assertEqual(consume(raw)[self.schedule_id]['state'], 'sending')
        self.smtp.drop = False
        reopened = host.claim_and_snapshot(str(self.host), self.pin, self.clock)
        self.assertEqual(consume(reopened)[self.schedule_id]['state'], 'sending')
        self.assertEqual(len(self.smtp.messages), 1)

    def test_scheduled_context_exposes_verified_drafts_message_for_content_check(self):
        self.prepare_schedule()
        config = sender.mail_send.load_config(self.send_path)
        context = sender.mail_send._context(self.project, config, self.draft_row['id'],
                                            page_fingerprint=None, form_to='',
                                            imap_factory=self.imap(), scheduled=True)
        message = context['scheduled_message']
        actual = BytesParser(policy=policy.default).parsebytes(self.fake.messages[-1]['raw'])
        self.assertEqual(str(message['Subject']), str(actual['Subject']))
        self.assertEqual(message.get_content(), actual.get_content())
        self.assertEqual(self.smtp.connections, 0)

    def prepare_schedule(self):
        # The existing signed fixture gets a second revision pair to model the
        # future atomic edit-and-approve applier; that applier is not tested here.
        aq.edit(self.project, self.draft_row['id'], self.signer.principal, 'Synthetic edited body.\n', expected_revision=1)
        approved = self.approve(self.draft_row['id'])
        self.place()
        placement = next(r for r in mail_drafts.placements(self.project) if r['revision'] == approved['revision'])
        message = BytesParser(policy=policy.default).parsebytes(self.fake.messages[-1]['raw'])
        address = getaddresses([str(message['To'])])[0][1]
        self.on(live=False, test_recipient=address, agency_addresses=[address])
        self.host = Path(self.root) / 'host-journal'
        self.host.mkdir(mode=0o700)
        self.pin = SimpleNamespace(source_project_id=aq._project_id(self.project), run_id='r', name='n')
        self.clock = NOW
        self.schedule_id = host.schedule(str(self.host), self.pin,
            {'id': approved['id'], 'status': 'pending', 'revision': approved['revision'] - 2},
            self.signer.principal, approved['body'], placement['fingerprint'],
            scheduled_recipients.binding((address,), ()),
            {'sub': 'synthetic', 'email': self.signer.principal, 'iat': 1, 'token_sha256': 'c' * 64},
            self.clock, self.clock)

    def bridge(self):
        return sender.consume(self.project, self.send_path, journal.read(str(self.host)), self.pin,
                              clock=lambda: self.clock, imap_factory=self.imap(), smtp_factory=self.smtp)

    def test_claimed_schedule_delivers_once_through_fake_transport(self):
        self.prepare_schedule()
        self.assertEqual(self.bridge(), {})
        self.assertEqual(self.smtp.connections, 0)
        self.clock += timedelta(minutes=30)
        host.claim(str(self.host), self.pin, self.schedule_id, self.clock)
        first = self.bridge()
        self.assertEqual(first[self.schedule_id]['state'], 'sent')
        self.assertTrue(first[self.schedule_id]['message_id'])
        self.assertEqual(self.bridge()[self.schedule_id]['state'], 'sent')
        self.assertEqual(len(self.smtp.messages), 1)

    def test_snapshot_stream_replays_a_claim_only_once(self):
        self.prepare_schedule()
        self.clock += timedelta(minutes=30)
        raw = host.claim_and_snapshot(str(self.host), self.pin, self.clock)
        def run(stream):
            return sender.consume_stream(self.project, self.send_path, stream,
                clock=lambda: self.clock, imap_factory=self.imap(), smtp_factory=self.smtp)
        self.assertEqual(run(BytesIO(raw))[self.schedule_id]['state'], 'sent')
        self.assertEqual(run(BytesIO(raw))[self.schedule_id]['state'], 'sent')
        self.assertEqual(len(self.smtp.messages), 1)

    def test_incomplete_snapshot_is_refused_before_mailbox_or_receipt(self):
        self.prepare_schedule()
        self.clock += timedelta(minutes=30)
        raw = host.claim_and_snapshot(str(self.host), self.pin, self.clock)
        before = list(self.fake.calls)
        with self.assertRaisesRegex(sender.PreflightError, 'journal_invalid'):
            sender.consume_stream(self.project, self.send_path, BytesIO(raw[:-1]),
                clock=lambda: self.clock, imap_factory=self.imap(), smtp_factory=self.smtp)
        self.assertEqual(self.fake.calls, before)
        self.assertEqual(self.smtp.connections, 0)
        self.assertFalse((self.project / 'approvals' / sender.send_receipts.FILE).exists())

    def test_cancelled_snapshot_never_opens_smtp(self):
        self.prepare_schedule()
        host.cancel(str(self.host), self.pin, self.schedule_id, self.signer.principal)
        self.clock += timedelta(minutes=30)
        raw = host.claim_and_snapshot(str(self.host), self.pin, self.clock)
        self.assertEqual(sender.consume_stream(self.project, self.send_path, BytesIO(raw),
            clock=lambda: self.clock, imap_factory=self.imap(), smtp_factory=self.smtp), {})
        self.assertEqual(self.smtp.connections, 0)

    def test_changed_mailbox_refused_before_sending_receipt(self):
        self.prepare_schedule()
        self.clock += timedelta(minutes=30)
        host.claim(str(self.host), self.pin, self.schedule_id, self.clock)
        self.fake.messages[-1]['raw'] += b' altered'
        result = self.bridge()[self.schedule_id]
        self.assertEqual(result['state'], 'refused')
        self.assertEqual(result['reason'], 'changed_since_approval')
        self.assertEqual(self.bridge()[self.schedule_id]['state'], 'refused')
        self.assertEqual(self.smtp.connections, 0)

    def test_ambiguous_fake_smtp_is_not_retried(self):
        self.prepare_schedule()
        self.clock += timedelta(minutes=30)
        host.claim(str(self.host), self.pin, self.schedule_id, self.clock)
        self.smtp.drop = True
        self.assertEqual(self.bridge()[self.schedule_id]['state'], 'sending')
        self.assertEqual(self.bridge()[self.schedule_id]['state'], 'sending')
        self.assertEqual(len(self.smtp.messages), 1)

    def test_kill_switch_stops_before_receipt_or_mailbox_read(self):
        self.prepare_schedule()
        self.clock += timedelta(minutes=30)
        host.claim(str(self.host), self.pin, self.schedule_id, self.clock)
        (self.project / 'approvals' / 'SEND-STOP').write_text('')
        before = list(self.fake.calls)
        with self.assertRaisesRegex(sender.PreflightError, '^not_configured$'):
            self.bridge()
        self.assertEqual(self.fake.calls, before)
        self.assertEqual(self.smtp.connections, 0)
        self.assertFalse((self.project / 'approvals' / sender.send_receipts.FILE).exists())

    def test_clock_rollback_after_claim_refuses_before_mailbox_read(self):
        self.prepare_schedule()
        self.clock += timedelta(minutes=30)
        host.claim(str(self.host), self.pin, self.schedule_id, self.clock)
        self.clock -= timedelta(seconds=1)
        before = list(self.fake.calls)
        with self.assertRaisesRegex(sender.PreflightError, 'not_due'):
            self.bridge()
        self.assertEqual(self.fake.calls, before)
        self.assertEqual(self.smtp.connections, 0)
        self.assertFalse((self.project / 'approvals' / sender.send_receipts.FILE).exists())
