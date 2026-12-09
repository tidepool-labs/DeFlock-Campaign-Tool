"""AGE-2432: the first message ties of ONE batch G approved in one message, filed without a per-item signature.
Outbound approvals keep the signature; a changed item refuses the whole batch; an older reader still reads the queue."""
import hashlib
import unittest
from unittest import mock

from campaign_tool.records import approval_queue as aq, console_apply, draft_templates
from campaign_tool.records.outcomes import unmatched
from tests.records import test_message_link_choice_binding as _b

REF = "AGE-2095#a6f2839a-57c6-4d9a-986f-6dc0953d00f3"
OTHER_REF = "AGE-2095#892c8261-8bb0-459d-9b62-e5f6fcd2f3da"
ACTOR = "model opus-5.5 DeFlock owner on G delegation AGE-2095"
MESSAGE_B = "b" * 64


def item(row, choice, revision=None, item_id=None):
    return {"id": row["id"], "item_id": item_id or row["item_id"], "revision": row["revision"] if revision is None else revision,
            "choice": choice}


def batch(items, reference=REF, name="b1"):
    value = aq._canon({"reference": reference, "items": items})
    return {"entry_id": hashlib.sha256(name.encode()).hexdigest(), "action": aq.TIE_BATCH,
            "target_id": hashlib.sha256(value.encode()).hexdigest(), "revision_seen": None, "value": value, "actor": ACTOR}


