"""GET /asks (the list of offices) in plain words: what may be missing is said, never a bare "Incomplete" (AGE-3184)."""
import unittest
from datetime import datetime, timedelta, timezone

from campaign_tool.records import console_page_asks as page
from tests.records.test_console_copy import banned_words


def office(name, asks=0, messages=0, gaps=()):
    return {"name": name, "asks": [{}] * asks, "messages": [{}] * messages, "subjects": [], "held": [],
            "gaps": list(gaps)}


class Handler:
    def __init__(self, data, path="/asks"):
        self.path, self.sent, self.failed = path, None, None
        self.options = {"source": type("Source", (), {"ask_history": staticmethod(lambda: data)})}

    def _send(self, code, body):
        self.sent = (code, body)

    def _fail(self, code):
        self.failed = code


def get(data):
    handler = Handler(data)
    assert page.serve(handler)
    code, body = handler.sent or (None, "")
    return code, body.split('<main', 1)[1]


class AskList(unittest.TestCase):
    def data(self, healthy=True, synced=None):
        return {"healthy": healthy, "synced": synced or datetime.now(timezone.utc).isoformat(), "agencies": {
            "a": office("Arroyo", 15, 13, ["Messages still to check for this office · 2"]),
            "b": office("Bay City", 2, 1),
            "c": office("Cedar", 0, 0, ["Some files still need to be checked."])}}

    def test_each_office_says_what_may_be_missing_in_words(self):
        # AGE-3184 live census 12-15: 17 of 21 lines ended " · Incomplete". Contract: an office with its own gaps
        # reads "Not fully checked yet"; one without reads only its counts; a fresh, finished mail check adds no line.
        # Fails if "Incomplete" comes back, a clean office is marked, or an office's own gap is dropped.
        code, body = get(self.data())
        self.assertEqual(code, 200)
        self.assertIn("<strong>Arroyo</strong><small>15 questions · 13 messages · Not fully checked yet</small>", body)
        self.assertIn("<strong>Bay City</strong><small>2 questions · 1 message</small>", body)
        self.assertIn("<strong>Cedar</strong><small>0 questions · 0 messages · Not fully checked yet</small>", body)
        self.assertNotIn("Incomplete", body)
        self.assertNotIn("The last mail check", body)
        self.assertEqual(banned_words(body), [])

    def test_a_stale_or_failed_mail_check_is_said_once_above_the_list(self):
        # Before: a stale check marked every office "Incomplete". Now one sentence above the list, and an office with
        # no gap of its own is not marked. Fails if the sentence repeats per office, or is missing for an old or
        # unfinished check.
        old = (datetime.now(timezone.utc) - timedelta(days=3)).isoformat()
        for data in (self.data(healthy=False), self.data(synced=old), self.data(synced="not a time")):
            with self.subTest(healthy=data["healthy"], synced=data["synced"]):
                body = get(data)[1]
                self.assertEqual(body.count("The last mail check did not finish or is too old, so any office below "
                                            "may be missing messages."), 1)
                self.assertLess(body.index("The last mail check"), body.index('<ul class="ask-list">'))
                self.assertIn("<strong>Bay City</strong><small>2 questions · 1 message</small>", body)
                self.assertNotIn("Incomplete", body)
                self.assertEqual(banned_words(body), [])


if __name__ == "__main__":
    unittest.main()
