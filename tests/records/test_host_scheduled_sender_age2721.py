"""Host-claim sender integration, with fake clock, context and mailer only."""
from unittest import mock
from types import SimpleNamespace
import io
from email.message import EmailMessage

from campaign_tool.records import approval_queue as aq, console_journal as journal, host_send_claim as host, host_scheduled_sender as sender, scheduled_recipients
from tests.records import test_send_receipts_age2721 as fixtures


class HostScheduledSenderTests(fixtures.ClaimedSendReceiptsTests):
    def setUp(self):
        super().setUp()
        self.host = self.root / 'project-bound-host'
        self.host.mkdir(mode=0o700)
        self.pin = SimpleNamespace(source_project_id=aq._project_id(self.project), run_id='r', name='n')
        self.ident = host.schedule(str(self.host), self.pin, {'id': 'q1', 'status': 'pending', 'revision': 1},
                                   'owner@example.invalid', 'synthetic draft', 'a' * 64, 'b' * 64,
                                   {'sub': 'synthetic', 'email': 'owner@example.invalid',
                                    'iat': 1, 'token_sha256': 'c' * 64}, self.now, self.now)
        # Bind the real scheduled recipients digest to the synthetic schedule.
        # The fixture's default digest is deliberately different and tests refusal.
        self.context = {'row': {'revision': 3, 'approved_by': 'owner@example.invalid', 'body': 'synthetic draft'},
                        'fingerprint': 'a' * 64,
                        'scheduled_recipients': (('to@example.invalid',), ()),
                        'draft': mock.Mock()}
        self.context['draft'].to_json.return_value = 'synthetic payload'

    def run_bridge(self, fake_send):
        with mock.patch.object(sender.mail_send, 'switch_state', return_value={'can_send': True}), \
             mock.patch.object(sender.mail_send, 'load_config', return_value={}), \
             mock.patch.object(sender.mail_send, '_context', return_value=self.context), \
             mock.patch.object(sender.mail_send, 'send_one', side_effect=fake_send):
            return sender.consume(self.project, 'synthetic-config', journal.read(str(self.host)), self.pin,
                                  clock=lambda: self.now, imap_factory=mock.Mock(), smtp_factory=mock.Mock())

    def test_claimed_content_is_placed_after_enabled_check_before_context(self):
        host.cancel(str(self.host), self.pin, self.ident, 'owner@example.invalid')
        self.ident = host.schedule_displayed_content(
            str(self.host), self.pin, {'id': 'q1', 'status': 'pending', 'revision': 1},
            'owner@example.invalid', 'synthetic draft', ('to@example.invalid',), (), 'subject',
            {'sub': 'synthetic', 'email': 'owner@example.invalid', 'iat': 1, 'token_sha256': 'c' * 64},
            self.now, self.now)
        self.claim()
        events = []
        message = EmailMessage()
        message['To'] = 'to@example.invalid'
        message['Subject'] = 'subject'
        message.set_content('synthetic draft')
        self.context['scheduled_message'] = message
        config = {'imap_config': '/synthetic/drafts.json', 'agency_addresses': ['to@example.invalid'],
                  'live': True, 'test_recipient': ''}
        def placed(*args, **kwargs):
            events.append('place')
            return {'failed': 0}
        def context(*args, **kwargs):
            events.append('context')
            return self.context
        with mock.patch.object(sender.mail_send, 'switch_state', side_effect=lambda *a, **k: events.append('switch') or {'can_send': True}), \
             mock.patch.object(sender.mail_send, 'load_config', return_value=config), \
             mock.patch.object(sender.mail_drafts, 'load_config', return_value={'synthetic': True}), \
             mock.patch.object(sender, 'place_claimed_draft', side_effect=placed) as place, \
             mock.patch.object(sender.mail_send, '_context', side_effect=context), \
             mock.patch.object(sender.mail_send, 'send_one', return_value={'state': 'sent', 'message_id': '<synthetic@example.invalid>'}):
            result = sender.consume(self.project, 'synthetic-config', journal.read(str(self.host)), self.pin,
                                    clock=lambda: self.now, imap_factory=mock.Mock(), smtp_factory=mock.Mock())
        self.assertEqual(result[self.ident]['state'], 'sent')
        self.assertEqual(events[:3], ['switch', 'place', 'context'])
        place.assert_called_once()

    def test_changed_recipients_fail_before_send_receipt(self):
        self.claim()
        fake_send = mock.Mock()
        with self.assertRaisesRegex(sender.PreflightError, 'draft_changed'):
            self.run_bridge(fake_send)
        fake_send.assert_not_called()
        self.assertFalse((self.project / 'approvals' / sender.send_receipts.FILE).exists())

    def test_content_only_schedule_refuses_changed_draft_before_send(self):
        host.cancel(str(self.host), self.pin, self.ident, 'owner@example.invalid')
        self.ident = host.schedule_displayed_content(
            str(self.host), self.pin, {'id': 'q1', 'status': 'pending', 'revision': 1},
            'owner@example.invalid', 'synthetic draft', ('to@example.invalid',), (), 'subject',
            {'sub': 'synthetic', 'email': 'owner@example.invalid', 'iat': 1, 'token_sha256': 'c' * 64},
            self.now, self.now)
        self.claim()
        fake_send = mock.Mock()
        message = EmailMessage()
        message['To'] = 'to@example.invalid'
        message['Subject'] = 'changed subject'
        message.set_content('synthetic draft')
        self.context['scheduled_message'] = message
        with mock.patch.object(sender.mail_send, 'switch_state', return_value={'can_send': True}), \
             mock.patch.object(sender.mail_send, 'load_config', return_value={
                 'imap_config': '/synthetic', 'agency_addresses': ['to@example.invalid'], 'live': True, 'test_recipient': ''}), \
             mock.patch.object(sender.mail_drafts, 'load_config', return_value={}), \
             mock.patch.object(sender, 'place_claimed_draft', return_value={'failed': 0}), \
             mock.patch.object(sender.mail_send, '_context', return_value=self.context), \
             mock.patch.object(sender.mail_send, 'send_one', fake_send):
            result = sender.consume(self.project, 'synthetic-config', journal.read(str(self.host)), self.pin,
                                    clock=lambda: self.now, imap_factory=mock.Mock(), smtp_factory=mock.Mock())
            self.assertEqual(result[self.ident]['reason'], 'changed_since_approval')
            message.replace_header('Subject', 'subject')
            again = sender.consume(self.project, 'synthetic-config', journal.read(str(self.host)), self.pin,
                                   clock=lambda: self.now, imap_factory=mock.Mock(), smtp_factory=mock.Mock())
            self.assertEqual(again[self.ident]['state'], 'refused')
        fake_send.assert_not_called()

    def test_unknown_cc_is_terminal_even_if_allowlist_changes(self):
        host.cancel(str(self.host), self.pin, self.ident, 'owner@example.invalid')
        self.ident = host.schedule_displayed_content(
            str(self.host), self.pin, {'id': 'q1', 'status': 'pending', 'revision': 1},
            'owner@example.invalid', 'synthetic draft', ('to@example.invalid',), ('cc@example.invalid',), 'subject',
            {'sub': 'synthetic', 'email': 'owner@example.invalid', 'iat': 1, 'token_sha256': 'c' * 64},
            self.now, self.now)
        self.claim()
        message = EmailMessage()
        message['To'] = 'to@example.invalid'
        message['Cc'] = 'cc@example.invalid'
        message['Subject'] = 'subject'
        message.set_content('synthetic draft')
        self.context['scheduled_message'] = message
        config = {'imap_config': '/synthetic', 'agency_addresses': ['to@example.invalid'], 'live': True, 'test_recipient': ''}
        fake_send = mock.Mock(return_value={'state': 'sent', 'message_id': '<synthetic@example.invalid>'})
        with mock.patch.object(sender.mail_send, 'switch_state', return_value={'can_send': True}), \
             mock.patch.object(sender.mail_send, 'load_config', return_value=config), \
             mock.patch.object(sender.mail_drafts, 'load_config', return_value={}), \
             mock.patch.object(sender, 'place_claimed_draft', return_value={'failed': 0}), \
             mock.patch.object(sender.mail_send, '_context', return_value=self.context) as get_context, \
             mock.patch.object(sender.mail_send, 'send_one', fake_send):
            result = sender.consume(self.project, 'synthetic-config', journal.read(str(self.host)), self.pin,
                                    clock=lambda: self.now, imap_factory=mock.Mock(), smtp_factory=mock.Mock())
            self.assertEqual(result[self.ident]['reason'], 'recipient_unknown')
            self.assertEqual(result[self.ident]['address'], 'cc@example.invalid')
            fake_send.assert_not_called()
            config['agency_addresses'].append('cc@example.invalid')
            result = sender.consume(self.project, 'synthetic-config', journal.read(str(self.host)), self.pin,
                                    clock=lambda: self.now, imap_factory=mock.Mock(), smtp_factory=mock.Mock())
            self.assertEqual(result[self.ident]['state'], 'refused')
            self.assertIsNone(get_context.call_args.kwargs['page_fingerprint'])
            sender.consume(self.project, 'synthetic-config', journal.read(str(self.host)), self.pin,
                           clock=lambda: self.now, imap_factory=mock.Mock(), smtp_factory=mock.Mock())
            fake_send.assert_not_called()

    def test_content_bound_schedule_sends_once_with_fake_transport(self):
        host.cancel(str(self.host), self.pin, self.ident, 'owner@example.invalid')
        self.ident = host.schedule_displayed_content(
            str(self.host), self.pin, {'id': 'q1', 'status': 'pending', 'revision': 1},
            'owner@example.invalid', 'synthetic draft', ('to@example.invalid',), ('cc@example.invalid',), 'subject',
            {'sub': 'synthetic', 'email': 'owner@example.invalid', 'iat': 1, 'token_sha256': 'c' * 64},
            self.now, self.now)
        self.claim()
        message = EmailMessage()
        message['To'] = 'to@example.invalid'
        message['Cc'] = 'cc@example.invalid'
        message['Subject'] = 'subject'
        message.set_content('synthetic draft')
        self.context['scheduled_message'] = message
        config = {'imap_config': '/synthetic', 'agency_addresses': ['to@example.invalid', 'cc@example.invalid'], 'live': True, 'test_recipient': ''}
        fake_send = mock.Mock(return_value={'state': 'sent', 'message_id': '<synthetic@example.invalid>'})
        with mock.patch.object(sender.mail_send, 'switch_state', return_value={'can_send': True}), \
             mock.patch.object(sender.mail_send, 'load_config', return_value=config), \
             mock.patch.object(sender.mail_drafts, 'load_config', return_value={}), \
             mock.patch.object(sender, 'place_claimed_draft', return_value={'failed': 0}), \
             mock.patch.object(sender.mail_send, '_context', return_value=self.context), \
             mock.patch.object(sender.mail_send, 'send_one', fake_send):
            for _ in range(2):
                result = sender.consume(self.project, 'synthetic-config', journal.read(str(self.host)), self.pin,
                                        clock=lambda: self.now, imap_factory=mock.Mock(), smtp_factory=mock.Mock())
                self.assertEqual(result[self.ident]['state'], 'sent')
        fake_send.assert_called_once()
        self.assertEqual(fake_send.call_args.kwargs['page_fingerprint'], 'a' * 64)

    def test_unknown_cc_survives_preflight_without_sending_or_logging_address(self):
        self.claim()
        error = sender.mail_send.MailSendError('recipient_unknown', address='cc@example.invalid')
        with mock.patch.object(sender.mail_send, 'switch_state', return_value={'can_send': True}), \
             mock.patch.object(sender.mail_send, 'load_config', return_value={}), \
             mock.patch.object(sender.mail_send, '_context', side_effect=error), \
             mock.patch.object(sender.mail_send, 'send_one') as send:
            result = sender.consume(self.project, 'synthetic-config', journal.read(str(self.host)), self.pin,
                                    clock=lambda: self.now, imap_factory=mock.Mock(), smtp_factory=mock.Mock())
        self.assertEqual(result[self.ident]['address'], 'cc@example.invalid')
        send.assert_not_called()

    def test_changed_placed_draft_is_distinguished_from_mailbox_unavailable(self):
        self.claim()
        for code, expected in (('draft_changed_in_mailbox', 'changed_since_approval'),
                               ('fingerprint_stale', 'changed_since_approval'),
                               ('mailbox_unavailable', 'draft_unavailable')):
            with self.subTest(code=code), \
                 mock.patch.object(sender.mail_send, 'switch_state', return_value={'can_send': True}), \
                 mock.patch.object(sender.mail_send, 'load_config', return_value={}), \
                 mock.patch.object(sender.mail_send, '_context', side_effect=sender.mail_send.MailSendError(code)), \
                 mock.patch.object(sender.mail_send, 'send_one') as send:
                if expected == 'draft_unavailable':
                    with self.assertRaisesRegex(sender.PreflightError, '^draft_unavailable$'):
                        sender.consume(self.project, 'synthetic-config', journal.read(str(self.host)), self.pin,
                                       clock=lambda: self.now, imap_factory=mock.Mock(), smtp_factory=mock.Mock())
                else:
                    result = sender.consume(self.project, 'synthetic-config', journal.read(str(self.host)), self.pin,
                                            clock=lambda: self.now, imap_factory=mock.Mock(), smtp_factory=mock.Mock())
                    self.assertEqual(result[self.ident]['reason'], expected)
                send.assert_not_called()
            if expected == 'changed_since_approval':
                (self.project / 'approvals' / sender.send_receipts.FILE).unlink()

    def test_foreign_project_pin_refused_before_receipt(self):
        self.claim()
        foreign = SimpleNamespace(source_project_id='wrong-project')
        with self.assertRaisesRegex(sender.PreflightError, 'project_mismatch'):
            sender.consume(self.project, 'synthetic-config', journal.read(str(self.host)), foreign,
                           clock=lambda: self.now, imap_factory=mock.Mock(), smtp_factory=mock.Mock())
        self.assertFalse((self.project / 'approvals' / sender.send_receipts.FILE).exists())

    def test_host_claim_replay_sends_once_with_attested_payload(self):
        digest = scheduled_recipients.binding(*self.context['scheduled_recipients'])
        host.cancel(str(self.host), self.pin, self.ident, 'owner@example.invalid')
        self.ident = host.schedule(str(self.host), self.pin, {'id': 'q1', 'status': 'pending', 'revision': 1},
                                   'owner@example.invalid', 'synthetic draft', 'a' * 64, digest,
                                   {'sub': 'synthetic', 'email': 'owner@example.invalid',
                                    'iat': 1, 'token_sha256': 'c' * 64}, self.now, self.now)
        self.claim()
        calls = []
        def fake_send(_project, _config, _id, **kwargs):
            attestor = kwargs['attestor']
            self.assertEqual(attestor({'state': 'proposed', 'draft_json': 'synthetic payload'}, kwargs['evidence']),
                             'owner@example.invalid')
            with self.assertRaises(sender.outbox.OutboxError):
                attestor({'state': 'proposed', 'draft_json': 'other payload'}, kwargs['evidence'])
            calls.append(kwargs['evidence']['schedule_id'])
            return {'state': 'sent', 'message_id': '<synthetic@example.invalid>'}
        first = self.run_bridge(fake_send)
        second = self.run_bridge(fake_send)
        self.assertEqual(first[self.ident]['state'], 'sent')
        self.assertEqual(second[self.ident]['state'], 'sent')
        self.assertEqual(calls, [self.ident])

    def test_disabled_switch_fails_without_mailbox_or_receipt(self):
        self.claim()
        for reason in ('send_config_unavailable', 'send_disabled', 'kill_switch'):
            with self.subTest(reason=reason), \
                 mock.patch.object(sender.mail_send, 'switch_state',
                                   return_value={'can_send': False, 'reason': reason}), \
                 mock.patch.object(sender.mail_send, '_context') as context, \
                 mock.patch.object(sender.mail_send, 'send_one') as send:
                with self.assertRaisesRegex(sender.PreflightError, '^not_configured$'):
                    sender.consume(self.project, 'synthetic-config', journal.read(str(self.host)), self.pin,
                                   clock=lambda: self.now, imap_factory=mock.Mock(), smtp_factory=mock.Mock())
            context.assert_not_called()
            send.assert_not_called()
            self.assertFalse((self.project / 'approvals' / sender.send_receipts.FILE).exists())

    def test_stale_claim_does_not_starve_another_due_send(self):
        digest = scheduled_recipients.binding(*self.context['scheduled_recipients'])
        other = host.schedule(str(self.host), self.pin, {'id': 'q2', 'status': 'pending', 'revision': 1},
                              'owner@example.invalid', 'synthetic draft', 'a' * 64, digest,
                              {'sub': 'synthetic', 'email': 'owner@example.invalid',
                               'iat': 1, 'token_sha256': 'c' * 64}, self.now, self.now)
        self.claim()
        host.claim(str(self.host), self.pin, other, self.now)
        fake_send = mock.Mock(return_value={'state': 'sent', 'message_id': '<synthetic@example.invalid>'})
        with self.assertRaisesRegex(sender.PreflightError, 'draft_changed'):
            self.run_bridge(fake_send)
        self.assertEqual(fake_send.call_count, 1)
        self.assertEqual(fake_send.call_args.args[2], 'q2')
        fake_send.reset_mock()
        with self.assertRaisesRegex(sender.PreflightError, 'draft_changed'):
            self.run_bridge(fake_send)
        fake_send.assert_not_called()


class SenderCommandTests(fixtures.ClaimedSendReceiptsTests):
    def test_command_uses_only_stdin_and_explicit_project_and_config(self):
        stream = io.BytesIO(b'synthetic journal\n')
        with mock.patch.object(sender.sys, 'stdin', SimpleNamespace(buffer=stream)), \
             mock.patch.object(sender, 'consume_envelope', return_value={}) as consume:
            self.assertEqual(sender.main(['--project', str(self.project), '--config', 'synthetic-config']), 0)
        consume.assert_called_once_with(str(self.project), 'synthetic-config', stream)

    def test_command_reports_refusal_without_echoing_private_error(self):
        output = io.StringIO()
        with mock.patch.object(sender.sys, 'stdin', SimpleNamespace(buffer=io.BytesIO(b''))), \
             mock.patch.object(sender.sys, 'stderr', output), \
             mock.patch.object(sender, 'consume_envelope', side_effect=sender.PreflightError('private detail')):
            self.assertEqual(sender.main(['--project', str(self.project), '--config', 'synthetic-config']), 1)
        self.assertNotIn('private detail', output.getvalue())
