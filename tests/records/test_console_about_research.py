"""The "About this data" box on the research pages speaks plain words (AGE-3184; G 12-12: no codes or internal labels).

Contract: on Agency fact sheets, Coverage, All findings and Review findings the box says only what G can use, in plain
words; codes, flags and the fact sheets' own legend stay for checking, folded under Technical details inside the box.
The believable bug (census 12-16, main f50439c9): the box read "Exact source excerpts; NOT FOUND means ...", "Processing
counts only ... machine-valid, not semantically accepted", "findings: not configured on this console", "start the console
with --analysis-root ROOT", "(finding_inputs_unavailable)" and "a model's (F4) ... applied at the next analysis tick".
"""
import html
import re
import unittest

from campaign_tool.records import console_findings as cf
from campaign_tool.records import console_page_coverage as coverage
from campaign_tool.records import console_page_facts as facts
from campaign_tool.records import console_page_findings as findings
from campaign_tool.records import console_runs_model as runs
from tests.records import test_console_facts as tfacts
from tests.records.test_console_copy import banned_words
from tests.records.test_pipeline_health import NOW

JARGON = re.compile(r"NOT FOUND|machine-valid|semantically|not configured|--analysis-root|analysis root|_[a-z]+_|"
                    r"\(F4\)|tick|deferred|Queue incomplete|human review|Processing counts|excerpts")


def about(page):
    """(plain words G reads in the box, the text of its Technical details folds)."""
    box = page.split('<details class="run-details"><summary>About this data</summary>', 1)[1]
    box = box[:box.rindex("</details>")]
    tech = re.findall(r'<details class="tech"><summary>Technical details</summary>(.*?)</details>', box, re.S)
    plain = re.sub(r'<details class="tech">.*?</details>', " ", box, flags=re.S)
    return html.unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", plain)).strip()), " ".join(tech)


def finding_doc(broken):
    row = {"agency": "alpha-pd", "finding_id": "N1", "finding_sha256": "a" * 64, "topic": "cost"}
    return {"state": "ok", "rows": [], "broken": broken, "rejected": 1, "deferred": 2, "other": 3, "_row": row}


class ResearchPages(unittest.TestCase):
    def check(self, page, tech_has=()):
        plain, tech = about(page)
        self.assertEqual(JARGON.findall(plain), [], plain)
        self.assertEqual(banned_words("<p>%s</p>" % plain), [], plain)
        for text in tech_has:
            self.assertIn(text, tech)
        return plain

    def test_fact_sheets_fold_their_legend(self):
        _, page = facts.render({"state": "ok", "report": tfacts.doc()})
        self.assertEqual(self.check(page, ["NOT FOUND means no supported page-cited statement"]), "")
        self.assertIn(facts.NOT_FOUND_WORDS, page)  # the page itself still says what "no quote found" means
        _, page = facts.render({"state": "unavailable", "code": "missing"})
        self.check(page, ["NOT FOUND means"])

    def test_coverage_says_what_the_counts_are_not(self):
        for history in (runs.load_history(None, NOW),):
            plain = self.check(coverage.render(history))
            self.assertEqual(plain, "These are counts of what the computer handled. They do not mean anyone checked "
                                    "or approved the records.")

    def test_findings_pages_not_set_up_or_unreadable_keep_the_code_folded(self):
        self.assertEqual(self.check(findings.render_body(None), ["findings: not configured on this console."]), "")
        self.assertEqual(self.check(cf.render_body(None, None), ["--analysis-root ROOT"]), "")
        bad = {"state": "unavailable", "code": "finding_inputs_unavailable"}
        self.assertEqual(self.check(findings.render_body(bad), ["Findings: unavailable (finding_inputs_unavailable)"]),
                         "")
        self.assertEqual(self.check(cf.render_body(bad, None), ["(finding_inputs_unavailable)"]), "")

    def test_review_counts_read_in_words_both_with_and_without_an_unreadable_agency(self):
        whole = self.check(cf.render_body(finding_doc(0), None))
        self.assertIn("0 findings waiting for your review. Turned down: 1. Cannot be reviewed right now: 2. On hold "
                      "for another reason: 3.", whole)
        self.assertIn(cf.NOTE, whole)
        self.assertNotIn("could not be read", whole)
        partial = self.check(cf.render_body(finding_doc(2), None), ["finding_inputs_unavailable"])
        self.assertIn("Some agencies could not be read, so this list may be missing findings. 0 findings are listed.",
                      partial)
        self.assertIn("2 agency reviews could not be read.", partial)
        self.assertNotIn("waiting for your review", partial)  # a partial list is never called the whole queue

    def test_the_note_never_promises_when_a_choice_takes_effect(self):
        self.assertNotRegex(cf.NOTE, r"(?i)next|will be applied|applied at")
        self.assertIn("A later analysis update may use it or turn it down.", cf.NOTE)


if __name__ == "__main__":
    unittest.main()
