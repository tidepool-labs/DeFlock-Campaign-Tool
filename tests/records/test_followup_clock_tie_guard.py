"""D2: no follow-up draft for a request whose reply may be waiting to be tied. Fictional data only; nothing is sent."""
import contextlib
import hashlib
import io
import json
import unittest
from unittest import mock

from campaign_tool.records import approval_queue as aq
from campaign_tool.records import followup_clock as fc
from campaign_tool.records.ledger import store
from campaign_tool.records.outcomes import unmatched
from tests.records.test_followup_clock import AS_OF, Base, doc, row

RUN = "run-1"
SETTINGS = {"schema": fc.SETTINGS_SCHEMA, "default": {"autonomy": "draft"}}


def sha(label):
    return hashlib.sha256(("FICTIONAL D2 " + label).encode()).hexdigest()


def ledger_row(agency, request, ledger_id):
    return dict(row(agency, request), ledger_request_id=ledger_id)


class PureTieHold(unittest.TestCase):
    settings = {"default": {"autonomy": "draft", "notice_after_days": 10, "silence_after_days": 0}, "agencies": {}}

    def kinds(self, rows, waiting):
        return [(c["agency_key"], c["kind"]) for c in fc.plan(doc(rows), self.settings, [], as_of=AS_OF, waiting=waiting)]

    def test_a_listed_candidate_is_held_others_are_not(self):
        rows = [ledger_row("ag1", "R-1", "r1"), ledger_row("ag2", "R-2", "r2")]
        self.assertEqual(self.kinds(rows, frozenset()), [("ag1", "reminder-no-response"), ("ag2", "reminder-no-response")])
        self.assertEqual(self.kinds(rows, frozenset({("ag1", "r1")})), [("ag2", "reminder-no-response")])
        # the pair must match: the same ledger id under another agency, or another request, holds nothing
        self.assertEqual(len(self.kinds(rows, frozenset({("ag2", "r1"), ("ag1", "r9")}))), 2)
        _, counts = fc._plan(doc(rows), self.settings, [], AS_OF, frozenset({("ag1", "r1")}))
        self.assertEqual(counts["skipped_tie_pending"], 1)

    def test_alias_hold_is_case_insensitive(self):
        # A case or whitespace mismatch must not create a second reminder for the same external reference.
        for ledger_ref, tracker_ref in (("R-1", "r-1"), ("R  1", "R 1"), ("R 1", "R\t1")):
            with self.subTest(ledger_ref=ledger_ref, tracker_ref=tracker_ref):
                rows = [ledger_row("ag1", ledger_ref, "r1"), row("tracker:alternate", tracker_ref)]
                held = []
                drafts, _ = fc._plan(doc(rows), self.settings, [], AS_OF, frozenset(), held)
                self.assertEqual(held, [{"agency_key": "tracker:alternate", "request_id": tracker_ref,
                                         "reason": fc.TRACKER_ALIAS}])
                self.assertEqual([draft["request_id"] for draft in drafts], [ledger_ref])

    def test_unreadable_evidence_holds_every_ledger_request_but_not_a_tracker_only_row(self):
        rows = [ledger_row("ag1", "R-1", "r1"), dict(row("tracker:ag3", "T-3"), ledger_request_id=None), row("ag4", "R-4")]
        self.assertEqual(self.kinds(rows, None), [("tracker:ag3", "reminder-no-response"), ("ag4", "reminder-no-response")])

    def test_status_view_names_the_reason_and_the_default_changes_nothing(self):
        rows = [ledger_row("ag1", "R-1", "r1")]
        held, = fc.reminder_status(doc(rows), self.settings, [], as_of=AS_OF, waiting=frozenset({("ag1", "r1")}))
        self.assertEqual((held["state"], held["reason"]), (None, fc.TIE_PENDING))
        unknown, = fc.reminder_status(doc(rows), self.settings, [], as_of=AS_OF, waiting=None)
        self.assertEqual(unknown["reason"], fc.TIE_EVIDENCE_UNAVAILABLE)
        plain, = fc.reminder_status(doc(rows), self.settings, [], as_of=AS_OF)
        self.assertEqual(plain["reason"], "No reminder draft queued")

    def test_a_recorded_reply_keeps_its_own_reason_first(self):
        rows = [dict(ledger_row("ag1", "R-1", "r1"), answer_arrived={"state": "arrived_unrecorded"})]
        held, = fc.reminder_status(doc(rows), self.settings, [], as_of=AS_OF, waiting=frozenset({("ag1", "r1")}))
        self.assertEqual(held["reason"], fc.RECORD_FIRST)


