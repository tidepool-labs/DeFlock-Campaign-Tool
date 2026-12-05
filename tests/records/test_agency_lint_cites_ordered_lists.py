"""C4 treats ordered-list markers as structure, not evidence or claims."""
import unittest

from campaign_tool.records.agency_run import lint_cites


C4 = "C4_unsourced_fact"


class OrderedListCitesTest(unittest.TestCase):
    def test_ordinals_are_not_facts(self):
        # Scanning the raw prefix flags multi-digit ordinals in non-factual items.
        for marker in ("10.", "10)"):
            for suffix in ("", "\t", "  Please clarify."):
                with self.subTest(marker=marker, suffix=suffix):
                    previous = "9. Please confirm.\n" if suffix else ""
                    self.assertEqual(lint_cites.lint(f"{previous}  {marker}{suffix}", set()), [])

    def test_unsourced_counts_stay_on_their_physical_lines(self):
        # An ordinal can add a duplicate warning or steal the continuation's line.
        for marker in ("10.", "10)"):
            for wrap, line in ((" ", 3), ("\r\n    ", 4)):
                with self.subTest(marker=marker, wrap=wrap):
                    text = f"Intro.\r\n\r\n  {marker} We received{wrap}12 documents."
                    self.assertEqual(lint_cites.lint(text, set()), [(line, C4)])

    def test_same_sentence_source_clears_count_in_ordered_item(self):
        # Splitting at the marker's period creates a bogus unsourced sentence.
        for marker in ("10.", "10)"):
            for wrap in (" ", "\n    "):
                with self.subTest(marker=marker, wrap=wrap):
                    text = f"{marker} We received 12 documents{wrap}(D3)."
                    self.assertEqual(lint_cites.lint(text, set()), [])

    def test_later_item_or_sentence_cannot_source_the_count(self):
        # Masking before finding item boundaries could let a later source leak back.
        for ending in ("\n11. See D3.", "\n11) See D3.", "\n- See D3.", ".\n    See D3."):
            with self.subTest(ending=ending):
                text = f"10) We received\n    12 documents{ending}"
                self.assertEqual(lint_cites.lint(text, set()), [(2, C4)])

    def test_marker_alone_after_a_finished_sentence_is_not_a_fact(self):
        # RETURN t_278456af: "10." alone after a nonblank line was left in the scanned text.
        for marker in ("10.", "10)", "  10.", "  10)", "10.\t"):
            for before, after in (("Please confirm.", "Please clarify."),
                                  ('He said "confirm."', "Please clarify."),
                                  ("Please confirm (D3).", "Please clarify."),
                                  ("Please confirm!", ""),
                                  ("Please confirm.", "We received 12 documents (D3).")):
                with self.subTest(marker=marker, before=before, after=after):
                    text = f"{before}\n{marker}" + (f"\n{after}" if after else "")
                    self.assertEqual(lint_cites.lint(text, set()), [])

    def test_marker_alone_at_paragraph_start_before_text_is_not_a_fact(self):
        for marker in ("10.", "10)"):
            with self.subTest(marker=marker):
                self.assertEqual(lint_cites.lint(f"Intro.\n\n{marker}\nPlease clarify.", set()), [])

    def test_marker_alone_item_still_reports_its_own_unsourced_count(self):
        # The lone marker is masked; the item's text is still scanned, on its own line.
        for marker in ("10.", "10)"):
            with self.subTest(marker=marker):
                text = f"Please confirm.\n{marker}\nWe received 12 documents."
                self.assertEqual(lint_cites.lint(text, set()), [(3, C4)])
                text = f"Please confirm.\n{marker}\nWe received 12 documents.\n11. See D3."
                self.assertEqual(lint_cites.lint(text, set()), [(3, C4)])

    def test_lone_number_continuing_an_unfinished_sentence_stays_a_fact(self):
        # Without a sentence end above, a lone "12." is wrapped text (a day, a count).
        for text, line in (("The letter was sent March\n12.", 1), ("We received\n12.", 2),
                           ("We received\n12)", 2), ("Sent on March 3, then\n12.", 1)):
            for suffix in ("", " ", "\t", " \t "):
                with self.subTest(text=text, suffix=suffix):
                    self.assertEqual(lint_cites.lint(text + suffix, set()), [(line, C4)])

    def test_lone_number_after_an_abbreviation_stays_a_fact(self):
        # RETURN #1: a continuation period must not hide a wrapped fact, even
        # when the number looks like the next list item before uppercase text.
        for before, after in (("The number of requests is approx.", ""),
                              ("The tracking number is No.", ""),
                              ("The count is (Approx.)", ""),
                              ("11. The tracking number is No.", "\nPlease confirm."),
                              ("The count could be, e.g.", ""),
                              ("The exact count, i.e.", "")):
            for marker in ("12.", "  12.\t", "12)"):
                with self.subTest(before=before, marker=marker, after=after):
                    self.assertEqual(lint_cites.lint(f"{before}\n{marker}{after}", set()), [(2, C4)])
        # Lowercase "no." can end an actual sentence preceding a real item.
        self.assertEqual(lint_cites.lint("We said no.\n12.\nPlease confirm.", set()), [])

    def test_next_ordinal_alone_after_an_unpunctuated_item_is_structure(self):
        # RETURN t_20fe73aa: "9. Please confirm\n10.\nPlease clarify." flagged line 2.
        for first, lone in (("9.", "10."), ("9)", "10)"), ("  9.", "  10."), ("1)", "2)")):
            for suffix in ("", " ", "\t"):
                with self.subTest(first=first, lone=lone, suffix=suffix):
                    text = f"{first} Please confirm\n{lone}{suffix}\nPlease clarify."
                    self.assertEqual(lint_cites.lint(text, set()), [])
        # A chain of lone ordinals each follows the item before it.
        self.assertEqual(lint_cites.lint("9. Please confirm\n10.\nPlease clarify\n11.\nThanks", set()), [])
        # The lone-marker item still reports its own unsourced count, on its own line.
        self.assertEqual(lint_cites.lint("9. Please confirm\n10.\nWe received 12 documents", set()), [(3, C4)])
        # UNSTICK witness controls: inline items and a real count inside an item.
        self.assertEqual(lint_cites.lint("9. Please confirm\n10. Please clarify.", set()), [])
        self.assertEqual(lint_cites.lint("9. We saw 24 cameras\n10.\nPlease clarify.", set()), [(1, C4)])

    def test_successor_without_clear_item_text_stays_a_fact(self):
        # A successor alone is also how a wrapped count can look. Neither an
        # empty item nor ordinary continuation text resolves that ambiguity.
        for delimiter in (".", ")"):
            for suffix in ("", " ", "\t"):
                for following in ("", "\n\nPlease clarify.", "\n11. Please clarify.", "\ndocuments arrived later."):
                    with self.subTest(delimiter=delimiter, suffix=suffix, following=following):
                        text = f"9{delimiter} We received\n10{delimiter}{suffix}{following}"
                        self.assertEqual(lint_cites.lint(text, set()), [(2, C4)])

    def test_oversized_ordinals_preserve_list_and_citation_boundaries(self):
        # int() raises on long decimal input. A real successor still delimits
        # the citation; a non-successor must remain an unsourced fact.
        first = "9" * 5000
        successor = "1" + "0" * 5000
        text = f"{first}. See Gov. Code § 7922.000\n{successor}.\nUNVERIFIED"
        self.assertEqual(lint_cites.lint(text, set()), [(1, "C1_label_missing")])
        text = f"{first}. Please confirm\n{successor[:-1]}1."
        self.assertEqual(lint_cites.lint(text, set()), [(2, C4)])

    def test_next_ordinal_retains_decimal_and_leading_zero_support(self):
        # String comparison alone would reject successors with mixed decimal
        # digit scripts or zero padding that the prior int() accepted.
        text = "٠٠٩) Please confirm\n０１０)\nPlease clarify."
        self.assertEqual(lint_cites.lint(text, set()), [])

    def test_lone_number_without_list_evidence_stays_a_fact(self):
        # Nonconsecutive, mixed-delimiter, plain-text and month-wrapped numbers are not markers
        # (after "Mar." the sentence split reports the number on its own line, still as a fact).
        for text, line in (("1. We received\n12.", 2), ("9. We received\n12.", 2),
                           ("9. We received\n10)", 2), ("9) We received\n10.", 2),
                           ("We received\n10.", 2),
                           ("9. Sent on March\n10.", 1), ("9) Sent on Mar.\n10)", 2),
                           ("We wrote in March.\n12.", 2)):
            for suffix in ("", " ", "\t"):
                with self.subTest(text=text, suffix=suffix):
                    self.assertEqual(lint_cites.lint(text + suffix, set()), [(line, C4)])

    def test_citation_labels_stay_with_their_own_item(self):
        # C1/C2 isolation: a label after a lone next ordinal does not label the earlier citation.
        text = "9. See Gov. Code § 7922.000\n10.\nUNVERIFIED"
        self.assertEqual(lint_cites.lint(text, set()), [(1, "C1_label_missing")])
        text = "9. See Gov. Code § 7922.000 UNVERIFIED\n10.\nPlease clarify."
        self.assertEqual(lint_cites.lint(text, set()), [])

    def test_non_marker_numbers_remain_facts(self):
        # Neither decimals nor marker lookalikes (including wrapped dates) are prefixes.
        for text in ("12.5 was the reading.", "12)without a space", "See item 12. Please confirm.",
                     "The letter was sent March\n12."):
            with self.subTest(text=text):
                self.assertEqual(lint_cites.lint(text, set()), [(1, C4)])
