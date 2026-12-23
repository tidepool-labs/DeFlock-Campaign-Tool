"""The "About this data" box on the system pages speaks plain words (AGE-3184; G 12-12: no codes or internal labels).

Contract: on Documents, Website changes, an update's page and Redactions to sign the box says what G can use in his own
words ("you", never "G" or "the operator"); run ids, commands and tool names stay for checking, folded under Technical
details inside the box. The believable bug (census 12-16, main f50439c9): "Run run_.... Review required, not
publishable until G approves a public version", "captured by the operator with gh pr list", "A finished run is
machine-valid evidence, not semantic acceptance", "when an operator runs `flock_redact.py signoff-apply`".
"""
import html
import re
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from campaign_tool.records import console_documents as cd
from campaign_tool.records import console_packets as packets
from campaign_tool.records import console_page_run as run_page
from campaign_tool.records import console_redactions as redactions
from campaign_tool.records import site_prs
from campaign_tool.records.console_snapshot import SnapshotSource
from tests.records import test_console_documents as tdocs
from tests.records import test_site_prs as tprs
from tests.records.test_console_copy import banned_words

JARGON = re.compile(r"(?i)\bG\b(?!itHub)|operator|run_\w+|gh pr list|machine-valid|semantic|flock_redact|signoff-apply|"
                    r"eligib|fetched|CLI|switch")


def about(page):
    """(plain words G reads in the box, the text of its Technical details folds)."""
    box = page.split('<details class="run-details"><summary>About this data</summary>', 1)[1]
    box = box[:box.rindex("</details>")]
    tech = re.findall(r'<details class="tech"><summary>Technical details</summary>(.*?)</details>', box, re.S)
    plain = re.sub(r'<details class="tech">.*?</details>', " ", box, flags=re.S)
    return html.unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", plain)).strip()), " ".join(tech)


class SystemPages(unittest.TestCase):
    def check(self, page, says, tech_has=()):
        plain, tech = about(page)
        self.assertEqual(JARGON.findall(plain), [], plain)
        self.assertEqual(banned_words("<p>%s</p>" % plain), [], plain)
        self.assertIn(says, plain)
        for text in tech_has:
            self.assertIn(text, tech)

    def test_documents(self):
        with tempfile.TemporaryDirectory() as tmp:
            tdocs.build(Path(tmp))
            page = cd.render(cd.load(Path(tmp), tdocs.RUN, pages=False), tdocs.NOW)
        self.check(page, "Nothing here is public until you approve a public version.", ["Run %s." % tdocs.RUN])

    def test_website_changes_ok_and_unavailable(self):
        model = {"state": "ok", "repository": tprs.REPO, "captured_at": "2026-11-15T12:00:00Z", "seconds": 0,
                 "hours": 0, "stale": False, "prs": [tprs.pr(2)]}
        for page in (site_prs.render(model, tprs.NOW), site_prs.render({"state": "unavailable", "code": "missing"},
                                                                        tprs.NOW)):
            self.check(page, "A copy of the list the team saved.", ["gh pr list"])

    def test_an_update_page_says_what_finished_means(self):
        self.check('<details class="run-details"><summary>About this data</summary>%s</details>' % run_page.CAVEAT,
                   "It does not mean anyone checked the results.")

    def test_read_only_packets_never_offer_approve(self):
        class Copy(SnapshotSource):  # a saved copy with nothing waiting; only what render() reads
            def __init__(self):
                pass

            def packets_pending(self, now=None):
                return []

            def packets_status(self, now=None):
                return {"switch": "OFF"}

        with tempfile.TemporaryDirectory() as tmp:
            for source, task in ((Copy(), "Nothing was waiting when this copy was saved."),
                                 (SimpleNamespace(packets_pending=list, packets_status=lambda: {"switch": "OFF"}),
                                  "Nothing can be signed on this page.")):
                page = packets.render(tmp, None, source=source)
                self.assertIn(task, page)
                box = page.split("<summary>About this data</summary>", 1)[1].split("</details>", 1)[0]
                self.assertEqual(box, "<!--run-stamp--><p>Nothing is sent or published from this page, and nothing "
                                      "goes to the website.</p>")  # no Approve to explain, the copy said once
                self.assertIn("Technical details</summary><p>Packets switch: OFF.</p>", page)
            self.assertIn("Pending packets from the pinned export (not the live queue).",
                          packets.render(tmp, None, source=Copy()))

    def test_redactions_name_the_tool_only_in_the_fold(self):
        self.check(redactions.render_page(None, None), "Signing does not approve anything for publication.",
                   ["flock_redact.py signoff-apply"])
        self.assertNotRegex(redactions.NOTE, r"(?i)next|will be")  # never promises when it is checked


if __name__ == "__main__":
    unittest.main()
