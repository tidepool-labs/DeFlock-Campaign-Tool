import unittest

from campaign_tool.records.agency_run.lint_quotes import lint


class LintQuotesPartialWord(unittest.TestCase):
    def check_quote(self, quote, page_text, hits):
        pages = {("D1", 1): page_text}
        draft = f'"{quote}" (D1 p.1)'
        self.assertEqual(lint(draft, lambda doc, page: pages.get((doc, page))),
                         (hits, {"checked": 1, "messages": 0}))

    def test_rejects_partial_word_at_either_edge(self):
        # A substring alone does not establish that the quoted words appeared.
        for page in ("the response was completed.", "Lathe response was complete.",
                     "Lathe response was complete. The label reads: the response was completed."):
            with self.subTest(page=page):
                self.check_quote("the response was complete", page,
                                 [(1, 1, "Q1", "not_verbatim D1 p.1")])

    def test_rejects_cutting_at_unicode_marks(self):
        # Regex \w excludes marks, so it can accept a cut at either edge.
        hits = [(1, 1, "Q1", "not_verbatim D1 p.1")]
        for mark in ("\u0301", "\u093e", "\u20dd"):  # nonspacing, spacing, enclosing
            with self.subTest(mark=mark):
                self.check_quote("meet at cafe", f"Meet here: meet at cafe{mark}.", hits)
                self.check_quote("meet at cafe", f"e{mark}meet at cafe.", hits)
        self.check_quote("meet at cafe\u0301", "meet at cafe\u0301teria.", hits)

    def test_accepts_exact_occurrence_next_to_punctuation(self):
        # A whitespace-only boundary check would reject valid punctuation.
        self.check_quote("the response was complete", "Note: (the response\nwas   complete).", [])
        self.check_quote("meet at cafe\u0301", "Note: (meet at cafe\u0301).", [])

    def test_searches_past_partial_occurrences(self):
        # Stopping at the first occurrence, or skipping its full length, misses this overlap.
        self.check_quote("word a word", "sword a word a word.", [])
        self.check_quote("the response was complete",
                         "the response was completed. Note: (the response was complete).", [])
        self.check_quote("meet at cafe", "meet at cafe\u0301. Note: (meet at cafe).", [])

    def test_explicit_omission_preserves_substring_matching(self):
        # Applying the new edge checks to omission segments would break existing matches.
        for marker in ("[...]", "...", "…"):
            with self.subTest(marker=marker):
                self.check_quote(f"the response {marker} was complete",
                                 "the response eventually was completed.", [])
                self.check_quote(f"meet at cafe {marker} before noon",
                                 "meet at cafe\u0301 shortly before noon.", [])
