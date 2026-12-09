"""AGE-2432: a first message tie filed on G's batch approval (no per-item signature); outbound approvals keep the signature."""
import hashlib
import json
import unittest
from unittest import mock

from campaign_tool.records import approval_queue as aq, console_apply, draft_templates
from tests.records import test_message_link_choice_binding as _b

REF = "AGE-2095#a6f2839a-57c6-4d9a-986f-6dc0953d00f3"
ACTOR = "model opus-5.5 DeFlock owner on G delegation AGE-2095"


def entry(ident, choice, name="d1", revision=0, value=REF, action=aq.DELEGATED_TIE):
    return {"entry_id": hashlib.sha256(name.encode()).hexdigest(), "action": action, "target_id": ident,
            "revision_seen": revision, "value": value, "actor": ACTOR, "choice": choice}


class DelegatedTie(unittest.TestCase):
    B = _b.Binding
    setUp0, setUp, private, document, enroll, tree, stage = (B.setUp0, B.setUp, B.private, B.document, B.enroll, B.tree,
                                                             B.stage)
    outcomes, run_outputs, server, row, post, tie, sign, links = (B.outcomes, B.run_outputs, B.server, B.row, B.post, B.tie,
                                                                  B.sign, B.links)

    def test_batch_approval_files_the_chosen_tie_once(self):
        ident = self.tie()
        self.assertEqual(console_apply.outcome(self.project, entry(ident, "req-a")), "APPLIED")
        row = self.row()
        self.assertEqual((row["status"], row["approved_choice"], row["approved_by"]), ("approved", "req-a", ACTOR))
        self.assertEqual(row["approval_evidence"], {"revision": 0, "project": aq._project_id(self.project), "delegation": REF})
        self.assertNotIn("approval_unverified", row)
        (line,) = self.links.read_text().splitlines()
        self.assertEqual((json.loads(line)["request_id"], json.loads(line)["actor"]), ("req-a", ACTOR))
        before = self.links.read_bytes()
        self.assertEqual(console_apply.outcome(self.project, entry(ident, "req-a")), "APPLIED")  # exact replay: no-op
        self.assertEqual(self.links.read_bytes(), before)
        self.assertEqual(console_apply.outcome(self.project, entry(ident, "req-b", name="d2", revision=1)), "INVALID_TRANSITION")
        self.assertEqual(self.links.read_bytes(), before)
        with self.assertRaises(aq.ApprovalQueueError) as caught:  # a later typed signature cannot re-approve it either
            aq.approve(self.project, ident, {"kind": "ssh", "signature": self.sign(ident, "req-b")}, choice="req-b")
        self.assertEqual(caught.exception.code, "invalid_transition")

    def test_refusals_write_nothing(self):
        ident = self.tie()
        before = self.tree()
        for bad, want in ((entry(ident, "req-a", value="approval all"), "REFUSED delegation_invalid"),
                          (entry(ident, "req-a", value="AGE-2095#a6f2839a"), "REFUSED delegation_invalid"),
                          (entry(ident, "req-a", revision=1), "STALE_REVISION")):
            self.assertEqual(console_apply.outcome(self.project, bad), want)
        for choice in ("req-x", None):
            self.assertNotEqual(console_apply.outcome(self.project, entry(ident, choice)), "APPLIED")
        self.assertEqual((self.tree(), self.row()["status"], self.links.exists()), (before, "pending", False))

    def test_drafts_and_letters_still_need_the_signature(self):
        self.tie()
        draft = aq.add_draft(self.project, item_id="item-1", kind=draft_templates.KINDS[0], agency_id="caltrans",
                             request_id="req-a", body="Hello", evidence={}, source_run_id="run-1")
        self.assertEqual(console_apply.outcome(self.project, entry(draft["id"], None)), "INVALID_TRANSITION")
        self.assertEqual(console_apply.outcome(self.project, entry(draft["id"], "req-a", name="d2")), "INVALID_TRANSITION")
        self.assertEqual(next(r for r in aq.load_queue(self.project) if r["id"] == draft["id"])["status"], "pending")

    def test_a_forged_choice_in_the_queue_never_materializes(self):
        ident = self.tie()
        grant = {"reference": REF, "project": aq._project_id(self.project), "revision": 0, "choice": "req-x"}
        with aq._Store(self.project, True) as store:
            store.append([aq._event(aq.DELEGATED_TIE, ident, 1, ACTOR, delegation=grant)])
        row = self.row()
        self.assertEqual((row["status"], row["approval_unverified"]), ("pending", "untrusted"))
        self.assertEqual(console_apply.outcome(self.project, entry(ident, "req-a", revision=1)), "INVALID_TRANSITION")
        self.assertFalse(self.links.exists())

    def test_interrupted_apply_appends_the_link_on_replay(self):
        ident = self.tie()
        first = entry(ident, "req-a")
        with mock.patch.object(console_apply, "_append_link", side_effect=OSError("synthetic")):
            self.assertIsNone(console_apply.settle(self.project, first, {}))  # tie recorded, link append failed
        self.assertEqual((self.row()["status"], self.links.exists()), ("approved", False))
        intents = console_apply.ledger(self.project)[1]
        self.assertEqual(console_apply.settle(self.project, entry(ident, "req-b", name="other", revision=1), intents), "INVALID_TRANSITION")
        self.assertFalse(self.links.exists())
        self.assertEqual(console_apply.settle(self.project, first, intents), "APPLIED")
        (line,) = self.links.read_text().splitlines()
        self.assertEqual(json.loads(line)["request_id"], "req-a")


if __name__ == "__main__":
    unittest.main()
