"""RF1420-1: a decoder integer-conversion refusal in content/body-schedules.json is a fixed domain refusal.

Synthetic campaigns only, no network. Run from the repository root:
python3 -B -m unittest tests.test_body_schedule_numeric_decode -q
"""
import json
import os
import sys
import unittest
from unittest import mock

from campaign_tool import body_schedules
from campaign_tool.body_schedules import read_body_schedules
from campaign_tool.content import MAX_JSON_BYTES, ContentError
from tests.test_body_schedules import TODAY, Base, document, row, snapshot

REFUSAL = "body-schedules.json: JSON number could not be decoded"
ENVELOPE = b'{"schema_version":1,"schedules":'
HUGE = b"9" * 10_000  # built as bytes: no huge int-to-str conversion in setup
GOOD = json.dumps(row()).encode()

PAYLOADS = {
    "whole document": HUGE,
    "negative whole document": b"-" + HUGE,
    "schedules member": ENVELOPE + HUGE + b"}",
    "later value after healthy row": ENVELOPE + b"[" + GOOD + b"," + HUGE + b"]}",
    "negative later value": ENVELOPE + b"[" + GOOD + b",-" + HUGE + b"]}",
}
# a row whose ordinals array holds the over-limit token
PAYLOADS["row ordinal"] = (ENVELOPE + b'[{"body":"Synthetic Council","weekday":"tuesday","ordinals":[' + HUGE
                           + b'],"local_start_time":"18:30","time_zone":"America/Los_Angeles",'
                           b'"source_url":"https://example.invalid/calendar","checked_on":"2026-10-01"}]}')


def open_fds():
    return sorted(os.listdir("/proc/self/fd"))


def limit_active():
    return 0 < sys.get_int_max_str_digits() < len(HUGE)


class NumericBase(Base):
    def bad(self, payload=None):
        payload = HUGE if payload is None else payload
        self.assertLess(len(payload), MAX_JSON_BYTES)
        self.path.write_bytes(payload)

    def repair(self, value=None):
        self.write(document() if value is None else value)

@unittest.skipUnless(limit_active(), "runtime integer conversion limit is not active in this interpreter")
class ReaderTests(NumericBase):
    def test_real_numeric_conversion_refusal_is_fixed_content_error(self):
        for name, payload in PAYLOADS.items():
            with self.subTest(name):
                self.bad(payload)
                before, fds = snapshot(self.root), open_fds()
                with self.assertRaises(ContentError) as caught:
                    read_body_schedules(self.root, today=TODAY)
                self.assertEqual(str(caught.exception), REFUSAL)
                self.assertIsNone(caught.exception.__cause__)
                self.assertTrue(caught.exception.__suppress_context__)
                self.assertNotIn("9999", str(caught.exception))
                self.assertNotIn("limit", str(caught.exception))
                self.assertEqual(open_fds(), fds)
                self.assertEqual(snapshot(self.root), before)

    def test_permitted_integers_still_reach_schema_validation(self):
        self.bad(ENVELOPE + b"[" + GOOD + b",12345]}")
        with self.assertRaises(ContentError) as caught:
            read_body_schedules(self.root, today=TODAY)
        self.assertNotEqual(str(caught.exception), REFUSAL)
        self.repair(document(row()))
        self.assertEqual(len(read_body_schedules(self.root, today=TODAY)), 1)

class ScopeTests(NumericBase):
    def test_decode_exception_order_and_scope_remain_narrow(self):
        self.repair()
        with mock.patch.object(body_schedules.json, "loads", side_effect=ValueError("interpreter wording")):
            with self.assertRaises(ContentError) as caught:
                read_body_schedules(self.root, today=TODAY)
        self.assertEqual(str(caught.exception), REFUSAL)
        self.assertNotIn("interpreter", str(caught.exception))
        for error in (MemoryError("sentinel"), RuntimeError("sentinel")):
            with mock.patch.object(body_schedules.json, "loads", side_effect=error):
                with self.assertRaises(type(error)) as caught:
                    read_body_schedules(self.root, today=TODAY)
                self.assertIs(caught.exception, error)
        with mock.patch.object(body_schedules.json, "loads", side_effect=RecursionError("x")):
            with self.assertRaisesRegex(ContentError, "JSON nesting is too deep"):
                read_body_schedules(self.root, today=TODAY)
        self.path.write_bytes(b"\xff\xfe")
        with self.assertRaisesRegex(ContentError, "not valid UTF-8 JSON"):
            read_body_schedules(self.root, today=TODAY)
        self.write("{")
        with self.assertRaisesRegex(ContentError, "not valid UTF-8 JSON"):
            read_body_schedules(self.root, today=TODAY)
        # a ValueError raised after decoding (row validation) is not mislabeled as a JSON number failure
        self.repair(document(row()))
        with mock.patch.object(body_schedules, "load_body_schedules", side_effect=ValueError("later")):
            with self.assertRaises(ValueError) as caught:
                read_body_schedules(self.root, today=TODAY)
        self.assertNotIsInstance(caught.exception, ContentError)

    def test_limits_and_healthy_contracts_are_unchanged(self):
        self.path.unlink(missing_ok=True)
        self.assertEqual(read_body_schedules(self.root, today=TODAY), [])
        self.repair(document(row(body="Zeta Council"), row(body="Älpha Council")))
        self.assertEqual([r["body"] for r in read_body_schedules(self.root, today=TODAY)],
                         ["Zeta Council", "Älpha Council"])
        self.path.write_bytes(b" " * (MAX_JSON_BYTES + 1))
        with mock.patch.object(body_schedules.json, "loads", side_effect=AssertionError("parsed")):
            with self.assertRaisesRegex(ContentError, "file too large"):
                read_body_schedules(self.root, today=TODAY)

if __name__ == "__main__":
    unittest.main()
