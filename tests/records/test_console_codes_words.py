"""AGE-3184: every run message the console shows is in plain words (console_codes.CODES).

The sentences appear on the Automation, Run and Health pages. The copy check flags codes; this adds the internal words
these messages used to carry (ledger, adoption, extraction, stage, gate, OCR, MIME, allowlist, sandbox, dry run).
"""
import re
import unittest

from campaign_tool.records import console_codes as codes
from tests.records.test_console_copy import banned_words

INTERNAL = re.compile(r"\b(?:ledger|adopt\w*|extract\w*|stages?|gates?|OCR|MIME|allow-?list\w*|sandbox|dry[- ]run|"
                      r"(?:this|the|a|later) run|run's|runner|operator|engine|binding|receipts?|manifest|parse[rd]?|decoder|payload|workbook|"
                      r"preserv\w*|backend|notification|config\w*|RFC\s?822|disposition|container)\b", re.I)


class PlainRunMessages(unittest.TestCase):
    def test_every_message_is_a_short_plain_sentence(self):
        for code, sentence in codes.CODES.items():
            with self.subTest(code=code):
                self.assertEqual(banned_words("<p>%s</p>" % sentence), [])
                self.assertEqual(INTERNAL.findall(sentence), [])
                self.assertRegex(sentence, r"^[A-Z].*[.)]$")
                self.assertLessEqual(len(sentence), 170)

    def test_checker_flags_the_old_words(self):
        # The old sentences, as the live Automation page showed them on 12-14 (fails if the checker stops seeing them).
        for old in ("Some messages could not be adopted and were recorded as known gaps.",
                    "No ledger backup was needed because nothing was going to be written.",
                    "A document was refused by the extraction rules.",
                    "This stage is switched off for this run."):
            with self.subTest(old=old):
                self.assertTrue(INTERNAL.findall(old))

    def test_plain_and_explain_keep_their_shape(self):
        # plain() never shows a code; explain() keeps the code for Technical details and never echoes an unsafe one.
        self.assertEqual(codes.plain("ADOPTION_CODED_GAPS"), codes.CODES["ADOPTION_CODED_GAPS"])
        self.assertEqual(codes.plain("NOTIFY_SOMETHING_NEW"), codes.CODES["NOTIFY_FAILED"])
        self.assertNotIn("ZZZ_NEW", codes.plain("ZZZ_NEW"))
        self.assertEqual(codes.explain("ZZZ_NEW"), "ZZZ_NEW: %s" % codes.NO_DESCRIPTION)
        self.assertEqual(codes.explain("<b>"), "Unrecognised code: %s" % codes.NO_DESCRIPTION)


if __name__ == "__main__":
    unittest.main()
