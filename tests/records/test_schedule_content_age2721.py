"""The click binds every displayed content field, without sender configuration."""
from unittest import TestCase
from email import policy
from email.parser import BytesParser
from datetime import datetime, timezone

from campaign_tool.records import mail_drafts, schedule_content


class ContentDigestTests(TestCase):
    def setUp(self):
        self.fields = ['draft-1', 4, ('to@example.invalid',), ('cc@example.invalid',),
                       'Synthetic subject', 'Edited body\n']

    def test_each_field_changes_digest(self):
        original = schedule_content.digest(*self.fields)
        alternatives = ['draft-2', 5, ('other@example.invalid',), (), 'Other subject', 'Edited body']
        for index, alternative in enumerate(alternatives):
            fields = self.fields.copy()
            fields[index] = alternative
            with self.subTest(index=index):
                self.assertNotEqual(original, schedule_content.digest(*fields))
        self.assertEqual(original, schedule_content.digest(*self.fields))

    def test_to_and_cc_are_distinct_ordered_fields(self):
        first = schedule_content.digest('x', 0, ('a@example.invalid',), ('b@example.invalid',), 's', 'b')
        second = schedule_content.digest('x', 0, ('b@example.invalid',), ('a@example.invalid',), 's', 'b')
        self.assertNotEqual(first, second)

    def test_displayed_headers_bind_the_placed_address_lists(self):
        to, cc = schedule_content.displayed_recipients('A <a@example.invalid>, b@example.invalid',
                                                        'c@example.invalid')
        self.assertEqual(to, ('a@example.invalid', 'b@example.invalid'))
        self.assertEqual(cc, ('c@example.invalid',))
        for bad_to, bad_cc in (('', ''), ('a@example.invalid\nBcc: x@example.invalid', ''),
                               ('a@example.invalid', 'a@example.invalid'),
                               ('a@example.invalid,', ''), ('undisclosed:;', '')):
            with self.subTest(to=bad_to, cc=bad_cc), self.assertRaises(ValueError):
                schedule_content.displayed_recipients(bad_to, bad_cc)

    def test_missing_or_ambiguous_values_refuse(self):
        for index, value in ((0, ''), (1, True), (1, -1), (2, ()), (2, 'a@example.invalid'),
                             (3, None), (4, ''), (5, ''), (2, ('bad address',))):
            fields = self.fields.copy()
            fields[index] = value
            with self.subTest(index=index, value=value), self.assertRaises(ValueError):
                schedule_content.digest(*fields)

    def test_duplicate_recipients_cannot_be_bound_at_click(self):
        for to, cc in ((('to@example.invalid', 'TO@example.invalid'), ()),
                       (('to@example.invalid',), ('TO@example.invalid',))):
            with self.subTest(to=to, cc=cc), self.assertRaisesRegex(ValueError, 'recipient_invalid'):
                schedule_content.digest('draft', 1, to, cc, 'subject', 'body')

    def test_placed_copy_matches_exact_edited_content(self):
        row = {'id': 'a' * 64, 'revision': 6, 'kind': 'correspondence-draft',
               'request_id': 'synthetic', 'body': 'Edited body', 'evidence': {'envelope': {
                   'to': 'to@example.invalid', 'cc': ['cc@example.invalid'],
                   'subject': 'Synthetic subject', 'thread_item_id': None,
                   'recipient_basis': {'source_type': 'custodian', 'source_id': 'synthetic',
                                       'locator': 'synthetic', 'checked': True}}}}
        raw = mail_drafts.build_message(row, None, 'sender@example.invalid',
                                       now=datetime(2026, 12, 10, tzinfo=timezone.utc))
        message = BytesParser(policy=policy.default).parsebytes(raw)
        expected = schedule_content.digest(row['id'], 4, ('to@example.invalid',),
                                           ('cc@example.invalid',), 'Synthetic subject', row['body'])
        schedule_content.verify_message(message, row['id'], 4, row['body'], expected,
                                        {'to@example.invalid', 'cc@example.invalid'})
        with self.assertRaisesRegex(ValueError, 'changed_since_approval'):
            schedule_content.verify_message(message, row['id'], 4, 'Different body', expected,
                                            {'to@example.invalid', 'cc@example.invalid'})
        with self.assertRaisesRegex(ValueError, 'recipient_unknown'):
            schedule_content.verify_message(message, row['id'], 4, row['body'], expected,
                                            {'to@example.invalid'})
        message.replace_header('Subject', 'Changed subject')
        with self.assertRaisesRegex(ValueError, 'changed_since_approval'):
            schedule_content.verify_message(message, row['id'], 4, row['body'], expected,
                                            {'to@example.invalid', 'cc@example.invalid'})
        message.replace_header('Subject', 'Synthetic subject')
        message.set_content('Altered in Drafts')
        with self.assertRaisesRegex(ValueError, 'changed_since_approval'):
            schedule_content.verify_message(message, row['id'], 4, row['body'], expected,
                                            {'to@example.invalid', 'cc@example.invalid'})
