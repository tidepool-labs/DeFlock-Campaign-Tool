"""RF1255-2: decoder recursion in content/body-schedules.json is a fixed refusal, never a crash.

Synthetic campaigns only, no network. Run from the repository root:
python3 -B -m unittest tests.test_body_schedule_json_depth -q
"""
import json
import os
import unittest
from unittest import mock

from campaign_tool import body_schedules
from campaign_tool.body_schedules import read_body_schedules
from campaign_tool.content import MAX_JSON_BYTES, ContentError
from tests.test_body_schedules import TODAY, Base, document, row, snapshot

DEPTH = 100_000
REFUSAL = "body-schedules.json: JSON nesting is too deep"
ENVELOPE = b'{"schema_version":1,"schedules":'


def deep_array():
    return ENVELOPE + b"[" * DEPTH + b"0" + b"]" * DEPTH + b"}"


def deep_object():
    return ENVELOPE + b'{"a":' * DEPTH + b"0" + b"}" * DEPTH + b"}"


def deep_after_valid_row():
    good = json.dumps(row()).encode()
    return ENVELOPE + b"[" + good + b"," + b"[" * DEPTH + b"0" + b"]" * DEPTH + b"]}"


def open_fds():
    return sorted(os.listdir("/proc/self/fd"))


class DepthBase(Base):
    def bad(self, payload=None):
        payload = deep_array() if payload is None else payload
        self.assertLess(len(payload), MAX_JSON_BYTES)
        self.path.write_bytes(payload)

    def repair(self, value=None):
        self.write(document() if value is None else value)


class DepthTests(DepthBase):
    def test_real_deep_array_and_object_are_fixed_content_refusals(self):
        for payload in (deep_array(), deep_object(), deep_after_valid_row()):
            with self.subTest(size=len(payload)):
                self.bad(payload)
                before, fds = snapshot(self.root), open_fds()
                mode = self.path.stat().st_mode
                with self.assertRaises(ContentError) as caught:
                    read_body_schedules(self.root, today=TODAY)
                self.assertNotIsInstance(caught.exception, RecursionError)
                self.assertEqual(str(caught.exception), REFUSAL)
                self.assertIsNone(caught.exception.__cause__)
                self.assertTrue(caught.exception.__suppress_context__)
                self.assertNotIn(str(self.root), str(caught.exception))
                self.assertEqual(open_fds(), fds)  # the reader's descriptor is closed
                self.assertEqual(snapshot(self.root), before)
                self.assertEqual(self.path.stat().st_mode, mode)

class PolicyTests(DepthBase):
    def test_only_decoder_recursion_is_reclassified(self):
        self.repair()
        with mock.patch.object(body_schedules.json, "loads", side_effect=RecursionError("raw detail")):
            with self.assertRaises(ContentError) as caught:
                read_body_schedules(self.root, today=TODAY)
        self.assertEqual(str(caught.exception), REFUSAL)
        self.assertNotIn("raw detail", str(caught.exception))
        for error in (MemoryError("sentinel"), RuntimeError("sentinel")):
            with mock.patch.object(body_schedules.json, "loads", side_effect=error):
                with self.assertRaises(type(error)) as caught:
                    read_body_schedules(self.root, today=TODAY)
                self.assertIs(caught.exception, error)
        self.path.write_bytes(b"\xff\xfe")
        with self.assertRaisesRegex(ContentError, "not valid UTF-8 JSON"):
            read_body_schedules(self.root, today=TODAY)
        self.write("{")
        with self.assertRaisesRegex(ContentError, "not valid UTF-8 JSON"):
            read_body_schedules(self.root, today=TODAY)
        self.write(document(row(weekday="funday")))
        with self.assertRaisesRegex(ContentError, r"schedules\[0\]\.weekday"):
            read_body_schedules(self.root, today=TODAY)

    def test_absent_empty_valid_and_byte_limit_contracts_remain(self):
        self.path.unlink(missing_ok=True)
        self.assertEqual(read_body_schedules(self.root, today=TODAY), [])
        self.assertFalse(self.path.exists())
        self.repair()
        self.assertEqual(read_body_schedules(self.root, today=TODAY), [])
        self.write(document(row(body="Zeta Council"), row(body="Älpha Council")))
        self.assertEqual([r["body"] for r in read_body_schedules(self.root, today=TODAY)],
                         ["Zeta Council", "Älpha Council"])
        self.path.write_bytes(b" " * (MAX_JSON_BYTES + 1))
        with mock.patch.object(body_schedules.json, "loads", side_effect=AssertionError("parsed")):
            with self.assertRaisesRegex(ContentError, "file too large"):
                read_body_schedules(self.root, today=TODAY)


if __name__ == "__main__":
    unittest.main()
