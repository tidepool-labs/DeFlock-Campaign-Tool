"""The "About this data" box on Policy comparison and Public updates speaks plain words (AGE-3184; G 12-12: no codes or
internal labels).

Contract: the box says what G can use in his own words; the report's own notice, input status, missing tables, date,
run id and internal label stay for checking, folded under Technical details inside the box. The believable bug (census
12-16, main ffc221dc): "Private documentary screening; REVIEW REQUIRED, not a legal conclusion. meets means only the
supplied cited documentary criteria match; ... us-ca law package status and revision as package metadata" and "Run
run_.... Private; review required. Stuck and overdue are arithmetic on our records" in plain view, and a box explaining
buttons on a read-only copy that has none.
"""
import html
import re
import unittest

from campaign_tool.records import console_oversight as co
from campaign_tool.records import console_page_comparison as page
from campaign_tool.records.outcomes import comparison as cmp
from tests.records.test_console_comparison import doc
from tests.records.test_console_copy import banned_words
from tests.records.test_console_oversight import Base, candidate

TECH = '<details class="tech"><summary>Technical details</summary>'
JARGON = re.compile(r"(?i)run_\w+|REVIEW REQUIRED|documentary|\bmeets\b|us-ca|package|revision|metadata|arithmetic|"
                    r"inventory|unavailable:|Private;|\binput\b")


def about(rendered):
    """(plain words G reads in the box, the text of its Technical details folds)."""
    box = rendered.split('<details class="run-details"><summary>About this data</summary>', 1)[1]
    box = box[:box.rindex("</details>")]
    tech = re.findall(re.escape(TECH) + r"(.*?)</details>", box, re.S)
    plain = re.sub(re.escape(TECH) + r".*?</details>", " ", box, flags=re.S)
    return html.unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", plain)).strip()), " ".join(tech)


class Comparison(unittest.TestCase):
    def test_a_comparison_says_what_a_gap_means_and_folds_the_notice(self):
        report = doc()
        plain, tech = about(page.render({"state": "ok", "report": report}))
        self.assertEqual(plain, page.ABOUT)
        self.assertEqual(JARGON.findall(plain), [])
        self.assertEqual(banned_words("<p>%s</p>" % plain), [])
        for kept in (html.escape(cmp.DISCLAIMER), "Input: Fact sheets were supplied", "Missing inventory tables: none.",
                     "As of 2026-04-30."):
            self.assertIn(kept, tech)

    def test_no_comparison_folds_the_code_the_task_box_already_says(self):
        rendered = page.render({"state": "unavailable", "code": "missing"})
        plain, tech = about(rendered)
        self.assertEqual(plain, "")  # the task box above says it: "Nothing to show yet"
        self.assertIn("<h2>Nothing to show yet</h2>", rendered)
        # the console rehearsal reads this line byte for byte
        self.assertIn("Policy comparison: unavailable: missing. The comparison has not been written for this run yet.",
                      tech)


class PublicUpdates(Base):
    def test_box_explains_buttons_only_when_there_are_buttons(self):
        self.put_lines(candidate())
        model = self.model()
        # RETURN #2492: an unsigned waiting line shows "Approve this update", which lets a later records update post it
        # even with automatic posting off; the box must say so next to that button, never "only stop updates".
        approve = ("Nothing is sent or published from this page. If you approve an update, a later records update can "
                   "post it, even with automatic posting off. The other buttons only stop updates or turn automatic "
                   "posting off.")
        for token, says, buttons in (("tok", approve, True),
                                     (None, "Nothing is sent or published from this page.", False)):
            with self.subTest(token=token):
                rendered = co.render_public(model, token)
                plain, tech = about(rendered)
                self.assertEqual(plain, says)
                self.assertEqual("<button" in rendered, buttons)
                self.assertEqual('action="/public-updates/approve-line"' in rendered, buttons)
                self.assertEqual(rendered.count(">Approve this update</button>"), 1 if buttons else 0)
                self.assertEqual(JARGON.findall(plain), [])
                self.assertIn("Run %s. %s" % (model["run_id"], co.LABEL), html.unescape(tech))
        # The same line once signed: no approval button is left, so every button only stops or turns posting off.
        line = model["public"]["lines"][0]
        line.update(signed_revision=line["revision"], signed_by="owner@example.invalid")
        rendered = co.render_public(model, "tok")
        self.assertNotIn("Approve this update", rendered)
        self.assertIn("<button", rendered)
        self.assertEqual(about(rendered)[0], "Nothing is sent or published from this page. The buttons here only stop "
                                             "updates or turn automatic posting off.")

    def test_one_approvable_line_next_to_a_signed_one_still_names_approve(self):
        # A signed line (stop button only) beside an unsigned one, in both positions: the one approval button decides.
        for signed_place in (0, 1):
            with self.subTest(signed_place=signed_place):
                self.setUp()
                self.put_lines(candidate(), candidate("ex2", "2026-11-03"))
                model = self.model()
                line = co.lines_in(model, "proposed")[signed_place]
                line.update(signed_revision=line["revision"], signed_by="owner@example.invalid")
                rendered = co.render_public(model, "tok")
                self.assertEqual(rendered.count(">Approve this update</button>"), 1)
                self.assertIn(" If you approve an update, a later records update can post it", about(rendered)[0])


if __name__ == "__main__":
    unittest.main()