class QueueTieHold(Base):
    """The real path: a pending tie decision in the approval queue + the ledger -> link-evidence -> the clock."""

    def ledger(self, sender="Desk <notices@records.ag1.example>"):
        database = self.root / "processing-v1" / "ledger.sqlite"
        store.initialize(database)
        with store.ledger(database) as con:
            for agency, host in (("ag1", "records.ag1.example"), ("ag2", "records.ag2.example")):
                con.execute("INSERT INTO agencies VALUES(?,?,?,?)", (agency, agency.upper(), None, host))
            for rid, agency in (("r1", "ag1"), ("r2", "ag2")):
                con.execute("INSERT INTO requests VALUES(?,?,?,?,?,?,?,?)",
                            (rid, agency, "R-" + rid[1:], "2030-01-01", None, None, None, "open"))
            digest = sha("reply")
            con.execute("INSERT INTO originals(sha256,bytes,mime_detected,role,scope,preservation_status,provenance_json) "
                        "VALUES(?,?,?,?,?,?,?)", (digest, 10, "message/rfc822", "synthetic", "in_scope", "verified", "{}"))
            headers = json.dumps({"schema": "verified-eml-headers-v1", "source_original_sha256": digest,
                                  "parser_defects": [], "fields": [["From", sender]]})
            con.execute("INSERT INTO mail_messages VALUES(?,?,?,?,?,?,?,?,?,?)",
                        ("m1", "acct", "INBOX", 1, 1, "<1@example.test>", digest, headers, "2030-01-20T10:00:00Z", "verified"))
            con.commit()

    def queue_tie(self, candidates=()):
        entry = {"message_sha256": sha("reply"), "received_date": "2030-01-20", "sender_domain": "records.ag1.example",
                 "attachment_count": 0, "candidates": list(candidates), "agency_id": None}
        aq.queue_message_links(self.root, RUN, [unmatched._draft(entry)])

    def plan_cli(self):
        out = io.StringIO()
        argv = ["records followups", "plan", "--project", str(self.root), "--run-id", RUN]
        with mock.patch("sys.argv", argv), contextlib.redirect_stdout(out):
            self.assertEqual(fc.main(), 0)
        return json.loads(out.getvalue())

    def drafts(self):
        return sorted(r["agency_id"] for r in self.queued() if r["kind"] in fc.REMINDERS)

    def setUp(self):
        super().setUp()
        self.put_register([ledger_row("ag1", "R-1", "r1"), ledger_row("ag2", "R-2", "r2")])
        self.settings(SETTINGS)

    def test_tracker_alias_cannot_create_a_second_reminder_for_a_ledger_reference(self):
        # The tracker can spell an agency differently while keeping the ledger's external request ref.
        rows = [row("tracker:alternate", "R-1"), ledger_row("ag1", "R-1", "r1"), row("tracker:other", "T-3")]
        self.put_register(rows)
        self.ledger()
        self.queue_tie()
        self.assertEqual([c["agency_key"] for c in self.plan_cli()["candidates"]], ["tracker:other"])
        fc.queue_followups(self.root, RUN)
        self.assertEqual(self.drafts(), ["tracker:other"])
        # Clearing the tie does not reconcile the alias. The known row alone becomes eligible.
        tie, = [r for r in self.queued() if r["item_id"] == sha("reply")]
        aq.reject(self.root, tie["id"], "fictional reviewer", "not a response")
        fc.queue_followups(self.root, RUN)
        self.assertEqual(self.drafts(), ["ag1", "tracker:other"])
        status = fc.reminder_status(doc(rows), PureTieHold.settings, self.queued(), as_of=AS_OF)
        self.assertEqual(next(s["reason"] for s in status if s["agency_key"] == "tracker:alternate"), fc.TRACKER_ALIAS)

    def test_no_pending_tie_leaves_the_clock_as_before_and_never_opens_a_ledger(self):
        out = fc.queue_followups(self.root, RUN)  # there is no ledger file at all here
        self.assertEqual((out["created"], out["skipped_tie_pending"], out["tie_evidence_unavailable"]), (2, 0, False))

    def test_pending_tie_holds_only_its_candidate_until_it_is_decided(self):
        self.ledger()
        self.queue_tie()
        self.assertEqual(fc.tie_candidates(self.root), frozenset({("ag1", "r1")}))
        out = fc.queue_followups(self.root, RUN)
        self.assertEqual((out["created"], out["skipped_tie_pending"], out["tie_evidence_unavailable"]), (1, 1, False))
        self.assertEqual(self.drafts(), ["ag2"])
        tie, = [r for r in self.queued() if r["item_id"] == sha("reply")]
        aq.reject(self.root, tie["id"], "fictional reviewer", "not a response")
        again = fc.queue_followups(self.root, RUN)
        self.assertEqual((again["created"], again["existing"], again["skipped_tie_pending"]), (1, 1, 0))
        self.assertEqual(self.drafts(), ["ag1", "ag2"])

    def test_a_choice_offered_on_the_pending_decision_is_held_even_when_sender_evidence_finds_none(self):
        self.ledger(sender="Someone <someone@unrelated.example>")  # sender/date evidence: NONE
        self.queue_tie([{"agency_id": "ag2", "request_id": "r2", "why": "fictional earlier match"}])
        self.assertEqual(fc.tie_candidates(self.root), frozenset({("ag2", "r2")}))
        plan = self.plan_cli()
        self.assertEqual([c["agency_key"] for c in plan["candidates"]], ["ag1"])
        self.assertEqual(plan["held"], [{"agency_key": "ag2", "request_id": "R-2", "reason": fc.TIE_PENDING}])
        self.assertEqual((plan["skipped_tie_pending"], plan["tie_evidence_unavailable"]), (1, False))
        out = fc.queue_followups(self.root, RUN)
        self.assertEqual((out["created"], out["skipped_tie_pending"]), (1, 1))
        self.assertEqual(self.drafts(), ["ag1"])

    def test_plan_output_names_each_held_request_and_its_reason(self):
        self.ledger()
        self.queue_tie()
        plan = self.plan_cli()
        self.assertEqual(plan["held"], [{"agency_key": "ag1", "request_id": "R-1", "reason": fc.TIE_PENDING}])
        self.assertEqual([c["agency_key"] for c in plan["candidates"]], ["ag2"])
        (self.root / "processing-v1" / "ledger.sqlite").unlink()  # evidence now unreadable: every ledger request held
        plan = self.plan_cli()
        self.assertEqual(plan["held"], [{"agency_key": "ag1", "request_id": "R-1", "reason": fc.TIE_EVIDENCE_UNAVAILABLE},
                                        {"agency_key": "ag2", "request_id": "R-2", "reason": fc.TIE_EVIDENCE_UNAVAILABLE}])
        self.assertEqual((plan["candidates"], plan["tie_evidence_unavailable"]), ([], True))

    def mutate_stored_tie(self, change):
        """Edit the one stored tie decision in the real approval journal (a fictional malformed shape)."""
        path = self.root / "approvals" / "queue.jsonl"
        event = json.loads(path.read_bytes())
        change(event["snapshot"])
        path.write_text(json.dumps(event) + "\n")

    def assert_every_ledger_request_held(self):
        path = self.root / "approvals" / "queue.jsonl"
        before = path.read_bytes()
        self.assertIsNone(fc.tie_candidates(self.root))
        plan = self.plan_cli()
        self.assertEqual(path.read_bytes(), before)  # plan is read-only
        self.assertEqual((plan["candidates"], plan["tie_evidence_unavailable"]), ([], True))
        self.assertEqual(plan["held"], [{"agency_key": "ag1", "request_id": "R-1", "reason": fc.TIE_EVIDENCE_UNAVAILABLE},
                                        {"agency_key": "ag2", "request_id": "R-2", "reason": fc.TIE_EVIDENCE_UNAVAILABLE}])
        out = fc.queue_followups(self.root, RUN)
        self.assertEqual((out["created"], out["skipped_tie_pending"], out["tie_evidence_unavailable"]), (0, 2, True))
        self.assertEqual(self.drafts(), [])

    def test_malformed_stored_choices_fail_closed_through_plan_and_queue(self):
        shapes = {
            "missing candidates key": lambda snap: snap["evidence"].pop("candidates"),
            "non-object evidence": lambda snap: snap.update(evidence=["malformed"]),
            "explicit null candidates": lambda snap: snap["evidence"].update(candidates=None),
            "choice without a request id": lambda snap: snap["evidence"].update(candidates=[{"agency_id": "ag2"}]),
        }
        for label, change in shapes.items():
            with self.subTest(label):
                self.setUp()
                self.ledger(sender="Desk <nobody@unrelated.example>")
                self.queue_tie([{"agency_id": "ag1", "request_id": "r1", "why": "fictional stored choice"}])
                self.mutate_stored_tie(change)
                self.assertEqual(len(aq.load_queue(self.root)), 1)
                self.assert_every_ledger_request_held()

    def test_an_explicit_empty_choice_list_is_valid(self):
        self.ledger(sender="Desk <nobody@unrelated.example>")  # sender/date evidence: NONE
        self.queue_tie([])
        self.assertEqual(fc.tie_candidates(self.root), frozenset())
        plan = self.plan_cli()
        self.assertEqual(([c["agency_key"] for c in plan["candidates"]], plan["held"]), (["ag1", "ag2"], []))
        self.assertFalse(plan["tie_evidence_unavailable"])
        out = fc.queue_followups(self.root, RUN)
        self.assertEqual((out["created"], out["skipped_tie_pending"]), (2, 0))

    def test_open_choices_on_a_tie_with_no_evidence_hold_no_reminder(self):
        # AGE-2095: an item with no evidence offers every ledger request as an open choice (evidence.any_request).
        # Those are not candidates: listing them must not put every request on TIE_PENDING.
        self.ledger(sender="Desk <nobody@unrelated.example>")  # sender/date evidence: NONE
        entry = {"message_sha256": sha("reply"), "received_date": "2030-01-20", "sender_domain": None,
                 "attachment_count": 0, "candidates": [], "agency_id": None,
                 "any_request": [{"agency_id": "ag1", "request_id": "r1"}, {"agency_id": "ag2", "request_id": "r2"}]}
        aq.queue_message_links(self.root, RUN, [unmatched._draft(entry)])
        tie, = aq.load_queue(self.root)
        self.assertEqual((tie["evidence"]["candidates"], len(tie["evidence"]["any_request"])), ([], 2))
        self.assertEqual(fc.tie_candidates(self.root), frozenset())
        out = fc.queue_followups(self.root, RUN)
        self.assertEqual((out["created"], out["skipped_tie_pending"]), (2, 0))

    def test_malformed_choices_never_reach_the_evidence_recomputation(self):
        self.ledger()
        self.queue_tie()
        self.mutate_stored_tie(lambda snap: snap.update(evidence=["malformed"]))
        with mock.patch("campaign_tool.records.outcomes.link_evidence.load") as load:
            self.assertIsNone(fc.tie_candidates(self.root))
        load.assert_not_called()

    def test_pending_tie_without_a_readable_ledger_holds_every_ledger_request(self):
        self.queue_tie()  # no ledger: the evidence cannot be read
        self.assertIsNone(fc.tie_candidates(self.root))
        out = fc.queue_followups(self.root, RUN)
        self.assertEqual((out["created"], out["skipped_tie_pending"], out["tie_evidence_unavailable"]), (0, 2, True))
        self.assertEqual(self.drafts(), [])


if __name__ == "__main__":
    unittest.main()
