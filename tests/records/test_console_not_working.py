"""Home's "Not working yet" (AGE-894): every pipeline step that does not run for real yet, once, in plain words
(AGE-3184): its name, what happens next and who does it, stopped steps first, from the same go-live ledger /golive
reads; a fault is unknown, never "all working". Synthetic ledger rows only."""
import unittest
from unittest import mock

from campaign_tool.records import console_not_working as nw
from tests.records.test_console_copy import banned_words


def row(stage, state, next_kind, pipeline=True, live=None):
    return {"stage": stage, "label": "Label " + stage, "pipeline": pipeline, "state": state, "next": next_kind,
            "live": live or {"status": "missing"}, "rehearsed": {}, "gate": {}}


class NotWorking(unittest.TestCase):
    def load(self, rows):
        with mock.patch.object(nw.golive_ledger, "build", return_value=rows), \
                mock.patch("campaign_tool.records.console_page_golive._reports", return_value=[]), \
                mock.patch.object(nw.golive_evidence, "load", return_value=[]):
            return nw.load("/runtime/target/run-report.json")

    def test_lists_each_step_once_in_plain_words_stopped_first(self):
        state = self.load([
            row("1", "LIVE", None), row("4", "REHEARSED", "gate"), row("13", "REHEARSED", "live",
                                                                      live={"status": "missing", "reason": "AGGREGATE_ONLY"}),
            row("16", "BLOCKED", "gate"), row("17", "BUILT", "rehearsal"), row("A3", "REHEARSED", "gate", pipeline=False)])
        self.assertEqual(state["total"], 5)
        # A stopped step leads, wherever it sits in the catalogue; the rest keep catalogue order.
        self.assertEqual([(r["stage"], r["who"]) for r in state["rows"]],
                         [("16", "the team"), ("4", "the team"), ("13", "the system"), ("17", "the team")])
        self.assertEqual([r["reason"] for r in state["rows"]],
                         [nw.REASONS["blocked"], nw.REASONS["gate"], nw.REASONS["output"], nw.REASONS["rehearsal"]])
        html = nw.render(state)
        self.assertNotIn("of 5", html)  # a list of what does not work, never a progress count
        self.assertIn("<li><strong>Findings</strong><span>Stopped: a practice run or check failed.</span>"
                      '<span class="muted">Who: the team.</span></li></ul>'
                      # The steps that neither stopped nor wait for G fold into one line (G 12-12: details collapsed).
                      '<details><summary>Other steps not running yet\u00a0·\u00a03</summary><ul class="stage-list" '
                      'role="list"><li><strong>Downloading from agency portals</strong><span>Next: a check before it '
                      'goes live.</span>',
                      html)
        self.assertNotIn("Nothing here needs you", html)
        self.assertIn("<strong>Reply drafts for your approval</strong><span>Next: a real run that produces a result."
                      '</span><span class="muted">Who: the system.</span>', html)
        # No stage numbers, ledger states, ledger labels or old jargon on Home.
        for old in ("Stage ", "Label ", "BLOCKED", "REHEARSED", "Owner", "operator", "pipeline", "go-live", "A3"):
            self.assertNotIn(old, html)
        self.assertEqual(banned_words(html), [])
        self.assertNotIn('href="/golive"', html)
        self.assertNotIn("<form", html)

    def test_a_step_waiting_for_g_says_you(self):
        state = self.load([row("1", "REHEARSED", "live"), row("A4", "REHEARSED", "gate", pipeline=False)])
        self.assertEqual([(r["name"], r["who"]) for r in state["rows"]], [("Sending requests", "you")])
        html = nw.render(state)
        self.assertIn('<section id="not-working"><h2>Not working yet</h2><ul class="stage-list" role="list"><li>'
                      '<strong>Sending requests</strong><span>Next: its first real run.</span>'
                      '<span class="muted">Who: you.</span></li></ul></section>', html)
        self.assertNotIn("<details", html)

    def test_nothing_stopped_or_waiting_for_g_folds_the_whole_list(self):
        html = nw.render(self.load([row("4", "REHEARSED", "gate"), row("17", "BUILT", "rehearsal")]))
        self.assertIn('<h2>Not working yet</h2><p>Nothing here needs you.</p><details><summary>Steps not running yet'
                      '\u00a0·\u00a02</summary>', html)
        self.assertEqual(html.count("<li>"), 2)
        self.assertEqual(banned_words(html), [])

    def test_all_live_says_so_once_without_the_not_working_heading(self):
        # AGE-3184 live 12-17 (engine c944bd44): Home read "Not working yet" over "Everything runs for real.", a heading
        # that said the opposite of its only line. When every step runs, the section is that one plain fact.
        html = nw.render(self.load([row("1", "LIVE", None), row("A4", "REHEARSED", "gate", pipeline=False)]))
        self.assertEqual(html, '<section id="not-working"><h2>Everything runs for real</h2></section>')
        self.assertEqual(banned_words(html), [])
        # One step left keeps the heading and the list.
        html = nw.render(self.load([row("1", "LIVE", None), row("4", "REHEARSED", "gate")]))
        self.assertIn("<h2>Not working yet</h2>", html)
        self.assertNotIn("Everything runs for real", html)

    def test_all_live_and_unknown_states(self):
        self.assertIn("<h2>Everything runs for real</h2>", nw.render(self.load([row("1", "LIVE", None)])))
        self.assertEqual(nw.load(None), {"state": "unavailable", "code": "golive_not_configured"})
        self.assertEqual(nw.load("/runtime/target/other.json")["state"], "unavailable")
        # AGE-3184: one plain sentence under the heading; the heading is not repeated as a "Not working yet: unknown." label.
        html = nw.render(nw.load(None))
        self.assertIn('<p role="status">We cannot tell which steps are not working yet. This console does not record '
                      'their progress.</p>', html)
        self.assertEqual(html.count("Not working yet"), 1)
        self.assertNotIn("unknown", html)
        with mock.patch("campaign_tool.records.console_page_golive._reports", side_effect=OSError("private detail")):
            state = nw.load("/runtime/target/run-report.json")
        self.assertEqual(state, {"state": "unavailable", "code": "golive_unreadable"})
        for state in (state, {}, {"state": "unavailable", "code": "<odd>"}):
            html = nw.render(state)
            self.assertIn('<p role="status">We could not read which steps are not working yet. This does not mean '
                          'that everything works.</p>', html)
            self.assertEqual(html.count("Not working yet"), 1)
            self.assertNotIn("Everything runs for real", html)
            self.assertNotIn("private detail", html)
            self.assertNotIn("<odd>", html)
            self.assertEqual(banned_words(html), [])


if __name__ == "__main__":
    unittest.main()
