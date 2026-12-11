"""Host decision lock serializes cancellation with a due claim, never SMTP."""
import concurrent.futures
import io
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest import mock

from campaign_tool.records import console_apply, console_journal as journal, host_send_claim as host, schedule_content

class HostClaimTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = self.temp.name
        self.pin = SimpleNamespace(source_project_id='synthetic', run_id='r', name='n')
        self.now = datetime(2026, 12, 10, tzinfo=timezone.utc)
        self.schedule = self.add_schedule('draft', self.now)

    def add_schedule(self, ident, clicked):
        return host.schedule(self.path, self.pin, {'id': ident, 'status': 'pending', 'revision': 1},
                             'G', 'synthetic draft', 'a' * 64, 'b' * 64,
                             {'sub': 'synthetic', 'email': 'G', 'iat': 1, 'token_sha256': 'c' * 64},
                             clicked, clicked)

    def cancel(self):
        return host.cancel(self.path, self.pin, self.schedule, 'G')

    def claim(self):
        return host.claim(self.path, self.pin, self.schedule, self.now)

    def test_attended_boundary_is_durable_one_time_and_pins_locked_prefix(self):
        before = journal.read(self.path)
        boundary = host.capture_activation(self.path, self.pin)
        self.assertEqual(boundary, host.activation_boundary(before, self.pin))
        self.assertEqual(host.read_activation(self.path, self.pin), boundary)
        self.add_schedule('after-activation', self.now)
        self.assertEqual(host.read_activation(self.path, self.pin), boundary)
        with self.assertRaisesRegex(journal.JournalError, 'activation_exists'):
            host.capture_activation(self.path, self.pin)
        with self.assertRaisesRegex(journal.JournalError, 'activation_invalid'):
            host.read_activation(self.path, SimpleNamespace(source_project_id='other'))

    def test_activation_missing_corrupt_and_changed_journal_fail_closed(self):
        with self.assertRaisesRegex(journal.JournalError, 'activation_invalid'):
            host.read_activation(self.path, self.pin)
        host.capture_activation(self.path, self.pin)
        activation = Path(self.path) / host.ACTIVATION
        original = activation.read_bytes()
        activation.write_bytes(b'{"project":')
        with self.assertRaisesRegex(journal.JournalError, 'activation_invalid'):
            host.read_activation(self.path, self.pin)
        activation.write_bytes(original)
        journal_path = Path(self.path) / journal.FILE
        journal_path.write_bytes(b'')
        with self.assertRaisesRegex(journal.JournalError, 'activation_invalid'):
            host.read_activation(self.path, self.pin)

    def test_activation_prefix_excludes_old_claimed_and_unclaimed_schedules(self):
        old_claimed = self.add_schedule('old-claimed', self.now)
        host.claim(self.path, self.pin, old_claimed, self.now + timedelta(minutes=30))
        before = journal.read(self.path)
        boundary = host.activation_boundary(before, self.pin)
        # Claiming an older intent after the boundary must not make it new.
        host.claim(self.path, self.pin, self.schedule, self.now + timedelta(minutes=31))
        new = self.add_schedule('new', self.now + timedelta(minutes=31))
        after = journal.read(self.path)
        self.assertEqual(host.post_activation_ids(after, self.pin, boundary), {new})
        self.assertNotIn(self.schedule, host.post_activation_ids(after, self.pin, boundary))
        self.assertNotIn(old_claimed, host.post_activation_ids(after, self.pin, boundary))
        with self.assertRaisesRegex(journal.JournalError, 'activation_invalid'):
            host.post_activation_ids(after[1:], self.pin, boundary)
        changed = [dict(row) for row in after]
        changed[0]['value'] = 'tampered'
        with self.assertRaisesRegex(journal.JournalError, 'activation_invalid'):
            host.post_activation_ids(changed, self.pin, boundary)
        with self.assertRaisesRegex(journal.JournalError, 'activation_invalid'):
            host.post_activation_ids(after, SimpleNamespace(source_project_id='other'), boundary)
        with self.assertRaisesRegex(journal.JournalError, 'schedule_duplicate'):
            host.post_activation_ids(after + [after[0]], self.pin, boundary)

    def test_claim_checks_activation_prefix_under_journal_lock(self):
        boundary = host.capture_activation(self.path, self.pin)
        new = self.add_schedule('after-boundary', self.now)
        due = self.now + timedelta(minutes=30)
        with self.assertRaisesRegex(journal.JournalError, 'schedule_before_activation'):
            host.claim(self.path, self.pin, self.schedule, due, boundary=boundary)
        bad = dict(boundary, prefix_sha256='0' * 64)
        with self.assertRaisesRegex(journal.JournalError, 'activation_invalid'):
            host.claim(self.path, self.pin, new, due, boundary=bad)
        host.claim(self.path, self.pin, new, due, boundary=boundary)
        entries = journal.read(self.path)
        self.assertEqual([entry['target_id'] for entry in entries if entry['action'] == host.CLAIM], [new])

    def test_due_scan_with_boundary_ignores_old_schedules(self):
        old_claimed = self.add_schedule('already-claimed', self.now)
        due = self.now + timedelta(minutes=30)
        host.claim(self.path, self.pin, old_claimed, due)
        boundary = host.capture_activation(self.path, self.pin)
        new = self.add_schedule('new-schedule', self.now)
        host.claim_due(self.path, self.pin, due, boundary=boundary)
        entries = journal.read(self.path)
        self.assertEqual({entry['target_id'] for entry in entries if entry['action'] == host.CLAIM},
                         {old_claimed, new})
        self.assertEqual([entry['entry_id'] for entry in host.claimed_schedules(entries, self.pin, boundary=boundary)],
                         [new])
        with self.assertRaisesRegex(journal.JournalError, 'activation_invalid'):
            host.claim_due(self.path, self.pin, due, boundary=dict(boundary, count=999))
        with self.assertRaisesRegex(journal.JournalError, 'activation_invalid'):
            host.claimed_schedules(entries, self.pin, boundary=dict(boundary, count=999))

    def test_snapshot_retains_old_claim_for_boundary_validation(self):
        due = self.now + timedelta(minutes=30)
        host.claim(self.path, self.pin, self.schedule, due)
        boundary = host.capture_activation(self.path, self.pin)
        new = self.add_schedule('new-after-activation', self.now)
        raw = host.claim_and_snapshot(self.path, self.pin, due, boundary=boundary)
        entries = journal.parse(raw)
        self.assertEqual([e['entry_id'] for e in host.claimed_schedules(entries, self.pin, boundary=boundary)], [new])

    def test_standalone_claim_requires_stored_activation(self):
        args = ['--decisions-dir', self.path, '--export-root', 'synthetic']
        out = SimpleNamespace(buffer=io.BytesIO())
        due = self.now + timedelta(minutes=30)
        with mock.patch.object(journal, 'check_dir'), \
             mock.patch.object(journal.snap, 'Pinner') as pinner, \
             mock.patch.object(host, '_now', return_value=due), \
             mock.patch.object(host.sys, 'stdout', out), \
             mock.patch.object(host.sys, 'stderr', io.StringIO()):
            pinner.return_value.pin.return_value = self.pin
            self.assertEqual(host.main(args), 1)
            self.assertFalse(any(e['action'] == host.CLAIM for e in journal.read(self.path)))
            host.capture_activation(self.path, self.pin)
            new = self.add_schedule('after-cutoff', self.now)
            self.assertEqual(host.main(args), 0)
        entries = journal.parse(out.buffer.getvalue())
        self.assertEqual([e['target_id'] for e in entries if e['action'] == host.CLAIM], [new])

    def test_control_rows_are_not_applied_as_queue_decisions(self):
        self.cancel()
        other = self.add_schedule('other', self.now)
        host.claim(self.path, self.pin, other, self.now + timedelta(minutes=30))
        host.record_refusal(self.path, self.pin, {'schedule_id': other, 'state': 'refused',
                            'at': '2026-12-10T00:30:01Z', 'reason': 'changed_since_approval'})
        output = io.StringIO()
        with mock.patch.object(console_apply, 'ledger', return_value=({}, {})), \
             mock.patch.object(console_apply.aq, '_project_id', return_value=self.pin.source_project_id), \
             mock.patch.object(console_apply, 'settle', return_value='APPLIED') as settle, \
             mock.patch.object(console_apply, '_receipt') as receipt, \
             mock.patch.object(console_apply.sys, 'stdout', output):
            self.assertEqual(console_apply.main(['--project', self.path, '--from-journal',
                                                  str(Path(self.path) / journal.FILE)]), 0)
        settle.assert_not_called()
        receipt.assert_not_called()
        self.assertEqual(output.getvalue().count('SCHEDULE_CONTROL'), 5)

    def test_click_binds_deadline_actor_body_and_recipient_digest(self):
        row = journal.read(self.path)[0]
        value = host.schedule_value(row)
        self.assertEqual(value['body'], 'synthetic draft')
        self.assertEqual(value['due_at'], '2026-12-10T00:30:00.000000Z')
        self.assertEqual(value['recipients_sha256'], 'b' * 64)
        self.assertEqual(value['provenance']['email'], row['actor'])
        with self.assertRaisesRegex(journal.JournalError, 'schedule_already_active'):
            self.add_schedule('draft', self.now)

    def test_review_schedule_state_tracks_cancel_claim_and_project(self):
        state = host.review_schedule(journal.read(self.path), self.pin, 'draft')
        self.assertEqual(state, {'state': 'scheduled', 'schedule_id': self.schedule,
                                 'due_at': '2026-12-10T00:30:00.000000Z'})
        self.assertIsNone(host.review_schedule(journal.read(self.path), self.pin, 'another'))
        host.claim(self.path, self.pin, self.schedule, self.now + timedelta(minutes=30))
        self.assertEqual(host.review_schedule(journal.read(self.path), self.pin, 'draft')['state'], 'claimed')
        host.record_refusal(self.path, self.pin, {'schedule_id': self.schedule, 'state': 'refused',
                            'at': '2026-12-10T00:30:01Z', 'reason': 'changed_since_approval'})
        self.assertEqual(host.review_schedule(journal.read(self.path), self.pin, 'draft')['state'], 'refused')
        next_id = self.add_schedule('draft', self.now + timedelta(minutes=31))
        host.cancel(self.path, self.pin, next_id, 'G')
        self.assertEqual(host.review_schedule(journal.read(self.path), self.pin, 'draft')['state'], 'cancelled')
        other_pin = SimpleNamespace(source_project_id='other', run_id='r', name='n')
        self.assertIsNone(host.review_schedule(journal.read(self.path), other_pin, 'draft'))

    def test_content_only_click_journal_and_claim(self):
        row = {'id': 'other', 'status': 'pending', 'revision': 4}
        proof = {'sub': 'synthetic', 'email': 'G', 'iat': 1, 'token_sha256': 'c' * 64}
        ident = host.schedule_displayed_content(
            self.path, self.pin, row, 'G', 'edited body', ('to@example.invalid',),
            ('cc@example.invalid',), 'Subject', proof, self.now, self.now)
        entry = journal.read(self.path)[-1]
        value = host.schedule_value(entry)
        self.assertEqual(value['content_sha256'], schedule_content.digest(
            'other', 4, ('to@example.invalid',), ('cc@example.invalid',), 'Subject', 'edited body'))
        self.assertNotIn('fingerprint', value)
        self.assertNotIn('recipients_sha256', value)
        host.claim(self.path, self.pin, ident, self.now + timedelta(minutes=30))
        self.assertEqual(host.claimed_schedules(journal.read(self.path), self.pin)[0]['entry_id'], ident)

    def test_invalid_content_click_does_not_write_a_schedule(self):
        row = {'id': 'other', 'status': 'pending', 'revision': 1}
        proof = {'sub': 'synthetic', 'email': 'G', 'iat': 1, 'token_sha256': 'c' * 64}
        with self.assertRaises(journal.JournalError):
            host.schedule_displayed_content(self.path, self.pin, row, 'G', 'body',
                                            ('bad address',), (), 'subject', proof, self.now, self.now)
        self.assertEqual(len(journal.read(self.path)), 1)

    def test_displayed_header_click_binds_parsed_addresses_and_rejects_invalid(self):
        row = {'id': 'other', 'status': 'pending', 'revision': 4}
        proof = {'sub': 'synthetic', 'email': 'G', 'iat': 1, 'token_sha256': 'c' * 64}
        with self.assertRaisesRegex(journal.JournalError, 'schedule_invalid'):
            host.schedule_displayed_headers(self.path, self.pin, row, 'G', 'edited body',
                                            'to@example.invalid', 'bad address', 'Subject',
                                            proof, self.now, self.now)
        self.assertEqual(len(journal.read(self.path)), 1)
        host.schedule_displayed_headers(self.path, self.pin, row, 'G', 'edited body',
                                        'Person <to@example.invalid>', 'cc@example.invalid', 'Subject',
                                        proof, self.now, self.now)
        value = host.schedule_value(journal.read(self.path)[-1])
        self.assertEqual(value['content_sha256'], schedule_content.digest(
            'other', 4, ('to@example.invalid',), ('cc@example.invalid',), 'Subject', 'edited body'))

    def test_journal_append_syncs_file_and_directory_before_returning(self):
        # A first schedule or claim may create decisions.jsonl. Syncing only the
        # file does not make its directory entry durable after a host crash.
        import os
        import stat
        synced = []
        real_fsync = os.fsync

        def fsync(fd):
            synced.append(stat.S_ISDIR(os.fstat(fd).st_mode))
            real_fsync(fd)

        with mock.patch.object(journal.os, 'fsync', side_effect=fsync):
            self.add_schedule('other', self.now)
        self.assertEqual(synced, [False, True])

    def test_bad_provenance_or_click_window_records_nothing(self):
        row = {'id': 'other', 'status': 'pending', 'revision': 1}
        proof = {'sub': 'synthetic', 'email': 'G', 'iat': 1, 'token_sha256': 'c' * 64}
        for actor, token_proof, clicked, current in (
                ('not-G', proof, self.now, self.now),
                ('G', {**proof, 'token_sha256': 'not-a-digest'}, self.now, self.now),
                ('G', proof, self.now + timedelta(seconds=1), self.now),
                ('G', proof, self.now, self.now + timedelta(minutes=30))):
            with self.assertRaises(journal.JournalError):
                host.schedule(self.path, self.pin, row, actor, 'body', 'a' * 64, 'b' * 64,
                              token_proof, clicked, current)
        self.assertEqual(len(journal.read(self.path)), 1)

    def test_pending_edit_blocks_click_until_in_export_applied_ids(self):
        edit = journal.append(self.path, self.pin, 'G', '/approvals/edit', 'edit', 'other', 1, 'prior edit')
        with self.assertRaisesRegex(journal.JournalError, 'schedule_decision_pending'):
            self.add_schedule('other', self.now)
        ident = host.schedule(self.path, self.pin, {'id': 'other', 'status': 'pending', 'revision': 2},
                              'G', 'new draft', 'a' * 64, 'b' * 64,
                              {'sub': 'synthetic', 'email': 'G', 'iat': 1, 'token_sha256': 'c' * 64},
                              self.now, self.now, applied_ids=[edit])
        self.assertEqual(host.schedule_value(journal.read(self.path)[-1])['body'], 'new draft')
        self.assertTrue(ident)

    def test_pending_drafts_click_blocks_scheduling(self):
        journal.append(self.path, self.pin, 'G', '/approvals/edit-click-approve',
                       'edit_click_approve', 'other', 1, 'synthetic')
        with self.assertRaisesRegex(journal.JournalError, 'schedule_decision_pending'):
            self.add_schedule('other', self.now)
        self.assertEqual(len(journal.read(self.path)), 2)

    def test_pending_phone_approval_blocks_scheduling(self):
        journal.append(self.path, self.pin, 'G', '/approvals/phone-approve',
                       'phone_approve', 'other', 1, 'synthetic')
        with self.assertRaisesRegex(journal.JournalError, 'schedule_decision_pending'):
            self.add_schedule('other', self.now)
        self.assertEqual(len(journal.read(self.path)), 2)

    def test_concurrent_duplicate_clicks_create_only_one_schedule(self):
        def attempt():
            try:
                return self.add_schedule('other', self.now)
            except journal.JournalError:
                return None
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: attempt(), range(2)))
        self.assertEqual(sum(value is not None for value in results), 1)

    def test_active_schedule_blocks_other_queue_decisions_until_cancel(self):
        errors = []
        handler = SimpleNamespace(server=SimpleNamespace(decisions_dir=self.path, actor='G'), pin=self.pin,
                                  actor='G', path='/approvals/edit', _fail=errors.append)
        row = {'id': 'draft', 'revision': 1, 'status': 'pending'}
        self.assertFalse(journal.queue(handler, 'edit', 'draft', 'other text', row, '1', None))
        self.assertEqual(errors, [409])
        self.cancel()
        self.assertTrue(journal.queue(handler, 'edit', 'draft', 'other text', row, '1', None))

    def test_terminal_refusal_projection_releases_edit_but_not_old_claim(self):
        self.now += timedelta(minutes=30)
        self.claim()
        receipt = {'schedule_id': self.schedule, 'state': 'refused',
                   'at': '2026-12-10T00:30:01Z', 'reason': 'recipient_unknown',
                   'address': 'cc@example.invalid'}
        first = host.record_refusal(self.path, self.pin, receipt)
        self.assertEqual(host.record_refusal(self.path, self.pin, receipt), first)
        entries = journal.read(self.path)
        host.guard_queue(entries, self.pin, 'draft')
        self.assertEqual([row['entry_id'] for row in host.claimed_schedules(entries, self.pin)], [self.schedule])
        self.assertEqual(len([row for row in entries if row['action'] == host.REFUSAL]), 1)
        fresh = self.add_schedule('draft', self.now)
        self.assertNotEqual(fresh, self.schedule)
        with self.assertRaisesRegex(journal.JournalError, 'refusal_conflict'):
            host.record_refusal(self.path, self.pin, {**receipt, 'address': 'other@example.invalid'})

    def test_only_latest_schedule_refusal_is_shown_for_its_draft_and_project(self):
        self.assertIsNone(host.latest_refusal(journal.read(self.path), self.pin, 'draft'))
        self.now += timedelta(minutes=30)
        self.claim()
        receipt = {'schedule_id': self.schedule, 'state': 'refused',
                   'at': '2026-12-10T00:30:01Z', 'reason': 'recipient_unknown',
                   'address': 'cc@example.invalid'}
        host.record_refusal(self.path, self.pin, receipt)
        self.assertEqual(host.latest_refusal(journal.read(self.path), self.pin, 'draft'), receipt)
        self.assertIsNone(host.latest_refusal(journal.read(self.path), self.pin, 'other'))
        self.assertIsNone(host.latest_refusal(journal.read(self.path),
                                              SimpleNamespace(source_project_id='other'), 'draft'))
        self.add_schedule('draft', self.now)
        self.assertIsNone(host.latest_refusal(journal.read(self.path), self.pin, 'draft'))

    def test_approved_revision_requires_its_own_latest_terminal_refusal(self):
        proof = {'sub': 'synthetic', 'email': 'G', 'iat': 1, 'token_sha256': 'c' * 64}
        row = {'id': 'draft', 'status': 'approved', 'revision': 3}
        def revise(candidate):
            return host.schedule_displayed_content(self.path, self.pin, candidate, 'G', 'revised',
                ('to@example.invalid',), (), 'Subject', proof, self.now, self.now)
        with self.assertRaises(journal.JournalError):
            revise(row)
        self.now += timedelta(minutes=30)
        self.claim()
        host.record_refusal(self.path, self.pin, {'schedule_id': self.schedule, 'state': 'refused',
                            'at': '2026-12-10T00:30:01Z', 'reason': 'changed_since_approval'})
        with self.assertRaises(journal.JournalError):
            revise({**row, 'revision': 4})
        replacement = revise(row)
        self.assertNotEqual(replacement, self.schedule)
        with self.assertRaises(journal.JournalError):
            revise(row)

    def test_refusal_projection_requires_claim_and_valid_receipt(self):
        receipt = {'schedule_id': self.schedule, 'state': 'refused',
                   'at': '2026-12-10T00:30:01Z', 'reason': 'changed_since_approval'}
        with self.assertRaisesRegex(journal.JournalError, 'refusal_unclaimed'):
            host.record_refusal(self.path, self.pin, receipt)
        self.now += timedelta(minutes=30)
        self.claim()
        with self.assertRaisesRegex(journal.JournalError, 'refusal_invalid'):
            host.record_refusal(self.path, self.pin, {**receipt, 'address': 'extra'})
        with self.assertRaisesRegex(journal.JournalError, 'schedule_already_active'):
            host.guard_queue(journal.read(self.path), self.pin, 'draft')

    def test_active_schedule_blocks_drafts_only_click_too(self):
        with self.assertRaisesRegex(journal.JournalError, 'schedule_already_active'):
            journal.append(self.path, self.pin, 'G', '/approvals/edit-click-approve', 'edit_click_approve',
                           'draft', 1, 'synthetic', guard_queue=True)
        self.assertEqual(len(journal.read(self.path)), 1)

    def test_concurrent_edit_and_schedule_cannot_both_be_recorded(self):
        handler = SimpleNamespace(server=SimpleNamespace(decisions_dir=self.path, actor='G'), pin=self.pin,
                                  actor='G', path='/approvals/edit', _fail=lambda _status: None)
        row = {'id': 'other', 'revision': 1, 'status': 'pending'}
        def schedule():
            try:
                self.add_schedule('other', self.now)
                return True
            except journal.JournalError:
                return False
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(schedule)
            second = pool.submit(journal.queue, handler, 'edit', 'other', 'edit', row, '1', None)
            self.assertNotEqual(first.result(), second.result())

    def test_concurrent_drafts_click_and_schedule_cannot_both_be_recorded(self):
        def drafts_click():
            try:
                journal.append(self.path, self.pin, 'G', '/approvals/edit-click-approve',
                               'edit_click_approve', 'other', 1, 'synthetic', guard_queue=True)
                return True
            except journal.JournalError:
                return False
        def schedule():
            try:
                self.add_schedule('other', self.now)
                return True
            except journal.JournalError:
                return False
        with mock.patch.object(journal, 'overlay', return_value={}), \
                mock.patch.object(journal, 'pending_edit_ids', return_value=set()):
            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                first = pool.submit(schedule)
                second = pool.submit(drafts_click)
                self.assertNotEqual(first.result(), second.result())

    def test_modified_delay_is_refused_before_claim(self):
        entry = journal.read(self.path)[0]
        value = host.schedule_value(entry)
        value['due_at'] = '2026-12-10T00:01:00Z'
        entry['value'] = journal._canon(value)
        with self.assertRaisesRegex(journal.JournalError, 'schedule_invalid'):
            host.schedule_value(entry)

    def test_cancelled_schedule_is_skipped_before_decoding_its_value(self):
        self.cancel()
        malformed = journal.append(self.path, self.pin, 'G', '/review/schedule', host.SCHEDULE,
                                   'bad-draft', 1, '{invalid')
        host.cancel(self.path, self.pin, malformed, 'G')
        later = self.add_schedule('other', self.now)
        self.now += timedelta(minutes=30)
        self.assertEqual(len(host.claim_due(self.path, self.pin, self.now)), 1)
        self.assertEqual([entry['entry_id'] for entry in
                          host.claimed_schedules(journal.read(self.path), self.pin)], [later])

    def test_cancel_wins_after_due_before_claim(self):
        self.now += timedelta(minutes=31)
        self.cancel()
        with self.assertRaisesRegex(journal.JournalError, 'schedule_cancelled'):
            self.claim()

    def test_claim_wins_and_repeated_tick_cannot_claim(self):
        self.now += timedelta(minutes=30)
        self.claim()
        with self.assertRaisesRegex(journal.JournalError, 'send_already_claimed'):
            self.cancel()
        with self.assertRaisesRegex(journal.JournalError, 'send_already_claimed'):
            self.claim()

    def test_repeated_cancel_is_idempotent(self):
        first = self.cancel()
        self.assertEqual(first, self.cancel())
        self.assertEqual(len(journal.read(self.path)), 2)
        self.assertEqual(host.claimed_schedules(journal.read(self.path), self.pin), [])

    def test_cancel_then_identical_click_cannot_duplicate_schedule_id(self):
        self.cancel()
        with self.assertRaisesRegex(journal.JournalError, 'schedule_duplicate'):
            self.add_schedule('draft', self.now)
        self.assertEqual(host.claimed_schedules(journal.read(self.path), self.pin), [])

    def test_fresh_click_after_cancel_can_schedule_again(self):
        self.cancel()
        self.now += timedelta(microseconds=1)
        fresh = self.add_schedule('draft', self.now)
        self.assertNotEqual(fresh, self.schedule)
        self.now += timedelta(minutes=30)
        host.claim(self.path, self.pin, fresh, self.now)
        self.assertEqual([entry['entry_id'] for entry in host.claimed_schedules(journal.read(self.path), self.pin)],
                         [fresh])

    def test_tick_claims_only_due_and_replays_after_crash(self):
        later = self.add_schedule('later', self.now + timedelta(hours=1))
        self.now += timedelta(minutes=30)
        self.assertEqual(len(host.claim_due(self.path, self.pin, self.now)), 1)
        self.assertEqual(host.claim_due(self.path, self.pin, self.now), [])
        self.assertEqual([r['entry_id'] for r in host.claimed_schedules(journal.read(self.path), self.pin)],
                         [self.schedule])
        self.now += timedelta(hours=1)
        self.assertEqual(len(host.claim_due(self.path, self.pin, self.now)), 1)
        self.assertEqual([r['entry_id'] for r in host.claimed_schedules(journal.read(self.path), self.pin)],
                         [self.schedule, later])

    def test_tick_snapshot_contains_durable_claim_and_replays_it(self):
        self.now += timedelta(minutes=30)
        first = host.claim_and_snapshot(self.path, self.pin, self.now)
        entries = journal.parse(first)
        self.assertEqual([e['entry_id'] for e in host.claimed_schedules(entries, self.pin)], [self.schedule])
        self.assertEqual(host.claim_and_snapshot(self.path, self.pin, self.now), first)

    def test_tick_snapshot_refuses_unfinished_tail(self):
        with (Path(self.path) / journal.FILE).open('ab') as stream:
            stream.write(b'{"partial":')
        with self.assertRaisesRegex(journal.JournalError, 'journal_unfinished'):
            host.claim_and_snapshot(self.path, self.pin, self.now)

    def test_host_command_pins_and_validates_directory_before_streaming(self):
        boundary = host.capture_activation(self.path, self.pin)
        new = self.add_schedule('post-activation', self.now)
        self.now += timedelta(minutes=30)
        output = io.BytesIO()
        with mock.patch.object(host.sys, 'stdout', SimpleNamespace(buffer=output)), \
             mock.patch.object(host.journal, 'check_dir') as check, \
             mock.patch.object(host.journal.snap, 'Pinner') as pinner, \
             mock.patch.object(host, '_now', return_value=self.now):
            pinner.return_value.pin.return_value = self.pin
            self.assertEqual(host.main(['--decisions-dir', self.path, '--export-root', '/synthetic']), 0)
        check.assert_called_once_with(self.path, '/synthetic')
        self.assertEqual([e['entry_id'] for e in host.claimed_schedules(
            journal.parse(output.getvalue()), self.pin, boundary=boundary)], [new])

    def test_host_command_refuses_bad_directory_without_claim(self):
        output = io.BytesIO()
        errors = io.StringIO()
        with mock.patch.object(host.sys, 'stdout', SimpleNamespace(buffer=output)), \
             mock.patch.object(host.sys, 'stderr', errors), \
             mock.patch.object(host.journal, 'check_dir', side_effect=ValueError('private detail')):
            self.assertEqual(host.main(['--decisions-dir', self.path, '--export-root', '/synthetic']), 1)
        self.assertEqual(output.getvalue(), b'')
        self.assertNotIn('private detail', errors.getvalue())
        self.assertEqual(len(journal.read(self.path)), 1)

    def test_before_due_and_wrong_actor_refused(self):
        with self.assertRaisesRegex(journal.JournalError, 'not_due'):
            self.claim()
        with self.assertRaisesRegex(journal.JournalError, 'schedule_actor_mismatch'):
            host.cancel(self.path, self.pin, self.schedule, 'not-G')
        self.assertEqual(len(journal.read(self.path)), 1)

    def test_concurrent_claim_cancel_exactly_one_wins(self):
        self.now += timedelta(minutes=30)
        def attempt(fn):
            try:
                fn()
                return True
            except journal.JournalError:
                return False
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            cancel = pool.submit(attempt, self.cancel)
            claim = pool.submit(attempt, self.claim)
            self.assertNotEqual(cancel.result(), claim.result())
        self.assertEqual(len(journal.read(self.path)), 2)

    def test_partial_journal_refuses_claim_and_cancel(self):
        self.now += timedelta(minutes=30)
        with (Path(self.path) / journal.FILE).open('ab') as stream:
            stream.write(b'{"unfinished":')
        with self.assertRaisesRegex(journal.JournalError, 'journal_unfinished'):
            self.cancel()
        with self.assertRaisesRegex(journal.JournalError, 'journal_unfinished'):
            self.claim()

    def test_crash_after_claim_replays_and_cancelled_schedule_is_excluded(self):
        cancelled = self.add_schedule('other', self.now)
        host.cancel(self.path, self.pin, cancelled, 'G')
        self.now += timedelta(minutes=30)
        self.claim()
        entries = journal.read(self.path)
        self.assertEqual([r['entry_id'] for r in host.claimed_schedules(entries, self.pin)], [self.schedule])
        self.assertEqual([r['entry_id'] for r in host.claimed_schedules(entries, self.pin)], [self.schedule])

    def test_replay_refuses_claim_after_cancel_or_unknown_schedule(self):
        self.cancel()
        entries = journal.read(self.path)
        claim = {'source_project_id': 'synthetic', 'action': host.CLAIM, 'target_id': self.schedule}
        with self.assertRaisesRegex(journal.JournalError, 'schedule_transition_invalid'):
            host.claimed_schedules(entries + [claim], self.pin)
        claim['target_id'] = 'unknown'
        with self.assertRaisesRegex(journal.JournalError, 'schedule_transition_invalid'):
            host.claimed_schedules(entries + [claim], self.pin)

    def test_replay_refuses_early_or_non_timer_claim(self):
        entries = journal.read(self.path)
        claim = {'source_project_id': 'synthetic', 'action': host.CLAIM, 'target_id': self.schedule,
                 'actor': 'due-sender', 'route': 'timer', 'value': '2026-12-10T00:29:59Z'}
        with self.assertRaisesRegex(journal.JournalError, 'schedule_claim_invalid'):
            host.claimed_schedules(entries + [claim], self.pin)
        claim['value'] = '2026-12-10T00:30:00Z'
        claim['actor'] = 'other'
        with self.assertRaisesRegex(journal.JournalError, 'schedule_claim_invalid'):
            host.claimed_schedules(entries + [claim], self.pin)
        claim['actor'] = 'due-sender'
        claim['route'] = '/review'
        with self.assertRaisesRegex(journal.JournalError, 'schedule_claim_invalid'):
            host.claimed_schedules(entries + [claim], self.pin)


if __name__ == '__main__':
    unittest.main()
