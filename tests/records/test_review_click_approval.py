"""Click decisions bind the edited revision and can only approve Drafts placement."""
import fcntl
import json
import os
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import mock

from campaign_tool.records import approval_queue as aq, console_apply, console_journal, host_send_claim, host_scheduled_sender, mail_drafts, schedule_preview
from tests.records.test_correspondence_delegated import DelegatedDraftTests


class ClickApprovalTests(DelegatedDraftTests):
    def test_claimed_reapproval_holds_send_lock_through_check_and_edit(self):
        row = self.imported('claimed-reapproval-lock')
        claims = {'sub': 'example', 'email': 'actor@example.test', 'iat': 123, 'token_sha256': 'a' * 64}
        approved = aq.edit_and_click_approve(self.project, row['id'], claims['email'], 'First letter', claims,
                                             expected_revision=row['revision'])
        host = self.root / 'reapproval-lock-host'
        host.mkdir(mode=0o700)
        pin = SimpleNamespace(source_project_id=aq._project_id(self.project), run_id='synthetic', name='synthetic')
        click = datetime(2026, 12, 10, 12, tzinfo=timezone.utc)
        ident = host_send_claim.schedule_displayed_content(str(host), pin, {**approved, 'status': 'pending'},
            claims['email'], 'New letter', ('custodian@agency.example',), (), 'Synthetic subject', claims, click, click)
        host_send_claim.claim(str(host), pin, ident, click + timedelta(minutes=30))
        entry = console_journal.read(str(host))[0]
        from campaign_tool.records import console_review, mail_send
        observed = []
        original = aq.edit_and_click_approve

        def assert_locked(*args, **kwargs):
            fd = os.open(self.project / 'approvals' / mail_send.LOCK, os.O_RDWR)
            try:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            finally:
                os.close(fd)
            observed.append(True)

        def edit(*args, **kwargs):
            assert_locked()
            return original(*args, **kwargs)

        def delivery(*args, **kwargs):
            assert_locked()
            return True, None

        with mock.patch.object(console_review, 'delivery_context', side_effect=delivery), \
             mock.patch.object(aq, 'edit_and_click_approve', side_effect=edit):
            result = host_scheduled_sender.apply_claimed_edit(self.project, entry)
        self.assertEqual(result['body'], 'New letter')
        self.assertEqual(len(observed), 2)

    def test_claimed_reapproval_refuses_live_sent_or_unresolved_delivery(self):
        row = self.imported('claimed-reapproval-delivery')
        claims = {'sub': 'example', 'email': 'actor@example.test', 'iat': 123, 'token_sha256': 'a' * 64}
        approved = aq.edit_and_click_approve(self.project, row['id'], claims['email'], 'First letter', claims,
                                             expected_revision=row['revision'])
        host = self.root / 'reapproval-host'
        host.mkdir(mode=0o700)
        pin = SimpleNamespace(source_project_id=aq._project_id(self.project), run_id='synthetic', name='synthetic')
        click = datetime(2026, 12, 10, 12, tzinfo=timezone.utc)
        # The claimed sender receives a validated entry; the host's matching-refusal
        # guard is exercised separately by the hosted and journal tests.
        pending = {**approved, 'status': 'pending'}
        ident = host_send_claim.schedule_displayed_content(str(host), pin, pending, claims['email'], 'New letter',
            ('custodian@agency.example',), (), 'Synthetic subject', claims, click, click)
        host_send_claim.claim(str(host), pin, ident, click + timedelta(minutes=30))
        entry = console_journal.read(str(host))[0]
        for state in ('sent', 'attempt'):
            with mock.patch.object(host_scheduled_sender.mail_send, 'results', return_value=[{
                    'queue_id': row['id'], 'revision': approved['revision'], 'state': state}]):
                with self.assertRaisesRegex(aq.ApprovalQueueError, 'delivery_unresolved'):
                    host_scheduled_sender.apply_claimed_edit(self.project, entry)
        self.assertEqual(next(r for r in aq.load_queue(self.project) if r['id'] == row['id'])['body'], 'First letter')

    def test_click_can_atomically_revise_an_approved_placed_draft(self):
        row = self.imported('click-placed-revision')
        claims = {'sub': 'example', 'email': 'actor@example.test', 'iat': 123,
                  'token_sha256': 'a' * 64}
        previous = aq.edit_and_click_approve(self.project, row['id'], claims['email'], 'First letter', claims,
                                             expected_revision=row['revision'])
        self.assertEqual(self.place()['placed'], 1)
        self.assertEqual(len(mail_drafts.placements(self.project)), 1)
        revised = aq.edit_and_click_approve(self.project, row['id'], claims['email'], 'Revised letter', claims,
                                            expected_revision=previous['revision'])
        self.assertEqual((revised['status'], revised['body'], revised['revision']),
                         ('approved', 'Revised letter', previous['revision'] + 2))
        saved = self.queue_bytes()
        self.assertEqual(aq.edit_and_click_approve(self.project, row['id'], claims['email'], 'Revised letter',
                                                  claims, expected_revision=previous['revision']), revised)
        self.assertEqual(self.queue_bytes(), saved)
        with self.assertRaises(aq.ApprovalQueueError):
            aq.edit_and_click_approve(self.project, row['id'], claims['email'], 'Stale letter', claims,
                                      expected_revision=previous['revision'])
        with self.assertRaises(aq.ApprovalQueueError):
            aq.edit_and_click_approve(self.project, row['id'], claims['email'], 'First letter', claims,
                                      expected_revision=row['revision'])
        self.assertEqual(self.queue_bytes(), saved)

    def test_stale_claim_is_terminal_and_never_places_or_sends(self):
        row = self.imported('claimed-stale-terminal')
        host = self.root / 'stale-host'
        host.mkdir(mode=0o700)
        pin = SimpleNamespace(source_project_id=aq._project_id(self.project), run_id='synthetic', name='synthetic')
        click = datetime(2026, 12, 10, 12, tzinfo=timezone.utc)
        due = click + timedelta(minutes=30)
        claims = {'sub': 'example', 'email': 'actor@example.test', 'iat': 123, 'token_sha256': 'a' * 64}
        ident = host_send_claim.schedule_displayed_content(str(host), pin, row, claims['email'], 'New letter',
            ('custodian@agency.example',), (), 'Synthetic subject', claims, click, click)
        host_send_claim.claim(str(host), pin, ident, due)
        aq.edit(self.project, row['id'], claims['email'], 'Different letter', expected_revision=row['revision'])
        with mock.patch.object(host_scheduled_sender.mail_send, 'switch_state', return_value={'can_send': True}), \
             mock.patch.object(host_scheduled_sender.mail_send, 'load_config', return_value={'imap_config': '/synthetic'}), \
             mock.patch.object(mail_drafts, 'load_config', return_value={}), \
             mock.patch.object(mail_drafts, 'place') as place, \
             mock.patch.object(host_scheduled_sender.mail_send, 'send_one') as send:
            for _ in range(2):
                result = host_scheduled_sender.consume(self.project, 'synthetic', console_journal.read(str(host)),
                    pin, clock=lambda: due, imap_factory=mock.Mock(), smtp_factory=mock.Mock())
                self.assertEqual(result[ident]['state'], 'refused')
                self.assertEqual(result[ident]['reason'], 'changed_since_approval')
        place.assert_not_called()
        send.assert_not_called()

    def test_claimed_schedule_replays_exact_edit_and_refuses_stale(self):
        row = self.imported('claimed-replay')
        host = self.root / 'claimed-host'
        host.mkdir(mode=0o700)
        pin = SimpleNamespace(source_project_id=aq._project_id(self.project), run_id='synthetic', name='synthetic')
        click = datetime(2026, 12, 10, 12, tzinfo=timezone.utc)
        claims = {'sub': 'example', 'email': 'actor@example.test', 'iat': 123, 'token_sha256': 'a' * 64}
        ident = host_send_claim.schedule_displayed_content(str(host), pin, row, claims['email'], 'New letter',
            ('custodian@agency.example',), (), 'Synthetic subject', claims, click, click)
        entry = console_journal.read(str(host))[0]
        host_send_claim.claim(str(host), pin, ident, click + timedelta(minutes=30))
        self.assertEqual(host_send_claim.claimed_schedules(console_journal.read(str(host)), pin), [entry])
        config, factory = object(), mock.Mock()
        with mock.patch.object(mail_drafts, 'place', return_value={'placed': 1}) as place:
            host_scheduled_sender.place_claimed_draft(self.project, entry, config, factory=factory, now=click)
            host_scheduled_sender.place_claimed_draft(self.project, entry, config, factory=factory, now=click)
        self.assertEqual(place.call_count, 2)
        place.assert_called_with(self.project, config, factory=factory, now=click,
                                 only_id=row['id'], only_revision=2)
        result = next(r for r in aq.load_queue(self.project) if r['id'] == row['id'])
        self.assertEqual((result['status'], result['revision'], result['body']), ('approved', 2, 'New letter'))
        aq.edit(self.project, row['id'], claims['email'], 'Later change', expected_revision=2)
        before = self.queue_bytes()
        with mock.patch.object(mail_drafts, 'place') as place, self.assertRaises(aq.ApprovalQueueError):
            host_scheduled_sender.place_claimed_draft(self.project, entry, config, factory=factory, now=click)
        place.assert_not_called()
        self.assertEqual(self.queue_bytes(), before)

    def test_schedule_apply_and_crash_replay_bind_click_date(self):
        row = self.imported('scheduled-apply')
        host = self.root / 'host-decisions'
        host.mkdir(mode=0o700)
        pin = SimpleNamespace(source_project_id=aq._project_id(self.project), run_id='synthetic', name='synthetic')
        click = datetime(2026, 12, 10, 12, 0, 0, 123456, tzinfo=timezone.utc)
        claims = {'sub': 'example', 'email': 'actor@example.test', 'iat': 123, 'token_sha256': 'a' * 64}
        thread = None
        sender = 'organizer@example.invalid'
        preview = schedule_preview.prospective(row, thread, sender, 'New letter', click,
                                                known_addresses={'custodian@agency.example'})
        host_send_claim.schedule(str(host), pin, row, claims['email'], 'New letter', preview['fingerprint'],
                                 preview['recipients_sha256'],
                                 claims, click, click)
        entry = console_journal.read(str(host))[0]
        host_send_claim.claim(str(host), pin, entry['entry_id'], click + timedelta(minutes=30))
        claimed = host_send_claim.claimed_schedules(console_journal.read(str(host)), pin)[0]
        host_scheduled_sender.apply_claimed_edit(self.project, claimed)
        host_scheduled_sender.apply_claimed_edit(self.project, claimed)
        result = next(r for r in aq.load_queue(self.project) if r['id'] == row['id'])
        self.assertEqual(result['approval_evidence']['placement_date'], '2026-12-10T12:00:00Z')
        self.assertEqual(result['body'], 'New letter')
        raw = mail_drafts.build_message(result, thread, sender, now=mail_drafts._stable_date(result, click))
        self.assertEqual(mail_drafts.fingerprint(raw), preview['fingerprint'])

    def test_scheduled_placement_date_survives_later_apply_and_exact_replay(self):
        row = self.imported('scheduled-date')
        claims = {'sub': 'example', 'email': 'actor@example.test', 'iat': 123,
                  'token_sha256': 'a' * 64}
        date = '2026-12-10T12:00:00Z'
        done = aq.edit_and_click_approve(self.project, row['id'], 'actor via Access', 'New letter', claims,
                                         expected_revision=0, placement_date=date)
        self.assertEqual(mail_drafts._stable_date(done, None).strftime('%Y-%m-%dT%H:%M:%SZ'), date)
        self.assertEqual(aq.edit_and_click_approve(self.project, row['id'], 'actor via Access', 'New letter',
                                                  claims, expected_revision=0, placement_date=date), done)
        with self.assertRaises(aq.ApprovalQueueError):
            aq.edit_and_click_approve(self.project, row['id'], 'actor via Access', 'New letter', claims,
                                      expected_revision=0, placement_date='2026-12-10T12:00:01Z')

    def test_invalid_placement_date_leaves_queue_untouched(self):
        row = self.imported('invalid-scheduled-date')
        claims = {'sub': 'example', 'email': 'actor@example.test', 'iat': 123, 'token_sha256': 'a' * 64}
        before = self.queue_bytes()
        for date in ('2026-02-30T12:00:00Z', '2026-12-10T12:00:00+00:00', ''):
            with self.assertRaises(aq.ApprovalQueueError):
                aq.edit_and_click_approve(self.project, row['id'], 'actor via Access', 'New letter', claims,
                                          expected_revision=0, placement_date=date)
        self.assertEqual(self.queue_bytes(), before)

    def test_click_edit_is_atomic_stale_safe_and_replayable(self):
        row = self.imported('click-letter')
        proof = {'sub': 'example', 'email': 'actor@example.test', 'iat': 123,
                 'token_sha256': 'a' * 64}
        body = 'Edited synthetic letter'
        done = aq.edit_and_click_approve(self.project, row['id'], 'actor via Access', body, proof,
                                         expected_revision=0)
        self.assertEqual((done['status'], done['body'], done['revision']), ('approved', body, 2))
        self.assertEqual(done['approval_evidence']['click'], proof)
        before = self.queue_bytes()
        self.assertEqual(aq.edit_and_click_approve(self.project, row['id'], 'actor via Access', body, proof,
                                                  expected_revision=0), done)
        with self.assertRaises(aq.ApprovalQueueError) as caught:
            aq.edit_and_click_approve(self.project, row['id'], 'actor via Access', 'stale', proof,
                                      expected_revision=0)
        self.assertEqual(caught.exception.code, 'stale_revision')
        self.assertEqual(self.queue_bytes(), before)

    def test_invalid_audit_proof_does_not_write(self):
        row = self.imported('invalid-click')
        before = self.queue_bytes()
        with self.assertRaises(aq.ApprovalQueueError):
            aq.edit_and_click_approve(self.project, row['id'], 'actor', 'Synthetic', {}, expected_revision=0)
        self.assertEqual(self.queue_bytes(), before)

    def test_journal_apply_replay_and_stale_refusal(self):
        row = self.imported('apply-click')
        claims = {'sub': 'example', 'email': 'actor@example.test', 'iat': 123, 'token_sha256': 'a' * 64}
        entry = {'action': 'edit_click_approve', 'target_id': row['id'], 'revision_seen': 0,
                 'actor': 'actor via Access', 'value': json.dumps({'body': 'New letter', 'claims': claims})}
        self.assertEqual(console_apply.outcome(self.project, entry), 'APPLIED')
        self.assertTrue(console_apply._landed(self.project, entry, 0))
        self.assertEqual(console_apply.outcome(self.project, entry), 'APPLIED')
        entry['value'] = json.dumps({'body': 'Different stale letter', 'claims': claims})
        self.assertFalse(console_apply._landed(self.project, entry, 0))
        self.assertEqual(console_apply.outcome(self.project, entry), 'STALE_REVISION')
