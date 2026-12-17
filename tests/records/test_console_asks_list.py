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
        # AGE-3184 live census 12-15: 17 of 21 lines ended " · Incomplete", then " · Not fully checked yet". Contract:
        # offices with their own gaps are listed under one "N offices not fully checked yet" heading, the rest under
        # "N offices fully checked" (12-17; was "N other offices"), each group by name; a fresh, finished mail check
        # adds no line. Fails if "Incomplete"
        # comes back, the words repeat per office, a clean office is put under the heading, or an office's gap is
        # dropped. AGE-3184 census 12-16: the heading read "Not fully checked yet: 17", 17 of nothing named; the
        # count now comes first with its noun.
        code, body = get(self.data())
        self.assertEqual(code, 200)
        self.assertEqual(body.count("not fully checked yet"), 1)
        self.assertNotIn("Not fully checked yet:", body)
        listed = body.split("<h2>2 offices not fully checked yet</h2>", 1)[1]
        unchecked, others = listed.split("<h2>1 office fully checked</h2>")
        self.assertIn("<strong>Arroyo</strong><small>15 questions · 13 messages</small>", unchecked)
        self.assertIn("<strong>Cedar</strong><small>No questions or messages found</small>", unchecked)
        self.assertLess(unchecked.index("Arroyo"), unchecked.index("Cedar"))
        self.assertIn("<strong>Bay City</strong><small>2 questions · 1 message</small>", others)
        self.assertNotIn("Bay City", unchecked)
        self.assertNotIn("Incomplete", body)
        self.assertNotIn("The last mail check", body)
        self.assertEqual(banned_words(body), [])

    def test_with_every_office_checked_there_is_one_list_and_no_heading(self):
        data = self.data()
        for agency in data["agencies"].values():
            agency["gaps"] = []
        body = get(data)[1]
        self.assertNotIn("<h2>", body)
        self.assertNotIn("not fully checked yet", body)
        self.assertEqual(body.count('<ul class="ask-list">'), 1)
        self.assertEqual(body.count("<li>"), 3)
        for agency in data["agencies"].values():  # every office unchecked: one heading, no other offices
            agency["gaps"] = ["Some files still need to be checked."]
        body = get(data)[1]
        self.assertIn("<h2>3 offices not fully checked yet</h2>", body)
        self.assertNotIn("other office", body)
        data["agencies"]["b"]["gaps"] = data["agencies"]["c"]["gaps"] = []  # one of each: singular words
        body = get(data)[1]
        self.assertIn("<h2>1 office not fully checked yet</h2>", body)
        self.assertIn("<h2>2 offices fully checked</h2>", body)
        self.assertNotIn("other office", body)

    def test_an_office_line_never_says_zero(self):
        # AGE-3184 census 12-16: "California Highway Patrol 0 questions · 0 messages", "County Probation 0 questions ·
        # 2 messages". Contract: a count of zero is left out, the other count stays; with neither, "Nothing on record
        # yet". Fails if a zero comes back, a non-zero count is dropped, or the singular is lost.
        data = {"healthy": True, "synced": datetime.now(timezone.utc).isoformat(), "agencies": {
            "a": office("Asks only", 3, 0), "b": office("Both", 1, 1), "c": office("Messages only", 0, 2),
            "d": office("Neither", 0, 0)}}
        body = get(data)[1]
        for name, line in (("Asks only", "3 questions"), ("Both", "1 question · 1 message"),
                           ("Messages only", "2 messages"), ("Neither", "No questions or messages found")):
            with self.subTest(office=name):
                self.assertIn("<strong>%s</strong><small>%s</small>" % (name, line), body)
        self.assertNotRegex(body, r"\b0 (question|message)")
        self.assertEqual(banned_words(body), [])

    def test_no_questions_or_messages_never_claims_nothing_is_held(self):
        # #2497 RETURN: "Nothing on record yet" was shown for an office holding received files but no question or
        # message, and for an office whose files or messages are not fully checked. Contract: the line speaks only of
        # questions and messages, for both. Fails if any "nothing on record" wording comes back for either office.
        held = office("Holds files")
        held["held"] = [{"cite": "R1 p.1", "text": "Purchase order"}]
        data = {"healthy": True, "synced": datetime.now(timezone.utc).isoformat(), "agencies": {
            "h": held, "u": office("Not checked", 0, 0, ["Some messages could not be read."])}}
        body = get(data)[1]
        for name in ("Holds files", "Not checked"):
            with self.subTest(office=name):
                self.assertIn("<strong>%s</strong><small>No questions or messages found</small>" % name, body)
        self.assertNotIn("othing on record", body)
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
                # AGE-3184 census 12-17: "fully checked" only after a fresh, finished check; here the rest stay "other"
                self.assertIn("<h2>1 other office</h2>", body)
                self.assertNotIn("fully checked</h2>", body)
                self.assertNotIn("Incomplete", body)
                self.assertEqual(banned_words(body), [])


if __name__ == "__main__":
    unittest.main()
