"""FA55: portal url_parts refuses URL strings that are not strict UTF-8.

A lone surrogate code point survives urlsplit and the other character checks, and hashing the URL would then raise
UnicodeEncodeError. Every input here is synthetic. No network, mailbox, model, credential or live record.
"""
import json
import unittest
from unittest import mock

from campaign_tool.records.portal import policy
from campaign_tool.records.portal.policy import PortalError, strict_json, url_parts

HOST = "archive.example.invalid"
BASE = "https://" + HOST
HIGH = "\ud83d"   # lone high surrogate
LOW = "\ude00"    # lone low surrogate
ASTRAL = "\U0001f600"
COLLECTION = BASE + "/WebLink/Browse.aspx?id=F1"

MALFORMED = {
    "high_in_path": BASE + "/documents/A" + HIGH,
    "low_in_path": BASE + "/documents/" + LOW + "B",
    "high_in_query": BASE + "/documents/A?page=" + HIGH,
    "low_in_query": COLLECTION + "&q=" + LOW,
    "reversed_pair_in_path": BASE + "/documents/x" + LOW + HIGH,
    "high_in_signed_query": BASE + "/documents/A/download?X-Amz-Date=20260102&sig=" + HIGH,
}
VALID = {
    "accented_path": BASE + "/documents/caf\u00e9",
    "accented_query": COLLECTION + "&q=\u00fcber",
    "astral_path": BASE + "/documents/x" + ASTRAL,
    "astral_query": COLLECTION + "&q=" + ASTRAL,
    "percent_path": BASE + "/documents/caf%C3%A9",
    "percent_query": BASE + "/documents/A?name=caf%C3%A9&raw=%FF&slash=%2F",
    "signed_query": BASE + "/documents/A/download?X-Amz-Date=20260102&sig=fixture-only&b=2&a=1",
}


class InvalidUrlAssertions:
    def assert_invalid_url(self, exc, url):
        self.assertIs(type(exc), PortalError)
        self.assertEqual(exc.args, ("invalid_url",))
        self.assertIsNone(exc.__cause__)
        self.assertTrue(exc.__context__ is None or exc.__suppress_context__)
        for text in (str(exc), repr(exc)):
            self.assertNotIn(url, text)
            self.assertNotIn(HOST, text)
            self.assertFalse(any(0xD800 <= ord(c) <= 0xDFFF for c in text))


class A1PositiveTests(unittest.TestCase):
    def test_a1_valid_unicode_percent_and_signed_urls_preserved_exactly(self):
        for name, url in VALID.items():
            with self.subTest(name):
                parts = url_parts(url)
                self.assertEqual(parts.hostname, HOST)
                self.assertEqual(parts.geturl(), url)

    def test_a1_signed_query_spelling_and_order_unchanged(self):
        url = VALID["signed_query"]
        self.assertEqual(url_parts(url).query, "X-Amz-Date=20260102&sig=fixture-only&b=2&a=1")
        self.assertEqual(url_parts(VALID["percent_query"]).query, "name=caf%C3%A9&raw=%FF&slash=%2F")
        self.assertEqual(url_parts(VALID["percent_path"]).path, "/documents/caf%C3%A9")

    def test_a1_json_surrogate_pair_escape_decodes_to_astral_and_is_accepted(self):
        url = BASE + "/documents/x" + ASTRAL + "?q=" + ASTRAL
        raw = json.dumps({"url": url})
        self.assertIn("\\ud83d\\ude00", raw)  # ASCII JSON escape of a valid pair
        decoded = strict_json(raw)["url"]
        self.assertEqual(decoded, url)
        self.assertFalse(any(0xD800 <= ord(c) <= 0xDFFF for c in decoded))
        self.assertEqual(url_parts(decoded).geturl(), url)


class A2MalformedTests(InvalidUrlAssertions, unittest.TestCase):
    def test_a2_lone_surrogates_refused_at_url_parts(self):
        for name, url in MALFORMED.items():
            with self.subTest(name):
                with self.assertRaises(PortalError) as caught:
                    url_parts(url)
                self.assert_invalid_url(caught.exception, url)

    def test_a2_lone_surrogate_json_escape_refused(self):
        for escape in ("\\ud83d", "\\ude00"):
            with self.subTest(escape):
                raw = '{"url": "' + BASE + '/documents/A?q=' + escape + '"}'
                decoded = strict_json(raw)["url"]  # JSON itself admits lone escapes
                with self.assertRaises(PortalError) as caught:
                    url_parts(decoded)
                self.assert_invalid_url(caught.exception, decoded)

    def test_a2_surrogate_in_host_is_invalid_url(self):
        url = "https://archive" + HIGH + ".example.invalid/documents/A"
        with self.assertRaises(PortalError) as caught:
            url_parts(url)
        self.assert_invalid_url(caught.exception, url)

    def test_a2_refusal_precedes_url_splitting(self):
        refuse = mock.Mock(side_effect=AssertionError("parsed after refusal point"))
        with mock.patch.object(policy, "urlsplit", refuse):
            for name, url in MALFORMED.items():
                with self.subTest(name):
                    with self.assertRaises(PortalError) as caught:
                        url_parts(url)
                    self.assert_invalid_url(caught.exception, url)
        refuse.assert_not_called()


class A2PreservationTests(unittest.TestCase):
    CASES = (
        (123, "invalid_url"),
        (b"https://archive.example.invalid/documents/A", "invalid_url"),
        ("http://archive.example.invalid/documents/A", "invalid_url"),
        ("https://user@archive.example.invalid/documents/A", "invalid_url"),
        ("https://archive.example.invalid:8443/documents/A", "invalid_url"),
        ("https://archive.example.invalid/documents/A#frag", "invalid_url"),
        ("https://archive.example.invalid/documents/../A", "invalid_url"),
        ("https://archive.example.invalid/documents/%2e%2e/A", "invalid_url"),
        ("https://archive.example.invalid/documents/%25A", "invalid_url"),
        ("https://archive.example.invalid/documents/%5CA", "invalid_url"),
        ("https://archive.example.invalid/documents/A B", "invalid_url"),
        ("https://archive.example.invalid/documents/A\x7f", "invalid_url"),
        ("https://archive.example.invalid/" + "a" * 16384, "invalid_url"),
        ("https://archive_example.invalid/documents/A", "invalid_host"),
        ("https://localhost/documents/A", "invalid_host"),
        ("https://archive..example.invalid/documents/A", "invalid_host"),
        ("https://caf\u00e9.example.invalid/documents/A", "invalid_host"),
    )

    def test_a2_existing_negatives_keep_their_codes(self):
        for url, code in self.CASES:
            with self.subTest(repr(url)[:60]):
                with self.assertRaises(PortalError) as caught:
                    url_parts(url)
                self.assertEqual(caught.exception.args, (code,))

    def test_a2_ascii_baseline_and_port_443_still_accepted(self):
        parts = url_parts("https://ARCHIVE.example.invalid:443/documents/A?x=1")
        self.assertEqual((parts.hostname, parts.port, parts.path, parts.query), (HOST, 443, "/documents/A", "x=1"))
        self.assertEqual(url_parts(BASE).hostname, HOST)


if __name__ == "__main__":
    unittest.main()
