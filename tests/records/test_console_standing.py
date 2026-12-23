"""Home 'Where each agency stands' on synthetic run outputs (two invented agencies).

AGE-3184 (G 12-12, plain words): counts first, then one folded line per agency that says where it stands and, when our
side acts, the next step. The believable bug: the old table's codes ("DATED", "INFERRED", "clock unknown (UNKNOWN)",
stage names, request ids, "roster not staged") back in view, or a past-due agency read as merely waiting.
"""
import json
import re
import tempfile
import unittest
from pathlib import Path

from campaign_tool.records import console_board as cb, console_home as home, console_standing as cs
from campaign_tool.records.outcomes import register as reg, timeline as tl
from tests.records.export_console import exported
from tests.records.test_console_board import RUN, TODAY, build, put
from tests.records.test_console_copy import banned_words, visible_text
from datetime import date, datetime, timezone

NOW = datetime(2026, 11, 5, tzinfo=timezone.utc)
BETA = "tracker:beta sheriff / coroner"


def lines(page):
    return [visible_text(item).strip() for item in re.findall(r"<li>(.*?)</li>", page)]


class Standing(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.project = Path(self.tmp.name)
        build(self.project)

    def edit(self, change, name="outcomes/timeline.json"):
        path = self.project / "run-outputs" / RUN / name
        doc = json.loads(path.read_text())
        change(doc)
        put(path, doc)

    def rows(self, roster=None):
        model = home.load(**exported(self, self.project, RUN, NOW))
        return {r["key"]: r for r in cs.agency_rows(model, TODAY, roster or {"state": "absent"})}, model

    def page(self):
        return cs.render_standing(home.load(**exported(self, self.project, RUN, NOW)), TODAY)

    def test_one_row_per_agency_with_basis(self):
        rows, _ = self.rows()
        self.assertEqual(sorted(rows), ["alpha-pd", BETA])
        self.assertEqual((rows["alpha-pd"]["rank"], rows["alpha-pd"]["basis"]), ("overdue", "DATED"))
        self.assertEqual(rows["alpha-pd"]["days"], 35)
        self.assertEqual(rows["alpha-pd"]["open"], 2)
        page = self.page()
        self.assertIn('<p class="counts">1 past due · 1 waiting for them</p>', page)
        self.assertIn("<summary>See the 2 agencies with a request</summary>", page)
        self.assertEqual(lines(page), ["ALPHA-PD: Past due since Oct 20. The team writes a follow-up for you to review.",
                                       "BETA SHERIFF / CORONER: Waiting for them."])
        self.assertIn('<a href="/agency?agency=alpha-pd">ALPHA-PD</a>', page)
        self.assertIn("Past due is counted from our records. It is not a legal finding.", page)
        self.assertEqual(banned_words(page), [])
        for old in ("DATED", "Overdue (basis)", "Tier 1", "<table", "R-1", "Next action", "Owner"):
            self.assertNotIn(old, page)

        def proxy(doc):
            doc["requests"][0]["overdue_marks"][0]["basis"] = "submission_proxy"
        self.edit(proxy)
        self.assertEqual(self.rows()[0]["alpha-pd"]["basis"], "INFERRED")
        self.assertTrue(lines(self.page())[0].startswith(
            "ALPHA-PD: Past due since Oct 20 (estimated from the request date on our list). "), lines(self.page()))

        # AGE-3184 (sibling of the #2436 review): a past-due day from an earlier year keeps its year; this year's
        # day (above) stays short.
        def last_year(doc):
            doc["requests"][0]["overdue_marks"][0]["date"] = "2025-10-20"
        self.edit(last_year)
        self.assertTrue(lines(self.page())[0].startswith("ALPHA-PD: Past due since Oct 20, 2025 "), lines(self.page()))

        def unknown(doc):
            doc["requests"][0]["overdue_marks"] = [{"kind": "unknown", "date": None, "basis": None, "label": "x"}]
        self.edit(unknown)
        row, model = self.rows()
        self.assertIsNone(row["alpha-pd"]["overdue"])
        page = cs.render_standing(model, TODAY)
        self.assertNotIn("UNKNOWN", page)
        self.assertNotIn("overdue 20", page)
        self.assertEqual(banned_words(page), [])

    def test_closed_last_and_hand_note_not_contact(self):
        def close(doc):
            for r in doc["requests"]:
                if r["agency_key"] == BETA:
                    r["closed"] = True
                    r["events"].append({"type": "hand note", "date": "2026-11-04", "summary": "n",
                                        "source": {"kind": "manual", "event_id": "h", "actor": "G"}})
        self.edit(close)
        rows, model = self.rows()
        self.assertEqual(rows[BETA]["stage"], "closed")
        self.assertEqual(rows[BETA]["last"].isoformat(), "2026-11-01")
        self.assertEqual([r["key"] for r in cs.agency_rows(model, TODAY, {"state": "absent"})][-1], BETA)
        page = cs.render_standing(model, TODAY)
        self.assertIn('<p class="counts">1 past due · 1 closed</p>', page)
        self.assertEqual(lines(page)[-1], "BETA SHERIFF / CORONER: Closed.")

    def test_waiting_for_you_counts_apart_from_the_team(self):
        def mine(doc):
            for r in doc["requests"]:
                r["overdue_marks"] = []
                r["next_action"] = {"owner": "G", "action": "send the approved follow-up"}
        self.edit(mine)
        page = self.page()
        self.assertIn('<p class="counts">2 waiting for you</p>', page)
        self.assertEqual(lines(page)[0], "ALPHA-PD: Waiting for you. Send the approved letter from your own email.")
        self.assertNotIn("legal finding", page)

    # #2312 review 3: a past-due agency whose next step is G's must still count as waiting for G, and stay past due.
    def test_past_due_agency_waiting_for_you_counts_in_both(self):
        def late_and_mine(doc):
            for r in doc["requests"]:
                if r["agency_key"] == "alpha-pd":
                    r["next_action"] = {"owner": "G", "action": "send the approved follow-up"}
        self.edit(late_and_mine)
        rows, _ = self.rows()
        self.assertEqual(rows["alpha-pd"]["rank"], "overdue")
        page = self.page()
        self.assertIn('<p class="counts">1 past due · 1 waiting for you · 1 waiting for them</p>', page)
        self.assertEqual(lines(page)[0], "ALPHA-PD: Past due since Oct 20. Send the approved letter from your own email.")
        self.assertIn("It is not a legal finding.", page)
        self.assertEqual(banned_words(page), [])

    def test_line_names_the_same_past_due_day_as_home_s_lists(self):
        # AGE-3184 census 12-15: an agency with an estimated legal deadline (Oct 16) and a passed promised date (Oct 30)
        # read "Past due since Oct 30" here, while Agencies past due and Waiting on agencies on the same Home counted
        # from Oct 16. Contract: this line names the earliest past-due day up to today, with how that day was set, in
        # either mark order. Nearest allowed: a single on-record day keeps its line as before (test above).
        original = {}

        def two(order):
            def change(doc):
                first = original.setdefault("mark", doc["requests"][0]["overdue_marks"][0])
                guess = dict(first, kind="statutory_date_passed", date="2026-10-10", basis="submission_proxy")
                promised = dict(first, kind="promised_date_passed", date="2026-10-20")
                doc["requests"][0]["overdue_marks"] = [guess, promised] if order else [promised, guess]
            return change

        for order in (0, 1):
            with self.subTest(order=order):
                self.edit(two(order))
                model = home.load(**exported(self, self.project, RUN, NOW))
                standing = cs.render_standing(model, TODAY)
                self.assertTrue(lines(standing)[0].startswith(
                    "ALPHA-PD: Past due since Oct 10 (estimated from the request date on our list). "), lines(standing))
                self.assertNotIn("Oct 20", visible_text(standing))
                waiting = home.render_waiting(model["waiting"], TODAY)
                self.assertIn("Past due 26 days, since Oct 10", visible_text(waiting))

    def test_an_estimate_names_the_list_date_even_when_a_later_send_is_on_record(self):
        # AGE-3184 #2520 review: the register counts an estimate from the request date on our list (submitted_at),
        # never from a sent event. With a list date of Oct 1 and a send on Oct 20, both the Agencies list and Home
        # said the Oct 1-based day was "estimated from the day we sent it". The clock here is the register's own
        # (outcomes/register.deadline), so the start date is checked, not a made-up clock.
        clock = reg.deadline({"submitted_at": "2026-10-01"}, TODAY, [])
        self.assertEqual((clock["basis"], clock["state"], clock["due"]), ("submission_proxy", "past_due_reminder",
                                                                         "2026-10-12"))  # Oct 11 is a Sunday
        register = {"as_of": "2026-11-05", "requests": [
            {"agency": "ALPHA-PD", "agency_key": "alpha-pd", "request_id": "R-1", "ledger_request_id": "L-R-1",
             "deadline": clock, "next_action": "follow up", "status": "open", "issues": [], "production_at": None}]}
        outbox = [{"idempotency_key": "k1", "kind": "send_request", "agency_id": "alpha-pd", "request_id": "R-1",
                   "sent_at": "2026-10-20T00:00:00Z", "state": "sent", "message_id": "<m1@example.test>"}]
        put(self.project / "run-outputs" / RUN / "outcomes/timeline.json",
            tl.build_timeline(register, {"items": []}, [], outbox, [], run_id=RUN))
        board_model = cb.load(self.project, RUN)
        self.assertEqual(cb.board_rows(board_model, TODAY)[0]["sent"], date(2026, 10, 20))  # the send is dated
        board = cb.render_board(board_model, TODAY)
        self.assertIn("<dt>Answer due</dt><dd>Oct 12, 2026 (estimated from the request date on our list)</dd>", board)
        first = lines(self.page())[0]
        self.assertTrue(first.startswith(
            "ALPHA-PD: Past due since Oct 12 (estimated from the request date on our list). "), first)
        for page in (board, self.page()):
            self.assertNotIn("we sent it", page)

    # #2312 review 1: without the agency list only agencies with a request are known, and the page says so.
    def test_no_agency_list_says_only_agencies_with_a_request_show(self):
        note = "Only agencies with a request are shown. The full agency list is not set up here."
        self.assertIn(note, self.page())
        self.assertIn("<summary>See the 2 agencies with a request</summary>", self.page())

        def empty(doc):
            doc["requests"] = []
        self.edit(empty)
        page = self.page()
        self.assertIn(note, page)
        self.assertIn("<p>No agency has a request yet.</p>", page)
        self.assertNotIn("No agencies yet", page)
        (self.project / cs.ROSTER).write_text("agency_key\tagency\nalpha-pd\tAlpha PD\n")
        page = self.page()
        self.assertNotIn(note, page)
        self.assertIn("<summary>See all 1 agency</summary>", page)
        self.assertEqual(lines(page), ["Alpha PD: No request yet."])
        self.assertEqual(banned_words(page), [])

    def test_tier1_and_missing_items(self):
        rows, model = self.rows()
        self.assertIn("R-1: ", rows["alpha-pd"]["tier1"])
        self.assertIn("R-2: not available", rows["alpha-pd"]["tier1"])
        (self.project / "run-outputs" / RUN / "outcomes/response-items.json").unlink()
        rows, model = self.rows()
        self.assertIn("R-1: not available", rows["alpha-pd"]["tier1"])  # still read; the agency page shows it
        page = home.render_home(model, "x")
        self.assertIn('<a href="/agency?agency=alpha-pd">ALPHA-PD</a>', page)
        self.assertNotIn("R-1: not available", page)

    def test_timeline_unavailable(self):
        (self.project / "run-outputs" / RUN / "outcomes/timeline.json").unlink()
        page = home.render_home(home.load(**exported(self, self.project, RUN, NOW)), "x")
        self.assertIn('id="standing"', page)
        self.assertIn("The request timeline: unavailable. It has not been made yet. If it is still missing after the next records update, ask the team to check it. No agency rows can be shown.", page)
        self.assertIn("Needs you", page)

    def test_roster(self):
        model = home.load(**exported(self, self.project, RUN, NOW))
        self.assertNotIn("roster", cs.render_standing(model, TODAY))
        roster = self.project / cs.ROSTER
        roster.write_text("agency_key\tagency\nalpha-pd\tAlpha PD\nnone-yet\tGamma Clerk\nzeta\tZeta Office\n")
        model = home.load(**exported(self, self.project, RUN, NOW))
        page = cs.render_standing(model, TODAY)
        self.assertIn("Gamma Clerk: No request yet.", lines(page))
        self.assertIn("BETA SHERIFF / CORONER (not on the agency list): Waiting for them.", lines(page))
        self.assertIn("2 with no request yet", page)
        self.assertIn("<summary>See all 4 agencies</summary>", page)
        self.assertNotIn("full agency list is not set up", page)
        self.assertEqual(page.count("<li>"), 4)
        self.assertNotIn('<a href="/agency?agency=none-yet"', page)  # nothing to open without a request
        self.assertEqual(banned_words(page), [])
        for bad in ("agency_key\tagency\nalpha-pd\tA\nalpha-pd\tB\n", "key\tname\nalpha-pd\tA\n",
                    "agency_key\tagency\nalpha-pd\tA\tx\n"):
            roster.write_text(bad)
            page = cs.render_standing(home.load(**exported(self, self.project, RUN, NOW)), TODAY)
            self.assertIn("The agency list could not be read, so only agencies with a request are shown.", page)
            self.assertNotIn("roster_invalid", page)
            self.assertIn("ALPHA-PD", page)


if __name__ == "__main__":
    unittest.main()
