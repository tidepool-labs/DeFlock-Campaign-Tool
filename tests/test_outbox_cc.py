"""Synthetic Cc transport and approval-payload compatibility; no network or keys."""
import json
import smtplib
import unittest

from campaign_tool import outbox


class FakeSMTP:
    def __init__(self):
        self.messages = []
        self.envelopes = []
        self.local_hostname = 'localhost'

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def ehlo(self):
        pass

    def send_message(self, message):
        self.messages.append(message)
        return smtplib.SMTP.send_message(self, message)  # type: ignore[arg-type]

    def ehlo_or_helo_if_needed(self):
        pass

    def has_extn(self, _name):
        return False

    def sendmail(self, from_addr, to_addrs, msg, mail_options=(), rcpt_options=()):
        self.envelopes.append((from_addr, to_addrs))
        return {}


class CcTests(unittest.TestCase):
    def draft(self, **kwargs):
        return outbox.RequestDraft("r", "a", 1, "email", "subject", "body",
                                   "to@example.invalid", from_addr="from@example.invalid", **kwargs)

    def test_empty_cc_does_not_change_legacy_bytes(self):
        draft = self.draft()
        fields = dict(draft.__dict__)
        del fields["cc"]
        del fields["intent_id"]
        self.assertEqual(draft.to_json(), json.dumps(fields, sort_keys=True))
        self.assertEqual(outbox.RequestDraft.from_json(draft.to_json()).cc, ())
        self.assertNotIn("Cc:", outbox.preview(draft.to_json()))

    def test_cc_is_signed_and_in_smtp_message(self):
        draft = self.draft(cc=("cc1@example.invalid", "cc2@example.invalid"))
        self.assertEqual(outbox.RequestDraft.from_json(draft.to_json()).cc, draft.cc)
        self.assertIn("Cc: cc1@example.invalid, cc2@example.invalid", outbox.preview(draft.to_json()))
        smtp = FakeSMTP()
        settings = outbox.SmtpSettings("unused", starttls=False)
        outbox.send_email(draft, settings, lambda: smtp)
        self.assertEqual(str(smtp.messages[0]["To"]), "to@example.invalid")
        self.assertEqual(str(smtp.messages[0]["Cc"]), "cc1@example.invalid, cc2@example.invalid")
        self.assertEqual(smtp.envelopes, [("from@example.invalid", ["to@example.invalid", "cc1@example.invalid",
                                                                    "cc2@example.invalid"])])

    def test_cc_changes_approval_payload(self):
        without = self.draft()
        with_cc = self.draft(cc=("cc1@example.invalid",))
        self.assertNotEqual(without.to_json(), with_cc.to_json())
        self.assertNotEqual(outbox.preview(without.to_json()), outbox.preview(with_cc.to_json()))

    def test_multiple_to_and_cc_reach_exact_smtp_envelope(self):
        draft = self.draft(cc=("cc@example.invalid",))
        draft.to = "one@example.invalid, two@example.invalid"
        smtp = FakeSMTP()
        outbox.send_email(draft, outbox.SmtpSettings("unused", starttls=False), lambda: smtp)
        self.assertEqual(smtp.envelopes, [("from@example.invalid", ["one@example.invalid", "two@example.invalid",
                                                                    "cc@example.invalid"])])


if __name__ == "__main__":
    unittest.main()
