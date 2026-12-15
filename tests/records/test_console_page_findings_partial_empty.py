"""An empty readable subset must not be reported as an empty analysis root."""
import unittest

from campaign_tool.records.console_page_findings import render_body


class FindingsSourceCoverageTests(unittest.TestCase):
    def test_complete_empty_can_claim_no_findings(self):
        # An unconditional uncertainty notice would misstate a fully readable result.
        body = render_body({"state": "ok", "rows": [], "broken": 0})
        self.assertIn("There are no findings yet.", body)
        self.assertIn("0 findings in every review state.", body)
        self.assertNotIn("could not be read", body)
        self.assertNotIn("total is not known", body)
        self.assertNotIn("total for the analysis root is unknown", body)

    def test_partial_empty_only_describes_readable_agencies(self):
        # The reader can succeed with no readable rows and still count broken agencies.
        body = render_body({"state": "ok", "rows": [], "broken": 2})
        self.assertIn("2 agencies could not be read", body)
        self.assertIn("2 agency reviews could not be read", body)  # the details box keeps the count and its code
        self.assertNotIn("There are no findings yet.", body)
        self.assertNotIn("0 findings in every review state", body)  # on the page and in the details box alike
        self.assertIn("No findings could be read.", body)
        self.assertNotIn("The total is not known", body)  # AGE-3184: the task box already says more may wait
        self.assertIn("The total for the analysis root is unknown.", body)

    def test_partial_nonempty_keeps_readable_findings(self):
        # A branch on broken agencies alone could hide the surviving row.
        row = {"agency": "example-agency", "finding_id": "N1", "claim": "Synthetic readable finding.",
               "review_state": "unreviewed", "hold_code": "FINDING_UNREVIEWED"}
        body = render_body({"state": "ok", "rows": [row], "broken": 1})
        self.assertIn("1 agency could not be read", body)
        self.assertIn("1 agency review could not be read", body)
        self.assertIn("Synthetic readable finding.", body)
        self.assertNotIn("There are no findings yet.", body)
        self.assertNotIn("No findings could be read", body)
        self.assertNotIn("No findings could be listed", body)
        # Terra RETURN on #2276: a readable count is never called the total, on the page or in the details box
        self.assertNotIn("in all.", body)
        self.assertNotIn("1 finding in every review state.", body)
        self.assertIn('<p role="status">1 finding could be read.</p>', body)
        self.assertIn("1 finding in every review state from the readable agencies only. The total for the analysis root "
                      "is unknown.", body)
        self.assertIn("1 agency could not be read, so findings there may still wait.", body)  # the task box

    def test_partial_with_every_readable_finding_decided_never_says_nothing_waits(self):
        row = {"agency": "example-agency", "finding_id": "N1", "claim": "Synthetic readable finding.",
               "review_state": "approved", "hold_code": "FINDING_APPROVED"}
        for broken, wanted in ((1, "No readable finding waits for your review. 1 agency could not be read, so "
                                   "findings there may still wait."), (0, "No finding waits for your review.")):
            with self.subTest(broken=broken):
                body = render_body({"state": "ok", "rows": [row], "broken": broken})
                self.assertIn(wanted, body)
                self.assertEqual("may still wait" in body, bool(broken))

    def test_an_unreadable_agency_is_said_once_and_filters_show_only_when_they_narrow(self):
        # AGE-3184 live census 12-15 (/findings, one approved finding, one unreadable agency): "1 agency could not be
        # read, so this list may be incomplete." above the box, "Some agencies could not be read; findings there may
        # still wait." in it, "1 finding could be read. The total is not known." under it, and "Show only: Waiting ·
        # Approved · Rejected · On hold" over the one row. Contract: the box says it once with the count; the count
        # is never called the total; filters show only for rows in two or more states or once one is chosen.
        row = {"agency": "example-agency", "finding_id": "N1", "claim": "Synthetic readable finding.",
               "review_state": "approved", "hold_code": None}
        for broken, agencies in ((1, "1 agency"), (3, "3 agencies")):
            with self.subTest(broken=broken):
                body = render_body({"state": "ok", "rows": [row], "broken": broken})
                page = body.split('<details class="run-details">', 1)[0]  # before the closed Run details box
                self.assertEqual(page.count("could not be read"), 1, page)
                self.assertEqual(page.count("%s could not be read, so findings there may still wait." % agencies), 1)
                for old in ("this list may be incomplete", "Some agencies", "The total is not known", "in all."):
                    self.assertNotIn(old, page)
                self.assertIn('<p role="status">1 finding could be read.</p>', page)
                self.assertNotIn("Show only", body)
        other = dict(row, finding_id="N2", review_state="rejected")
        for rows in ([row, other], [other, row]):
            with self.subTest(first=rows[0]["review_state"]):
                self.assertIn("Show only", render_body({"state": "ok", "rows": rows, "broken": 0}))
        chosen = render_body({"state": "ok", "rows": [row], "broken": 0}, "approved")
        self.assertIn("Show only", chosen)
        self.assertIn('<a href="/findings">Clear filter</a>', chosen)
