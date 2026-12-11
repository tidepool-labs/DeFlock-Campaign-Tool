"""Delayed-send recipient validation uses synthetic mailboxes only."""
import unittest
from email import policy
from email.parser import BytesParser

from campaign_tool.records import scheduled_recipients as recipients


def message(headers):
    return BytesParser(policy=policy.default).parsebytes((headers + '\r\n\r\nbody').encode())


class RecipientTests(unittest.TestCase):
    known = {'one@example.invalid', 'two@example.invalid', 'copy@example.invalid'}

    def test_all_to_and_cc_in_order(self):
        msg = message('To: One <one@example.invalid>, two@example.invalid\r\nCc: Copy <copy@example.invalid>')
        self.assertEqual(recipients.validate(msg, self.known, live=True),
                         (('one@example.invalid', 'two@example.invalid'), ('copy@example.invalid',)))

    def test_binding_distinguishes_order_and_to_from_cc(self):
        a, b = 'one@example.invalid', 'copy@example.invalid'
        self.assertNotEqual(recipients.binding((a,), (b,)), recipients.binding((a, b), ()))
        self.assertNotEqual(recipients.binding((a, b), ()), recipients.binding((b, a), ()))
        self.assertEqual(recipients.binding((a,), (b,)), recipients.binding([a], [b]))
        for to, cc in (((), ()), (('broken',), ()), ((a,), ('broken',))):
            with self.subTest(to=to, cc=cc), self.assertRaises(recipients.RecipientError):
                recipients.binding(to, cc)

    def test_unknown_cannot_be_confirmed(self):
        for headers in ('To: outsider@example.invalid',
                        'To: one@example.invalid\r\nCc: outsider@example.invalid'):
            with self.subTest(headers=headers), self.assertRaisesRegex(recipients.RecipientError, '^recipient_unknown$'):
                recipients.validate(message(headers), self.known, live=True)

    def test_malformed_known_addresses_are_refused_as_one_invalid_basis(self):
        msg = message('To: one@example.invalid')
        for known in (None, 'one@example.invalid', {'one@example.invalid': True},
                      ['one@example.invalid', None], ['one@example.invalid', 'bad address']):
            with self.subTest(known=known), self.assertRaisesRegex(recipients.RecipientError, '^recipient_invalid$'):
                recipients.validate(msg, known, live=True)

    def test_duplicate_recipient_is_refused_across_and_within_headers(self):
        for headers in ('To: one@example.invalid, ONE@example.invalid',
                        'To: one@example.invalid\r\nCc: ONE@example.invalid',
                        'To: one@example.invalid\r\nCc: copy@example.invalid, COPY@example.invalid'):
            with self.subTest(headers=headers), self.assertRaisesRegex(recipients.RecipientError, '^recipient_invalid$'):
                recipients.validate(message(headers), self.known, live=True)

    def test_missing_duplicate_bcc_malformed_and_group_refused(self):
        for headers in ('Subject: hello', 'To: one@example.invalid\r\nTo: two@example.invalid',
                        'To: one@example.invalid\r\nBcc: copy@example.invalid',
                        'To: broken', 'To: Group: one@example.invalid;',
                        'To: one@example.invalid\r\nCc: copy@example.invalid\r\nCc: two@example.invalid'):
            with self.subTest(headers=headers), self.assertRaises(recipients.RecipientError):
                recipients.validate(message(headers), self.known, live=True)

    def test_test_mode_checks_cc_too(self):
        msg = message('To: one@example.invalid\r\nCc: copy@example.invalid')
        with self.assertRaisesRegex(recipients.RecipientError, '^test_mode_recipient$'):
            recipients.validate(msg, self.known, live=False, test_recipient='one@example.invalid')
        self.assertEqual(recipients.validate(message('To: one@example.invalid'), self.known,
                                             live=False, test_recipient='one@example.invalid'),
                         (('one@example.invalid',), ()))

    def test_mode_is_explicit_and_missing_test_recipient_refused(self):
        msg = message('To: one@example.invalid')
        with self.assertRaises(TypeError):
            recipients.validate(msg, self.known)
        with self.assertRaisesRegex(recipients.RecipientError, '^test_recipient_missing$'):
            recipients.validate(msg, self.known, live=False)
        with self.assertRaisesRegex(recipients.RecipientError, '^recipient_invalid$'):
            recipients.validate(msg, self.known, live='true')


if __name__ == '__main__':
    unittest.main()
