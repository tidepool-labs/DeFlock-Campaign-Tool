"""Delayed-send context binds recipients to a fingerprint-verified fake Drafts copy."""
import unittest
from email import policy
from email.parser import BytesParser
from unittest.mock import patch

from campaign_tool.records import mail_drafts, mail_send


class ScheduledMailContextTests(unittest.TestCase):
    def setUp(self):
        self.raw = (b'To: one@example.invalid, two@example.invalid\r\n'
                    b'Cc: copy@example.invalid\r\nSubject: Synthetic\r\n\r\nbody')
        self.row = {'id': 'q1', 'kind': 'reply-extension', 'status': 'approved', 'revision': 2,
                    'body': 'Synthetic body', 'request_id': 'r1', 'agency_id': 'a1'}
        self.placement = {'queue_id': 'q1', 'revision': 2, 'state': 'placed', 'folder': 'Drafts',
                          'message_id': '<synthetic@example.invalid>',
                          'fingerprint': mail_drafts.fingerprint(self.raw)}
        self.config = {'imap_config': 'unused', 'agency_addresses': ['one@example.invalid', 'two@example.invalid',
                                                                    'copy@example.invalid'],
                       'live': True, 'test_recipient': ''}

    def context(self, raw=None, fingerprint=None):
        with patch.object(mail_send.approval_queue, 'load_queue', return_value=[self.row]), \
             patch.object(mail_send.mail_drafts, 'placements', return_value=[self.placement]), \
             patch.object(mail_send, '_fetch_draft', return_value=(self.raw if raw is None else raw, 'from@example.invalid')):
            return mail_send._context('unused', self.config, 'q1', page_fingerprint=fingerprint or self.placement['fingerprint'],
                                      form_to='', imap_factory=None, scheduled=True)

    def test_context_binds_full_known_to_and_cc(self):
        draft = self.context()['draft']
        self.assertEqual(draft.to, 'one@example.invalid, two@example.invalid')
        self.assertEqual(draft.cc, ('copy@example.invalid',))

    def test_legacy_signed_send_refuses_a_cc_it_would_otherwise_drop(self):
        for header in (b'Cc: copy@example.invalid', b'Bcc: hidden@example.invalid'):
            raw = b'To: one@example.invalid\r\n' + header + b'\r\nSubject: Synthetic\r\n\r\nbody'
            msg = BytesParser(policy=policy.default).parsebytes(raw)
            with self.subTest(header=header), self.assertRaisesRegex(mail_send.MailSendError, 'recipient_ambiguous'):
                mail_send._recipient(msg, {'threaded': True}, '', self.config['agency_addresses'])

    def test_changed_mailbox_copy_refused(self):
        with self.assertRaisesRegex(mail_send.MailSendError, 'draft_changed_in_mailbox'):
            self.context(raw=self.raw + b' changed')

    def test_unknown_cc_refused_without_typed_override(self):
        self.config['agency_addresses'].remove('copy@example.invalid')
        with self.assertRaisesRegex(mail_send.MailSendError, '^recipient_unknown$') as refusal:
            self.context()
        self.assertEqual(refusal.exception.address, 'copy@example.invalid')

    def test_test_mode_applies_to_every_recipient(self):
        self.config.update(live=False, test_recipient='one@example.invalid')
        with self.assertRaisesRegex(mail_send.MailSendError, 'test_mode_recipient'):
            self.context()


if __name__ == '__main__':
    unittest.main()
