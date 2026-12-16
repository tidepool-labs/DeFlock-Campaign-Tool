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
from tests.records.test_console_board import RUN, TODAY, build, put
from tests.records.test_console_copy import banned_words, visible_text
from datetime import datetime, timezone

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
        model = home.load(self.project, RUN, now=NOW)
        return {r["key"]: r for r in cs.agency_rows(model, TODAY, roster or {"state": "absent"})}, model

    def page(self):
        return cs.render_standing(home.load(self.project, RUN, now=NOW), TODAY)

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
            "ALPHA-PD: Past due since Oct 20 (estimated from the day we sent it). "), lines(self.page()))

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
                model = home.load(self.project, RUN, now=NOW)
                standing = cs.render_standing(model, TODAY)
                self.assertTrue(lines(standing)[0].startswith(
                    "ALPHA-PD: Past due since Oct 10 (estimated from the day we sent it). "), lines(standing))
                self.assertNotIn("Oct 20", visible_text(standing))
                waiting = home.render_waiting(model["waiting"], TODAY)
                self.assertIn("Past due 26 days, since Oct 10", visible_text(waiting))

    def test_an_estimated_past_due_day_names_its_start_only_when_the_send_day_is_known(self):
        # AGE-3184 census 12-16 (same words as the Agencies list): "Past due since Aug 10 (estimated from the day we
        # sent it)" for an agency whose request has no dated send. The estimate starts from the request date on our
        # list. Contract: the line follows the request the past-due day comes from, not a sibling request that was
        # sent. Nearest allowed: R-1 (sent Sep 20) keeps "the day we sent it" (test above).
        def on_r2(doc):
            mark = dict(doc["requests"][0]["overdue_marks"][0], basis="submission_proxy")
            doc["requests"][0]["overdue_marks"] = []
            doc["requests"][1]["overdue_marks"] = [mark]
            doc["requests"][1]["clocks"] = dict(doc["requests"][1]["clocks"], basis="submission_proxy",
                                                due="2026-10-20")
        self.edit(on_r2)
        self.assertEqual(self.rows()[0]["alpha-pd"]["basis"], "INFERRED")
        first = lines(self.page())[0]
        self.assertTrue(first.startswith(
            "ALPHA-PD: Past due since Oct 20 (estimated from the request date on our list). "), first)
        self.assertNotIn("we sent it", self.page())
        # The Agencies list reads the same request the same way.
        board = cb.render_board(cb.load(self.project, RUN), TODAY)
        self.assertIn("<dt>Answer due</dt><dd>Oct 20, 2026 (estimated from the request date on our list)</dd>", board)

        # Both requests estimated: the line follows whichever past-due day came first, in either direction.
        for sent_first, words in ((True, "estimated from the day we sent it"),
                                  (False, "estimated from the request date on our list")):
            with self.subTest(sent_first=sent_first):
                def both(doc, sent_first=sent_first):
                    mark = doc["requests"][1]["overdue_marks"][0]
                    doc["requests"][0]["overdue_marks"] = [dict(mark, date="2026-10-10" if sent_first else "2026-10-25")]
                    doc["requests"][1]["overdue_marks"] = [dict(mark, date="2026-10-20")]
                self.edit(both)
                day = "Oct 10" if sent_first else "Oct 20"
                first = lines(self.page())[0]
                self.assertTrue(first.startswith("ALPHA-PD: Past due since %s (%s). " % (day, words)), first)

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
        page = home.render_home(home.load(self.project, RUN, now=NOW), "x")
        self.assertIn('id="standing"', page)
        self.assertIn("The request timeline: unavailable. It has not been made yet. If it is still missing after the next records update, ask the team to check it. No agency rows can be shown.", page)
        self.assertIn("Needs you", page)

    def test_roster(self):
        model = home.load(self.project, RUN, now=NOW)
        self.assertNotIn("roster", cs.render_standing(model, TODAY))
        roster = self.project / cs.ROSTER
        roster.write_text("agency_key\tagency\nalpha-pd\tAlpha PD\nnone-yet\tGamma Clerk\nzeta\tZeta Office\n")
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
            page = cs.render_standing(model, TODAY)
            self.assertIn("The agency list could not be read, so only agencies with a request are shown.", page)
            self.assertNotIn("roster_invalid", page)
            self.assertIn("ALPHA-PD", page)


if __name__ == "__main__":
    unittest.main()
