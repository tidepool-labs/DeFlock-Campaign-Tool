"""The "About this data" box on the date pages speaks plain words (AGE-3184; G 12-12: no run ids, codes or internal labels).

Contract: on Agencies, an agency's page, Calendar and What happened the box says once that due dates come from our records
and the law and are not a legal finding, then only plain notes. The run, the date-code legend (COMPUTED, UNVERIFIED,
DATED, INFERRED) and raw past-due marks stay for checking, folded under Technical details inside the box. The believable
bug (census 12-16, main f50439c9): the box opened with "Run run_..., Private; review required. Overdue marks are
arithmetic ..." and "COMPUTED = date arithmetic from the law package ...", codes the page shows only in Technical details.
"""
import re
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

from campaign_tool.records import console_board as cb
from campaign_tool.records import console_calendar as cc
from campaign_tool.records import console_page_timeline as pt
from tests.records import test_console_board as board
from tests.records.test_console_copy import banned_words

CODES = re.compile(r"\b(COMPUTED|UNVERIFIED|DATED|INFERRED|UNKNOWN|OVERDUE)\b")


def about(page):
    """(plain words G reads in the box, the trusted HTML of its Technical details)."""
    box = page.split('<details class="run-details"><summary>About this data</summary>', 1)[1]
    box = box[:box.rindex("</details>")]
    tech = re.findall(r'<details class="tech"><summary>Technical details</summary>(.*?)</details>', box, re.S)
    plain = re.sub(r'<details class="tech">.*?</details>', " ", box, flags=re.S)
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", plain)).strip(), tech


class DatePages(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.project = Path(tmp.name)
        board.build(self.project)

    def pages(self):
        model = cb.load(self.project, board.RUN)
        filters = {"agency": None, "month": None, "kind": None, "page": 1}
        notes = ["no clock: 2 open requests have no usable statutory date", "no stated expiry for 1 release links",
                 "no follow-up projected for 18 requests (closed, unresolved issues, determined, no clock, or drafting "
                 "off)", "undated meetings skipped: 3 (meetings.json)", "timeline: unavailable (missing)"]
        with mock.patch.object(cc, "build", return_value=([], notes)):
            calendar = cc.render(model, date(2026, 11, 5), date(2026, 11, 1))
        return {"board": cb.render_board(model, board.TODAY), "agency": cb.render_agency(model, "alpha-pd"),
                "calendar": calendar, "timeline": pt.render(model, filters)}

    def test_the_box_says_the_limit_once_in_words_and_folds_the_run_and_codes(self):
        for name, page in self.pages().items():
            with self.subTest(page=name):
                plain, tech = about(page)
                self.assertTrue(plain.startswith(cb.DATES_NOTE), plain)
                self.assertEqual(plain.count("not a legal finding"), 1, plain)
                self.assertNotIn(board.RUN, plain)
                self.assertEqual(CODES.findall(plain), [], plain)
                self.assertNotRegex(plain, r"(?i)private; review required|arithmetic|law package|statutory|"
                                           r"release link|projected|drafting")
                self.assertEqual(banned_words("<p>%s</p>" % plain), [], plain)
                self.assertEqual(len(tech), 1, tech)  # one fold, last in the box, keeps what checking needs
                self.assertIn("Run %s." % board.RUN, tech[0])
                self.assertIn("COMPUTED = date arithmetic from the law package (Gov. Code § 7922.535)", tech[0])

    def test_agency_reference_and_timeline_marks_stay_for_checking_only(self):
        pages = self.pages()
        plain, tech = about(pages["agency"])
        self.assertNotIn("alpha-pd", plain)
        self.assertIn("Agency reference alpha-pd", tech[0])
        plain, tech = about(pages["timeline"])
        self.assertIn("Days are counted in Pacific time.", plain)
        self.assertIn("OVERDUE (COMPUTED, basis DATED)", tech[0])  # alpha-pd R-1 is past due on a recorded receipt
        self.assertIn("Basis per event: DATED", tech[0])

    def test_calendar_notes_read_in_words_and_banner_notes_are_not_said_again(self):
        plain, tech = about(self.pages()["calendar"])
        self.assertIn("1 download link has no end date we know of.", plain)
        self.assertIn("18 requests have no reminder planned: closed, answered, something still unclear, no due date, "
                      "or reminders off.", plain)
        self.assertIn("Calendar apps on a phone cannot subscribe to these dates yet.", plain)
        self.assertIn("timeline: unavailable. It has not been made yet.", plain)  # unchanged plain sentence
        # The banner above the calendar says these two in words; the box keeps the raw notes for checking only.
        self.assertNotIn("usable", plain)
        self.assertNotIn("meeting", plain)
        self.assertIn("no clock: 2 open requests have no usable statutory date", tech[0])
        self.assertIn("undated meetings skipped: 3 (meetings.json)", tech[0])
        self.assertEqual(cc._plain_note("no stated expiry for 2 release links"),
                         "2 download links have no end date we know of.")
        self.assertEqual(cc._plain_note("no follow-up projected for 1 requests (closed, unresolved issues, determined, "
                                        "no clock, or drafting off)"),
                         "1 request has no reminder planned: closed, answered, something still unclear, no due date, or "
                         "reminders off.")
        self.assertEqual(cc._plain_note("something else"), "something else")


if __name__ == "__main__":
    unittest.main()
