"""Home's "Not working yet" (AGE-894): every non-LIVE pipeline stage once, with one plain sentence and its owner, from
the same go-live ledger /golive reads; a fault is unknown, never "all working". Synthetic ledger rows only."""
import unittest
from unittest import mock

from campaign_tool.records import console_not_working as nw


def row(stage, state, next_kind, pipeline=True, live=None):
    return {"stage": stage, "label": "Label " + stage, "pipeline": pipeline, "state": state, "next": next_kind,
            "live": live or {"status": "missing"}, "rehearsed": {}, "gate": {}}


class NotWorking(unittest.TestCase):
    def load(self, rows):
        with mock.patch.object(nw.golive_ledger, "build", return_value=rows), \
                mock.patch("campaign_tool.records.console_page_golive._reports", return_value=[]), \
                mock.patch.object(nw.golive_evidence, "load", return_value=[]):
            return nw.load("/runtime/target/run-report.json")

    def test_lists_each_non_live_pipeline_stage_once_with_reason_and_owner(self):
        state = self.load([
            row("1", "LIVE", None), row("4", "REHEARSED", "gate"), row("13", "REHEARSED", "live",
                                                                      live={"status": "missing", "reason": "AGGREGATE_ONLY"}),
            row("16", "BLOCKED", "gate"), row("17", "BUILT", "rehearsal"), row("A3", "REHEARSED", "gate", pipeline=False)])
        self.assertEqual(state["total"], 5)
        self.assertEqual([(r["stage"], r["owner"]) for r in state["rows"]],
                         [("4", "the operator"), ("13", "the records pipeline"), ("16", "the operator"), ("17", "the operator")])
        self.assertEqual([r["reason"] for r in state["rows"]],
                         [nw.REASONS["gate"], nw.REASONS["output"], nw.REASONS["blocked"], nw.REASONS["rehearsal"]])
        html = nw.render(state)
        self.assertNotIn("of 5", html)  # a list of what does not work, never a progress count
        self.assertIn("<strong>Stage 4 · Label 4</strong><span>Practised; waiting for its go-live check.</span>"
                      '<span class="muted">Owner: the operator</span>', html)
        self.assertNotIn("Stage 1 ", html)
        self.assertNotIn("A3", html)
        self.assertNotIn('href="/golive"', html)
        self.assertNotIn("<form", html)

    def test_all_live_and_unknown_states(self):
        self.assertIn("Every stage is working.", nw.render(self.load([row("1", "LIVE", None)])))
        self.assertEqual(nw.load(None), {"state": "unavailable", "code": "golive_not_configured"})
        self.assertEqual(nw.load("/runtime/target/other.json")["state"], "unavailable")
        with mock.patch("campaign_tool.records.console_page_golive._reports", side_effect=OSError("private detail")):
            state = nw.load("/runtime/target/run-report.json")
        self.assertEqual(state, {"state": "unavailable", "code": "golive_unreadable"})
        for state in (state, {}, {"state": "unavailable", "code": "<odd>"}):
            html = nw.render(state)
            self.assertIn("Not working yet: unknown.", html)
            self.assertNotIn("working.</p>", html)
            self.assertNotIn("private detail", html)
            self.assertNotIn("<odd>", html)


if __name__ == "__main__":
    unittest.main()
