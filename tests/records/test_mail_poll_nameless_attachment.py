"""Offline MIME classification at the intake receipt boundary."""
import unittest
from email.message import EmailMessage

from campaign_tool.records.mail_poll import classify


NOTICE_BODY = "Your records are ready: https://portal.example/documents/1"


class NamelessAttachmentTests(unittest.TestCase):
    def test_unnamed_explicit_attachment_prevents_notice(self):
        # Counting only named parts drops this received file from the receipt.
        message = EmailMessage()
        message.set_content(NOTICE_BODY)
        message.add_attachment(b"Synthetic record", maintype="application", subtype="octet-stream")

        self.assertEqual(classify(message.as_bytes(), 7, 1)[1:], (False, 1, []))

    def test_unnamed_text_attachment_is_not_a_notice_body(self):
        # A link in an attached document is not a link in the message body.
        raw = b"Content-Disposition: attachment\nContent-Type: text/plain\n\n" + NOTICE_BODY.encode("ascii")

        self.assertEqual(classify(raw, 7, 1)[1:], (False, 1, []))

    def test_attached_message_does_not_supply_notice_text(self):
        # message/rfc822 is multipart to the email parser even without a filename.
        attached = EmailMessage()
        attached.set_content(NOTICE_BODY)
        envelope = EmailMessage()
        envelope.set_content("See attached correspondence.")
        envelope.add_attachment(attached)

        self.assertEqual(classify(envelope.as_bytes(), 7, 1)[1:], (False, 1, []))

    def test_attached_message_counts_once_without_hiding_unsafe_name(self):
        # An enclosed leaf is not a second outer attachment, but keeps the unsafe-name guard.
        attached = EmailMessage()
        attached.set_content(NOTICE_BODY)
        attached.add_attachment("Synthetic record", filename="folder/record.txt")
        attached.add_attachment("Another enclosed record", filename="inner.txt")
        envelope = EmailMessage()
        envelope.set_content("See attached correspondence.")
        envelope.add_attachment(attached)
        envelope.add_attachment("Second synthetic record", filename="other/report.txt")

        self.assertEqual(
            classify(envelope.as_bytes(), 7, 1)[1:],
            (False, 2, [{"part": 5, "reason": "attachment_name_unsafe"},
                        {"part": 7, "reason": "attachment_name_unsafe"}]),
        )

    def test_link_only_still_counts_as_notice(self):
        # Keep the notice path for the same body when there is no received file.
        message = EmailMessage()
        message.set_content(NOTICE_BODY)

        self.assertEqual(classify(message.as_bytes(), 7, 1)[1:], (True, 0, []))

    def test_multipart_alternative_remains_body(self):
        message = EmailMessage()
        message.set_content("See the HTML version for the portal link.")
        message.add_alternative(f"<p>{NOTICE_BODY}</p>", subtype="html")

        self.assertEqual(classify(message.as_bytes(), 7, 1)[1:], (True, 0, []))

    def test_named_unsafe_attachment_keeps_walk_index_and_reason(self):
        # Preserve the whole-message hold input for an unsafe name, including the part index.
        message = EmailMessage()
        message.set_content(NOTICE_BODY)
        message.add_attachment("Synthetic record", filename="folder/record.txt")

        self.assertEqual(
            classify(message.as_bytes(), 7, 1)[1:],
            (False, 1, [{"part": 2, "reason": "attachment_name_unsafe"}]),
        )
