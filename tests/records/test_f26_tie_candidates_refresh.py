"""A later outputs run refreshes only a still-pending ordinary message tie."""
import json
from unittest.mock import patch

from campaign_tool.records import approval_queue as aq, console_export, run_stages
from campaign_tool.records.ledger import store
from tests.records import test_outcome_unmatched as _um


class TieCandidatesRefresh(_um.UnmatchedTests):
    def setUp(self):
        super().setUp()
        with store.ledger(self.database) as con:
            con.execute("DELETE FROM requests WHERE agency_id='caltrans'")
            con.commit()

    def seed(self):
        with store.ledger(self.database) as con:
            for rid, when in (("req-a", "2041-01-01"), ("req-b", "2041-01-05")):
                con.execute("INSERT INTO requests VALUES(?,?,?,?,?,?,?,?)", (rid, "caltrans", rid, when, None, None, None, "open"))
            con.commit()

    def payloads(self):
        return console_export._model_queue(self.project, 0)["link_payloads"]

    def test_recandidate_revision_makes_the_tie_selectable(self):
        # A frozen queue row can disagree with the fresh unmatched report after ledger import.
        code, out = self.run_outputs()
        self.assertEqual((code, out["draft_queue_counts"]["message_links"]), (0, 1))
        row = self.row()
        ident = row["id"]
        self.assertEqual(row["evidence"]["candidates"], [])
        self.assertEqual(self.payloads(), {ident: {}})
        with self.assertRaises(aq.ApprovalQueueError):
            aq.approval_payload(self.project, ident, choice="req-b")

        self.seed()
        code, out = self.run_outputs("after-seed")
        self.assertEqual(code, 0)
        report = json.loads((self.outcomes("after-seed") / "unmatched-messages.json").read_text())
        (entry,) = report["messages"]
        self.assertEqual([c["request_id"] for c in entry["candidates"]], ["req-b", "req-a"])
        row = self.row()
        self.assertEqual((row["id"], row["status"], row["revision"]), (ident, "pending", 1))
        self.assertEqual(row["actor"], aq.PIPELINE_ACTOR)
        self.assertEqual(row["evidence"]["candidates"], entry["candidates"])
        hist = aq.history(self.project, ident)
        self.assertIn("No candidate request was found", hist["original"]["body"])
        self.assertEqual(([e["revision"] for e in hist["edits"]], hist["changed"]), ([1], True))
        self.assertIn("1. request req-b (agency caltrans)", row["body"])
        self.assertEqual(sorted(self.payloads()[ident]), ["req-a", "req-b"])
        self.assertEqual(sorted(out["draft_queue_counts"]), sorted(run_stages.DRAFT_QUEUE_PRODUCERS))
        self.assertEqual(out["draft_queue_counts"]["message_links"], 0)

        # Identical retry must not append; a client still displaying revision 0 must not approve.
        self.assertEqual(self.run_outputs("replay")[0], 0)
        self.assertEqual(self.row()["revision"], 1)
        sig = self.signer.sign(aq.approval_payload(self.project, ident, choice="req-b"))
        with self.assertRaisesRegex(aq.ApprovalQueueError, "stale_revision"):
            aq.approve(self.project, ident, {"kind": "ssh", "signature": sig}, choice="req-b", expected_revision=0)
        self.assertEqual(self.row()["status"], "pending")
        aq.approve(self.project, ident, {"kind": "ssh", "signature": sig}, choice="req-b", expected_revision=1)
        self.assertEqual(self.row()["status"], "approved")
        self.assertEqual(aq.history(self.project, ident)["revision"], 2)

    def test_replay_preserves_approval_recorded_before_link_write(self):
        # If interrupted after signing but before publishing the link, a replay may
        # still see the untied message. Its signed decision must survive unchanged.
        self.seed()
        self.assertEqual(self.run_outputs()[0], 0)
        ident = self.row()["id"]
        sig = self.signer.sign(aq.approval_payload(self.project, ident, choice="req-b"))
        approved = aq.approve(self.project, ident, {"kind": "ssh", "signature": sig}, choice="req-b")
        with store.ledger(self.database) as con:
            con.execute("INSERT INTO requests VALUES(?,?,?,?,?,?,?,?)",
                        ("req-c", "caltrans", "req-c", "2041-01-07", None, None, None, "open"))
            con.commit()
        self.assertEqual(self.run_outputs("after-approved")[0], 0)
        self.assertEqual(self.row(), approved)

    def test_seeded_replay_does_not_recandidate_rejected_tie(self):
        # A queue-level rejection leaves a candidate producer able to replay the item;
        # the terminal-state guard must still win, even with a different candidate set.
        self.assertEqual(self.run_outputs()[0], 0)
        ident = self.row()["id"]
        rejected = aq.reject(self.project, ident, "operator-1", "not a response")
        self.seed()
        with patch.object(aq, "queue_message_links", wraps=aq.queue_message_links) as queue:
            self.assertEqual(self.run_outputs("after-rejection")[0], 0)
        queue.assert_called_once()
        (draft,) = queue.call_args.args[2]
        self.assertTrue(draft["evidence"]["candidates"])
        self.assertEqual(self.row(), rejected)
        self.assertEqual(aq.history(self.project, ident)["edits"], [])


# Reuse the synthetic setup without rerunning inherited tests against a different fixture.
for _name in vars(_um.UnmatchedTests):
    if _name.startswith("test_"):
        setattr(TieCandidatesRefresh, _name, None)
