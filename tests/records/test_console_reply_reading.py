"""The computer's reading of an agency's reply, beside a letter, in plain words (AGE-3184; G 12-12: no codes, run
names or internal labels in what G reads; internals only behind a details box).

Contract: the review page states the reading for the letter's own request as short sentences (what they sent, held
back, said they have no records for, or left unclear, by ask number; any warning; the likely next letter), with
the raw reading (run, state, flag and route codes) whole in a closed Technical details box. With no reading for the
request the page makes no claim. The believable bugs: a code such as "open_tier1" or "partial_production", or a run
name, back in the words G reads; a new value in the reading's fixed vocabulary shown raw; another request's reading
shown beside this letter.
"""
import re

from campaign_tool.records import console_followups as cf
from campaign_tool.records.outcomes import response_items
from tests.records.test_console_copy import banned_words, visible_text
from tests.records.test_console_followups import ASK_SENTINEL, MIXED, WITHHELD, write_run
from tests.records.test_console_model import RUN
from tests.records.test_console_snapshot import Panel

MIXED_WORDS = ["They sent records for ask 1.", "They held back records for ask 2.",
               "They said they have no records for ask 3 (logs or audits).",
               "They said they have no records for ask 4.",
               "We could not tell from their reply whether they answered ask 5."]


class ReplyReading(Panel):
    REQUESTS = [("caltrans", "req-1", "led-1", MIXED), ("caltrans", "req-2", "led-2", WITHHELD)]

    def setUp(self):
        super().setUp()
        write_run(self.live, self.REQUESTS)

    def test_every_value_of_the_fixed_vocabulary_has_plain_words(self):
        self.assertEqual(set(cf.STATE_WORDS), cf.STATES)
        self.assertEqual(set(cf.FLAG_WORDS), cf.FLAGS)
        self.assertEqual(set(cf.PATTERN_WORDS), cf.PATTERNS)
        self.assertEqual(set(g for g, _ in cf.GROUP_WORDS), set(cf.GROUPS))
        words = [*cf.STATE_WORDS.values(), *cf.FLAG_WORDS.values(), *cf.PATTERN_WORDS.values(),
                 *(w % "asks 1 and 2" for _, w in cf.GROUP_WORDS)]
        self.assertEqual(banned_words("<p>%s</p>" % " ".join(words)), [])

    def test_sentences_for_one_request_and_none_without_a_reading(self):
        reading = cf.read(self.live, RUN)
        mixed = cf.plain(reading, "caltrans", "req-1")
        self.assertEqual(mixed[:5], MIXED_WORDS)  # the state only sums these up, so it is not said again
        self.assertNotIn(cf.FLAG_WORDS["audit_items_no_records"], mixed)  # said by the logs-or-audits line
        held = cf.plain(reading, "caltrans", "req-2")
        self.assertEqual(held[0], "They held back records for ask 1.")
        self.assertNotIn("They sent records for ask 1.", held)  # never the other request's reading
        self.assertEqual(cf.plain(reading, "caltrans", "req-2", ledger_request_id="led-2"), held)
        for missing in (cf.plain(reading, "caltrans", "req-9"), cf.plain(None, "caltrans", "req-1"),
                        cf.plain({"state": "not_in_export"}, "caltrans", "req-1"), cf.plain(cf.unavailable(RUN),
                                                                                           "caltrans", "req-1")):
            self.assertIsNone(missing)
        older = cf.plain(reading, "caltrans", "req-1", draft_run_id="run_20260101T000000Z_00000000")
        self.assertEqual(older[-1], "This letter was written from an older update of our records.")
        self.assertNotIn(older[-1], cf.plain(reading, "caltrans", "req-1", draft_run_id=RUN))
        for lines in (mixed, held, older):
            self.assertEqual(banned_words("<p>%s</p>" % " ".join(lines)), [])

    def test_mixed_signals_never_read_as_no_answer(self):
        # Terra RETURN on #2356: a reply that both sends and withholds the same ask is rated "unclear" by the real
        # classifier and lands in the not-answered group; the words must keep that doubt, never "not answered".
        text = "The search logs are attached. The search logs are withheld in full."
        rating, _, flags = response_items._rate(response_items.content_words("Search logs"), [("item-1", [(1, text)])])
        self.assertEqual((rating, flags), ("unclear", ["conflicting_cues:withheld+answered"]))
        live = self.live / "conflict"
        write_run(live, [("caltrans", "req-1", "led-1", [("Search logs " + ASK_SENTINEL, rating)])])
        lines = cf.plain(cf.read(live, RUN), "caltrans", "req-1")
        self.assertIn("We could not tell from their reply whether they answered ask 1.", lines)
        self.assertFalse([line for line in lines if "not answered" in line or "have not" in line], lines)
        self.assertEqual(banned_words("<p>%s</p>" % " ".join(lines)), [])

    def test_an_unchecked_reply_or_a_new_code_is_never_shown_raw(self):
        reading = cf.read(self.live, RUN)
        row = next(r for r in reading["requests"] if r["request_id"] == "req-1")
        row.update(state_source="unavailable", display_state=None, flags=None, item_needs=None)
        self.assertEqual(cf.plain(reading, "caltrans", "req-1")[0], cf.FLAG_WORDS["items_not_rated"])
        reading = cf.read(self.live, RUN)
        row = next(r for r in reading["requests"] if r["request_id"] == "req-1")
        row.update(display_state="brand_new_state", flags=["brand_new_flag"], pattern="brand_new_pattern")
        lines = cf.plain(reading, "caltrans", "req-1")
        self.assertEqual(lines, MIXED_WORDS)  # an unknown value adds no line and no code
        self.assertNotIn("brand_new", " ".join(lines))

    def test_review_page_reads_in_plain_words_with_the_raw_reading_closed(self):
        self.make_export()
        self.up()
        page = self.get("/review?id=" + self.pending_id)
        section = re.search(r'<section class="reply-reading">.*?</details></section>', page, re.S).group(0)
        shown = visible_text(section)
        self.assertIn("Their reply, as our computer reads it", shown)
        for line in MIXED_WORDS:
            self.assertIn(line, shown)
        self.assertIn("A computer reading, not a legal finding.", shown)
        self.assertEqual(banned_words(section), [])
        raw = section.split('<details class="tech"><summary>Technical details</summary>', 1)[1]
        self.assertIn(cf.LABEL, raw)
        self.assertIn("Asks withheld</dt><dd>2<", raw)  # the raw reading is whole, only closed
        for code in ("withheld", "audit_items_no_records", RUN):
            self.assertNotIn(code, shown)
        self.assertEqual(page.count('class="reply-reading"'), 1)

    def test_review_page_without_a_reading_makes_no_claim(self):
        self.make_export(RUN, lambda dest: (dest / "console-model" / "followup-reading.json").unlink())
        self.up()
        page = self.get("/review?id=" + self.pending_id)
        self.assertNotIn('class="reply-reading"', page)
        self.assertNotIn("Their reply, as our computer reads it", page)
        fold = page.split('<details class="tech"><summary>Computer reading of their reply: not available</summary>',
                          1)[1]
        self.assertIn(cf.NOT_IN_EXPORT, fold.split("</details>", 1)[0])
        self.assertNotIn(cf.LABEL, visible_text(page))

    def test_review_page_with_no_entry_for_this_request_shows_nothing(self):
        # AGE-3184 live census 12-15: a new records request read "Computer reading of their reply: not available".
        # Contract: when the reading loaded and has no entry at all for the letter's request, the page says nothing
        # about a reply, open or closed. One fact changes: the reading holds only the other request (req-2), while
        # the letter is for req-1; that request's reading is never shown beside this letter.
        write_run(self.live, [("caltrans", "req-2", "led-2", WITHHELD)])
        self.make_export()
        self.up()
        page = self.get("/review?id=" + self.pending_id)
        for gone in ("Computer reading of their reply", cf.LABEL, 'class="reply-reading"', "Reading: unknown",
                     "They held back records"):
            self.assertNotIn(gone, page)
        # Nearest allowed results stay: a missing reading keeps its closed box (test above), and two entries for one
        # request are not "no entry", so the box would keep what the computer could not settle.
        reading = cf.read(self.live, RUN)
        self.assertTrue(cf.no_entry(reading, "caltrans", "req-1"))
        self.assertFalse(cf.no_entry(reading, "caltrans", "req-2"))
        self.assertFalse(cf.no_entry(reading, "caltrans", "led-2"))  # the ledger's own name for that request
        twice = dict(reading, requests=reading["requests"] * 2)
        self.assertIsNone(cf.find(twice, "caltrans", "req-2"))
        self.assertFalse(cf.no_entry(twice, "caltrans", "req-2"))
        for not_loaded in (None, {"state": "not_in_export"}, cf.unavailable(RUN), dict(reading, requests=None)):
            self.assertFalse(cf.no_entry(not_loaded, "caltrans", "req-1"))
