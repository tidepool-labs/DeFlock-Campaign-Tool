"""/page?doc=&p= reads in plain words (AGE-3184), through the renderer the route calls.

Contract: around the page text itself (the record, shown as received), the words G sees name the page and who sent
it, say whether its text can be relied on, offer one button only while a scanned page waits for a check, and show no
hash, band code, review code or internal label. The believable bugs: the old "Document 111111111111, page 2" heading
or a code such as "policy_gap" coming back, a waiting scanned page without the button, or a corrected page read as
still waiting.
"""
import re
import unittest

from campaign_tool.records.console_page_page import _render
from tests.records.test_console_copy import banned_words, visible_text
from tests.records.test_console_documents import H1

ROW = {"agency": "alpha-pd", "received_at": "2026-09-01T06:30:00Z", "route": "native",
       "confidence_band": "not_applicable", "review_state": "not_applicable", "text": "Native line one\nline two",
       "citations": [{"kind": "fact", "id": "alpha-pd/x/1", "label": "retention"},
                     {"kind": "gap", "id": "p1", "label": "policy_gap"}, {"kind": "deadline", "id": "i-a/1", "label": "2026-11-30"}]}


def shown(html):
    return visible_text(html[html.index("<main"):]).strip()


def buttons(html):
    return re.findall(r'class="task-primary" href="([^"]+)"', html)


class CitedPagePlainWords(unittest.TestCase):
    def test_native_page_names_who_sent_it_and_what_quotes_it(self):
        html = _render(H1[:12], 2, dict(ROW, original_sha256=H1), None)
        self.assertEqual(banned_words(html), [])
        self.assertEqual(buttons(html), [])
        self.assertEqual(shown(html), (
            "Page 2 of a document from Alpha pd The text of one page our notes quote, so you can check the quote "
            "against it. Nothing here is public. Back to this document Back to documents Its text came straight from "
            "the file Received Aug 31, 2026. Page text Native line one line two What quotes it A fact: Retention A "
            "possible gap: Policy gap A deadline: Nov 30, 2026"))
        for code in ("Document 111111111111, page 2", "Gap proposal: policy_gap", "<dd>Native</dd>"):
            self.assertIn(code, html)  # the evidence is kept, under Technical details

    def test_scanned_page_states(self):
        waiting = _render(H1[:12], 3, dict(ROW, route="ocr", confidence_band="below_80", review_state="pending",
                                           citations=[]), None)
        self.assertEqual(banned_words(waiting), [])
        self.assertEqual(buttons(waiting), ["/ocr-review"])
        self.assertIn("Its scanned text is not checked yet Received Aug 31, 2026 · hard to read. Check scanned pages",
                      shown(waiting))
        self.assertNotIn("What quotes it", shown(waiting))
        for state, head in (("confirmed", "Its scanned text was checked"),
                            ("rejected", "Its scanned text was rejected, so do not rely on it"),
                            ("model_corrected", "The model corrected its scanned text. This is the text the analysis reads.")):
            with self.subTest(state=state):
                html = _render(H1[:12], 3, dict(ROW, route="ocr", confidence_band="at_least_80", review_state=state), None)
                self.assertEqual(buttons(html), [])
                self.assertIn(head + " Received Aug 31, 2026 · easy to read.", shown(html))
                self.assertNotIn("not checked yet", shown(html))

    def test_page_not_copied_says_why_in_words(self):
        for reason, words in (("page_bytes", "The page is too large to copy to this console."),
                              ("page_count", "Too many pages were quoted to copy them all to this console."),
                              ("total_bytes", "The quoted pages together are too large to copy to this console.")):
            with self.subTest(reason=reason):
                html = _render(H1[:12], 5, None, reason)
                self.assertEqual(banned_words(html), [])
                self.assertEqual(buttons(html), [])
                self.assertIn("Page 5 of a document The text of one page", shown(html))
                self.assertIn("Back to this document Back to documents This page's text is not shown here " + words,
                              shown(html))


if __name__ == "__main__":
    unittest.main()
