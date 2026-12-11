"""Prospective edited mail is exactly the later deterministic Drafts build."""
from datetime import datetime, timedelta, timezone
from unittest import TestCase, mock

from campaign_tool.records import mail_drafts, schedule_preview


class ProspectivePreviewTests(TestCase):
    def setUp(self):
        self.row = {'id': 'a' * 64, 'status': 'pending', 'revision': 4, 'kind': 'reply-extension',
                    'request_id': 'synthetic-request', 'body': 'Old draft', 'evidence': {}}
        self.thread = {'reply_to': 'agency@example.invalid', 'subject': 'Record request',
                       'message_id': '<parent@example.invalid>', 'references': []}
        self.sender = 'organizer@example.invalid'
        self.now = datetime(2026, 12, 10, 12, 0, 0, 123456, tzinfo=timezone.utc)

    def preview(self, body='Edited draft', thread=None, sender=None):
        return schedule_preview.prospective(self.row, self.thread if thread is None else thread,
                                            self.sender if sender is None else sender, body, self.now,
                                            known_addresses={'agency@example.invalid'})

    def test_edited_message_matches_exact_postapproval_build(self):
        preview = self.preview()
        final = {**self.row, 'body': 'Edited draft', 'status': 'approved', 'revision': 6,
                 'updated_at': '2026-12-10T12:00:00Z'}
        raw = mail_drafts.build_message(final, self.thread, self.sender,
                                        now=mail_drafts._stable_date(final, self.now + timedelta(hours=1)))
        self.assertEqual(preview['fingerprint'], mail_drafts.fingerprint(raw))
        self.assertEqual(preview['to'], ('agency@example.invalid',))
        self.assertEqual(preview['cc'], ())
        self.assertEqual((preview['revision'], preview['date']), (6, final['updated_at']))

    def test_body_sender_and_thread_are_bound(self):
        original = self.preview()
        self.assertNotEqual(original['fingerprint'], self.preview(body='Different')['fingerprint'])
        self.assertNotEqual(original['fingerprint'], self.preview(sender='other@example.invalid')['fingerprint'])
        changed = {**self.thread, 'reply_to': 'other@example.invalid'}
        other = schedule_preview.prospective(self.row, changed, self.sender, 'Edited draft', self.now,
                                              known_addresses={'other@example.invalid'})
        self.assertNotEqual(original['recipients_sha256'], other['recipients_sha256'])

    def test_unknown_recipient_is_refused_against_independent_allowlist(self):
        changed = {**self.thread, 'reply_to': 'unknown@example.invalid'}
        with self.assertRaisesRegex(schedule_preview.PreviewError, '^recipient_unknown$'):
            self.preview(thread=changed)

    def test_imported_multi_to_uses_actual_placement_headers_and_checks_each_recipient(self):
        row = {**self.row, 'kind': 'correspondence-draft', 'evidence': {'envelope': {
            'to': ['agency@example.invalid', 'second@example.invalid'],
            'subject': 'Synthetic request', 'thread_item_id': None,
            'recipient_basis': {'source_type': 'custodian', 'source_id': 'synthetic',
                                'locator': 'synthetic', 'checked': True}}}}
        with self.assertRaisesRegex(schedule_preview.PreviewError, '^recipient_unknown$'):
            schedule_preview.prospective(row, None, self.sender, 'Edited draft', self.now,
                                         known_addresses={'agency@example.invalid'})
        preview = schedule_preview.prospective(row, None, self.sender, 'Edited draft', self.now,
                                               known_addresses={'agency@example.invalid', 'second@example.invalid'})
        final = {**row, 'body': 'Edited draft', 'status': 'approved', 'revision': 6,
                 'updated_at': '2026-12-10T12:00:00Z'}
        raw = mail_drafts.build_message(final, None, self.sender, now=mail_drafts._stable_date(final, self.now))
        self.assertEqual(preview['to'], ('agency@example.invalid', 'second@example.invalid'))
        self.assertEqual(preview['fingerprint'], mail_drafts.fingerprint(raw))

    def test_imported_cc_is_placed_and_bound_to_independent_recipient_check(self):
        row = {**self.row, 'kind': 'correspondence-draft', 'evidence': {'envelope': {
            'to': 'agency@example.invalid', 'cc': ['copy@example.invalid'],
            'subject': 'Synthetic request', 'thread_item_id': None,
            'recipient_basis': {'source_type': 'custodian', 'source_id': 'synthetic',
                                'locator': 'synthetic', 'checked': True}}}}
        with self.assertRaisesRegex(schedule_preview.PreviewError, '^recipient_unknown$'):
            schedule_preview.prospective(row, None, self.sender, 'Edited draft', self.now,
                                         known_addresses={'agency@example.invalid'})
        preview = schedule_preview.prospective(row, None, self.sender, 'Edited draft', self.now,
                                               known_addresses={'agency@example.invalid', 'copy@example.invalid'})
        final = {**row, 'body': 'Edited draft', 'status': 'approved', 'revision': 6,
                 'updated_at': '2026-12-10T12:00:00Z'}
        raw = mail_drafts.build_message(final, None, self.sender, now=mail_drafts._stable_date(final, self.now))
        self.assertEqual(preview['cc'], ('copy@example.invalid',))
        self.assertEqual(preview['fingerprint'], mail_drafts.fingerprint(raw))

    def test_imported_cc_rejects_duplicates_and_threaded_claims(self):
        row = {**self.row, 'kind': 'correspondence-draft', 'evidence': {'envelope': {
            'to': 'agency@example.invalid', 'cc': ['AGENCY@example.invalid'],
            'subject': 'Synthetic request', 'thread_item_id': None,
            'recipient_basis': {'source_type': 'custodian', 'source_id': 'synthetic',
                                'locator': 'synthetic', 'checked': True}}}}
        with self.assertRaises(mail_drafts.MailDraftError):
            mail_drafts.build_message(row, None, self.sender, now=self.now)
        row['evidence']['envelope'].update(cc=['copy@example.invalid'], thread_item_id='b' * 64)
        with self.assertRaises(mail_drafts.MailDraftError):
            mail_drafts.build_message(row, self.thread, self.sender, now=self.now)

    def test_draft_residue_is_refused_before_a_schedule_is_created(self):
        for body in ('Letter\n[EDIT ME: name]', '# Draft (synthetic)\nLetter', 'Letter\nBEFORE SENDING'):
            with self.subTest(body=body), self.assertRaisesRegex(
                    schedule_preview.PreviewError, '^body_has_draft_residue$'):
                self.preview(body=body)

    def test_no_implicit_allowlist(self):
        with self.assertRaises(TypeError):
            schedule_preview.prospective(self.row, self.thread, self.sender, 'Edited draft', self.now)  # type: ignore[call-arg]

    def test_unknown_cc_is_refused_and_known_cc_is_bound(self):
        raw = (b'To: agency@example.invalid\r\nCc: copy@example.invalid\r\n'
               b'From: organizer@example.invalid\r\nSubject: synthetic\r\n\r\nEdited draft')
        with mock.patch.object(mail_drafts, 'build_message', return_value=raw):
            with self.assertRaisesRegex(schedule_preview.PreviewError, '^recipient_unknown$'):
                self.preview()
            preview = schedule_preview.prospective(self.row, self.thread, self.sender, 'Edited draft', self.now,
                                                    known_addresses={'agency@example.invalid', 'copy@example.invalid'})
        self.assertEqual(preview['cc'], ('copy@example.invalid',))
        self.assertEqual(preview['fingerprint'], mail_drafts.fingerprint(raw))

    def test_missing_or_unsafe_basis_refuses_without_io(self):
        with mock.patch.object(mail_drafts, 'load_config', side_effect=AssertionError('configuration read')):
            self.preview()
            for row, thread, sender, body, now in (
                    ({**self.row, 'status': 'approved'}, self.thread, self.sender, 'body', self.now),
                    (self.row, {}, self.sender, 'body', self.now),
                    (self.row, self.thread, '', 'body', self.now),
                    (self.row, self.thread, self.sender, '', self.now),
                    (self.row, self.thread, self.sender, 'body', self.now.replace(tzinfo=None))):
                with self.assertRaises(schedule_preview.PreviewError):
                    schedule_preview.prospective(row, thread, sender, body, now,
                                                  known_addresses={'agency@example.invalid'})
