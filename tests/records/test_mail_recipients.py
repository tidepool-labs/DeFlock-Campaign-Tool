"""Strict recipient roles in synthetic rendered bytes; no transport or project state."""
import unittest

from campaign_tool.records import mail_send

FIRST = "desk@office.invalid"
SECOND = "clerk@office.invalid"
OTHER = "third@other.invalid"


def message(*headers):
    return ("\r\n".join((*headers, "Subject: Synthetic", "", "Synthetic body", ""))).encode("ascii")


class RenderedAudienceTests(unittest.TestCase):
    def test_missing_extra_duplicate_or_invalid_to_is_refused(self):
        cases = {
            "absent": (),
            "empty": ("To:",),
            "extra": (f"To: {FIRST}, {OTHER}",),
            "duplicated address": (f"To: {FIRST}, {FIRST}",),
            "duplicate header": (f"To: {FIRST}", f"tO: {FIRST}"),
            "malformed address": (f"To: {FIRST}, bad@",),
            "invalid mailbox": ("To: not-a-mailbox",),
            "unexpected group": (f"To: List: {FIRST};",),
        }
        for name, headers in cases.items():
            with self.subTest(name=name), self.assertRaisesRegex(mail_send.No, "^changed$"):
                mail_send._checked_audience(message(*headers), [FIRST])

    def test_same_addresses_in_different_roles_are_refused(self):
        with self.assertRaisesRegex(mail_send.No, "^changed$"):
            mail_send._checked_audience(message(f"To: {FIRST}", f"cC: {SECOND}"), [FIRST, SECOND])

    def test_even_an_empty_or_concealed_recipient_header_is_refused(self):
        for header in ("Cc:", f"Cc: {OTHER}", "bCc:", f"Bcc: {OTHER}", f"Bcc : {OTHER}", f"Resent-Bcc: {OTHER}"):
            with self.subTest(header=header), self.assertRaisesRegex(mail_send.No, "^changed$"):
                mail_send._checked_audience(message(f"To: {FIRST}", header), [FIRST])

    def test_matching_folded_to_list_preserves_rendered_order(self):
        _, addresses = mail_send._checked_audience(message(f"To: {FIRST},", f" {SECOND}"), [FIRST, SECOND])
        self.assertEqual(addresses, [FIRST, SECOND])


if __name__ == "__main__":
    unittest.main()