class DelegatedTies(unittest.TestCase):
    B = _b.Binding
    setUp0, setUp, private, document, enroll, tree, stage = (B.setUp0, B.setUp, B.private, B.document, B.enroll, B.tree,
                                                             B.stage)
    outcomes, run_outputs, server, row, post, tie, sign, links = (B.outcomes, B.run_outputs, B.server, B.row, B.post, B.tie,
                                                                  B.sign, B.links)

    def rows(self):
        return {r["id"]: r for r in aq.load_queue(self.project)}

    def two_ties(self):
        ident = self.tie()
        a = self.rows()[ident]
        b = aq.add_draft(self.project, item_id=MESSAGE_B, kind=draft_templates.MESSAGE_LINK, agency_id="caltrans",
                         request_id="unmatched", body="Tie this message?", source_run_id="run-2",
                         evidence={"candidates": [{"agency_id": "caltrans", "request_id": "req-a"}]})
        return a, b

    def linked(self):
        return {sha: row["request_id"] for sha, row in unmatched.current_link_rows(self.project)[0].items()}

    def test_files_exactly_the_batch_items_once(self):
        a, b = self.two_ties()
        first = batch([item(a, "req-a")])
        self.assertEqual(console_apply.outcome(self.project, first), "APPLIED")
        rows = self.rows()
        self.assertEqual((rows[a["id"]]["status"], rows[a["id"]]["approved_choice"], rows[a["id"]]["approved_by"]),
                         ("approved", "req-a", ACTOR))
        self.assertEqual(rows[a["id"]]["approval_evidence"], {"revision": 0, "project": aq._project_id(self.project),
                                                              "delegation": REF, "batch_sha256": first["target_id"]})
        self.assertEqual(rows[b["id"]]["status"], "pending")  # not in the batch: untouched
        self.assertEqual(self.linked(), {a["item_id"]: "req-a"})
        before = self.links.read_bytes()
        self.assertEqual(console_apply.outcome(self.project, first), "APPLIED")  # exact replay files nothing
        self.assertEqual(self.links.read_bytes(), before)
        # the same approval reference cannot carry a second, different batch (another item or another choice)
        self.assertEqual(console_apply.outcome(self.project, batch([item(b, "req-a")], name="b2")), "REFUSED delegation_reused")
        self.assertEqual(console_apply.outcome(self.project, batch([item(a, "req-b")], name="b3")), "REFUSED delegation_reused")
        self.assertEqual((self.rows()[b["id"]]["status"], self.links.read_bytes()), ("pending", before))
        with self.assertRaises(aq.ApprovalQueueError) as caught:  # nor can a later signature re-approve it
            aq.approve(self.project, a["id"], {"kind": "ssh", "signature": self.sign(a["id"], "req-b")}, choice="req-b")
        self.assertEqual(caught.exception.code, "invalid_transition")

    def test_any_changed_or_bad_item_refuses_the_whole_batch(self):
        a, b = self.two_ties()
        draft = aq.add_draft(self.project, item_id="item-1", kind=draft_templates.KINDS[0], agency_id="caltrans",
                             request_id="req-a", body="Hello", evidence={}, source_run_id="run-1")
        before = self.tree()
        cases = (([item(a, "req-a"), item(b, "req-a", revision=1)], "STALE_REVISION"),
                 ([item(a, "req-a"), item(b, "req-a", item_id="c" * 64)], "STALE_REVISION"),
                 ([item(a, "req-a"), item(b, "req-x")], "REFUSED message_link_choice"),
                 ([item(a, "req-a"), {"id": draft["id"], "item_id": "d" * 64, "revision": 0, "choice": "req-a"}],
                  "INVALID_TRANSITION"))  # a draft or letter is never approved this way
        for n, (items, want) in enumerate(cases):
            self.assertEqual(console_apply.outcome(self.project, batch(items, reference=OTHER_REF, name="c%d" % n)), want)
        bad = batch([item(a, "req-a")])
        for broken in ({**bad, "target_id": "0" * 64}, {**bad, "value": bad["value"].replace(":", ": ", 1)},
                       batch([item(a, "req-a")], reference="approval all")):
            self.assertEqual(console_apply.outcome(self.project, broken), "REFUSED delegation_invalid")
        self.assertEqual((self.tree(), self.links.exists()), (before, False))
        self.assertEqual({r["status"] for r in self.rows().values()}, {"pending"})

    def test_an_existing_link_to_another_request_keeps_the_row_pending(self):
        a, _ = self.two_ties()
        unmatched.append_link(self.project, a["item_id"], "caltrans", "req-b", "operator")
        before = self.tree()
        self.assertEqual(console_apply.outcome(self.project, batch([item(a, "req-a")])), "REFUSED message_link_conflict")
        self.assertEqual(self.tree(), before)
        row = self.rows()[a["id"]]
        self.assertEqual((row["status"], row.get("approval_unverified"), self.linked()),
                         ("pending", None, {a["item_id"]: "req-b"}))

    def test_interrupted_after_the_link_finishes_on_replay(self):
        a, b = self.two_ties()
        entry = batch([item(a, "req-a"), item(b, "req-a")])
        with mock.patch.object(aq._Store, "append", side_effect=OSError("synthetic")):
            self.assertIsNone(console_apply.outcome(self.project, entry))  # transient: left for the next run
        self.assertEqual(self.linked(), {a["item_id"]: "req-a"})  # the first link landed, its approval did not
        self.assertEqual(self.rows()[a["id"]]["status"], "pending")
        self.assertEqual(console_apply.outcome(self.project, entry), "APPLIED")
        self.assertEqual(self.linked(), {a["item_id"]: "req-a", MESSAGE_B: "req-a"})
        self.assertEqual({self.rows()[k]["status"] for k in (a["id"], b["id"])}, {"approved"})

    def test_an_older_reader_still_reads_the_queue(self):
        a, _ = self.two_ties()
        self.assertEqual(console_apply.outcome(self.project, batch([item(a, "req-a")])), "APPLIED")
        links = self.links.read_bytes()
        with mock.patch.object(aq, "DELEGATION", "pre-AGE-2432"):  # the fold before this change: a signature check only
            row = self.rows()[a["id"]]
        self.assertEqual((row["status"], row["approval_unverified"]), ("pending", "untrusted"))
        self.assertEqual(self.links.read_bytes(), links)  # the filed link stays
        self.assertEqual(self.rows()[a["id"]]["status"], "approved")  # switching forward again

    def test_a_forged_choice_never_materializes(self):
        a, _ = self.two_ties()
        proof = {"signed_revision": 0, "project": aq._project_id(self.project), "principal": ACTOR, "signature": "",
                 "choice": "req-x", aq.DELEGATION: {"reference": REF, "batch_sha256": "e" * 64}}
        with aq._Store(self.project, True) as store:
            store.append([aq._event("approve", a["id"], 1, ACTOR, approval=proof)])
        row = self.rows()[a["id"]]
        self.assertEqual((row["status"], row["approval_unverified"]), ("pending", "untrusted"))
        self.assertFalse(self.links.exists())


if __name__ == "__main__":
    unittest.main()
