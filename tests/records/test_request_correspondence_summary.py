"""Request correspondence summary: exact-request progress, one count per original, placement is never sent."""
import importlib.util
import io
import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "records" / "request_correspondence_summary.py"
_spec = importlib.util.spec_from_file_location("request_correspondence_summary", SCRIPT)
assert _spec is not None and _spec.loader is not None
rcs = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(rcs)

A, B, C = "a" * 64, "b" * 64, "c" * 64
OLD = {"agency_id": "alpha", "request_id": "R-OLD"}
NEW = {"agency_id": "alpha", "request_id": "R-NEW"}
LINK = OLD | {"queue_id": "q-synthetic"}


def chain(link=LINK, source=A):
    return [link | {"kind": "draft", "revision": 1, "original_sha256": source},
            link | {"kind": "approval_applied", "from_revision": 1, "revision": 2, "decision_id": "D-test"},
            link | {"kind": "drafts_placement", "revision": 2, "decision_id": "D-test", "message_id": "M-test"}]


def fixture(events=None):
    # R-OLD: one original in two parts (one count). R-NEW: same agency, nothing received.
    return {"schema": rcs.INPUT_SCHEMA, "requests": [OLD, NEW],
            "received": [OLD | {"original_sha256": A, "item_id": "item-a1"},
                         OLD | {"original_sha256": A, "item_id": "item-a2"}],
            "events": chain() if events is None else events}


class SummaryTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="correspondence-summary-")
        self.path = Path(self._tmp.name) / "input.json"

    def tearDown(self):
        self._tmp.cleanup()

    def summary(self, data):
        self.path.write_text(json.dumps(data), encoding="utf-8")
        return {(r["agency_id"], r["request_id"]): r for r in rcs.build(self.path)["requests"]}

    def test_each_stage_is_distinct_and_keeps_its_evidence_ids(self):
        events = chain()
        states = []
        for n in range(4):
            rows = self.summary(fixture(events[:n]))
            replies = rows[("alpha", "R-OLD")]["replies"]
            states.append(replies[0]["state"] if replies else "NONE")
        self.assertEqual(states, ["NONE", rcs.PENDING, rcs.APPROVED, rcs.PLACED])
        old = self.summary(fixture())[("alpha", "R-OLD")]
        self.assertEqual(old["incoming"], rcs.RECEIVED)
        self.assertEqual(old["originals"], [{"original_sha256": A, "item_ids": ["item-a1", "item-a2"]}])
        self.assertEqual(old["replies"], [{"queue_id": "q-synthetic", "state": rcs.PLACED, "revision": 2,
                                           "decision_id": "D-test", "message_id": "M-test"}])

    def test_neighbouring_request_to_the_same_agency_inherits_nothing(self):
        rows = self.summary(fixture())
        new = rows[("alpha", "R-NEW")]
        self.assertEqual((new["incoming"], new["originals"], new["replies"]), (rcs.AWAITING, [], []))
        # An approval or placement naming the neighbour cannot advance R-OLD's draft, and vice versa.
        events = chain()
        moved = [events[0], events[1] | {"request_id": "R-NEW"}, events[2] | {"request_id": "R-NEW"}]
        rows = self.summary(fixture(moved))
        self.assertEqual(rows[("alpha", "R-OLD")]["replies"][0]["state"], rcs.PENDING)
        # R-NEW never inherits R-OLD's draft: its own approval/placement with no draft of its own is shown as an
        # incomplete history with no proof carried, never APPROVED or PLACED.
        self.assertEqual(rows[("alpha", "R-NEW")]["replies"], [{"queue_id": "q-synthetic", "state": rcs.INCOMPLETE,
                                                               "revision": 2, "decision_id": None, "message_id": None}])
        for patch in ({"queue_id": "q-other"}, {"agency_id": "beta"}):
            rows = self.summary(fixture([events[0], events[1] | patch, events[2] | patch]))
            replies = {q["queue_id"]: q for q in rows[("alpha", "R-OLD")]["replies"]}
            self.assertEqual(replies["q-synthetic"]["state"], rcs.PENDING)
            if "q-other" in replies:
                self.assertEqual((replies["q-other"]["state"], replies["q-other"]["message_id"]), (rcs.INCOMPLETE, None))

    def test_placement_is_never_sent(self):
        data = fixture(chain() + [LINK | {"kind": "mock_send_receipt", "revision": 8, "message_id": "M-test",
                                          "send_receipt_id": "S"}, LINK | {"kind": "sent", "revision": 8}])
        self.path.write_text(json.dumps(data), encoding="utf-8")
        out = rcs.build(self.path)
        self.assertEqual(out["sent_state"], "NOT_REPORTED")
        self.assertEqual(out["requests"][0]["replies"][0]["state"], rcs.PLACED)
        self.assertNotIn("SENT", json.dumps(out))
        self.assertIn("PLACED_IN_DRAFTS (not sent)", rcs.render(out))

    def test_stale_revision_or_wrong_decision_does_not_advance(self):
        events = chain()
        edited = LINK | {"kind": "draft", "revision": 3, "original_sha256": A}
        rows = self.summary(fixture(events + [edited]))
        self.assertEqual(rows[("alpha", "R-OLD")]["replies"][0]["state"], rcs.PENDING)
        rows = self.summary(fixture([events[0], events[1], edited, events[2]]))
        self.assertEqual(rows[("alpha", "R-OLD")]["replies"][0]["state"], rcs.PENDING)
        rows = self.summary(fixture([events[0], events[1], events[2] | {"decision_id": "other"}]))
        self.assertEqual(rows[("alpha", "R-OLD")]["replies"][0]["state"], rcs.APPROVED)
        # A malformed approval (wrong from_revision) naming revision 2: revision 2 exists without a valid approval
        # link, so the history is incomplete (review t_b34fde13), never APPROVED; a following placement changes nothing.
        rows = self.summary(fixture([events[0], events[1] | {"from_revision": 0}]))
        self.assertEqual(rows[("alpha", "R-OLD")]["replies"][0]["state"], rcs.INCOMPLETE)
        rows = self.summary(fixture([events[0], events[1] | {"from_revision": 0}, events[2]]))
        self.assertEqual(rows[("alpha", "R-OLD")]["replies"][0]["state"], rcs.INCOMPLETE)

    def test_placement_at_next_revision_without_approval_clears_old_proof(self):
        # Review t_b34fde13 item 1: draft 1 -> approval 2 -> placement 2 -> placement 3 must not stay PLACED at 2.
        events = chain()
        late = LINK | {"kind": "drafts_placement", "revision": 3, "decision_id": "D-test", "message_id": "M-3"}
        reply = self.summary(fixture(events + [late]))[("alpha", "R-OLD")]["replies"][0]
        self.assertEqual((reply["state"], reply["revision"], reply["decision_id"], reply["message_id"]),
                         (rcs.INCOMPLETE, 3, None, None))
        # Same boundary from APPROVED (placement one past the approved revision) and from PENDING.
        reply = self.summary(fixture(events[:2] + [late]))[("alpha", "R-OLD")]["replies"][0]
        self.assertEqual((reply["state"], reply["revision"]), (rcs.INCOMPLETE, 3))
        reply = self.summary(fixture(events[:1] + [late | {"revision": 2}]))[("alpha", "R-OLD")]["replies"][0]
        self.assertEqual((reply["state"], reply["revision"]), (rcs.INCOMPLETE, 2))
        # Noncontradictory evidence at or below the current revision does not disturb a valid placement.
        for stale in (events[2], late | {"revision": 1},
                      LINK | {"kind": "approval_applied", "from_revision": 0, "revision": 1, "decision_id": "D-old"}):
            with self.subTest(stale=stale):
                reply = self.summary(fixture(events + [stale]))[("alpha", "R-OLD")]["replies"][0]
                self.assertEqual((reply["state"], reply["message_id"]), (rcs.PLACED, "M-test"))

    def test_later_non_contiguous_edit_invalidates_placement(self):
        # Review t_ad6b46ca item 1: placed at revision 2, then an edit exported only as revision 4.
        events = chain()
        rows = self.summary(fixture(events + [LINK | {"kind": "draft", "revision": 4, "original_sha256": A}]))
        reply = rows[("alpha", "R-OLD")]["replies"][0]
        self.assertEqual((reply["state"], reply["revision"], reply["decision_id"], reply["message_id"]),
                         (rcs.PENDING, 4, None, None))
        # A stale (lower) draft revision after placement does not reopen or advance anything.
        rows = self.summary(fixture(events + [LINK | {"kind": "draft", "revision": 1, "original_sha256": A}]))
        self.assertEqual(rows[("alpha", "R-OLD")]["replies"][0]["state"], rcs.PLACED)
        # An approval or placement the exported history cannot reach is not progress.
        for late in (LINK | {"kind": "approval_applied", "from_revision": 4, "revision": 5, "decision_id": "D-5"},
                     LINK | {"kind": "drafts_placement", "revision": 5, "decision_id": "D-test", "message_id": "M-5"}):
            with self.subTest(kind=late["kind"]):
                reply = self.summary(fixture(events + [late]))[("alpha", "R-OLD")]["replies"][0]
                self.assertEqual((reply["state"], reply["revision"], reply["decision_id"], reply["message_id"]),
                                 (rcs.INCOMPLETE, 5, None, None))
                # A later draft starts the queue over.
                again = events + [late, LINK | {"kind": "draft", "revision": 6, "original_sha256": A}]
                self.assertEqual(self.summary(fixture(again))[("alpha", "R-OLD")]["replies"][0]["state"], rcs.PENDING)

    def test_same_draft_revision_cannot_name_two_sources(self):
        # First-wins attribution could display proof for a contradictory export, even after placement.
        draft, approval, placement = chain()
        for a, b in ((A, B), (B, A), (None, A), (A, None)):
            first, other = (draft | {"original_sha256": s} for s in (a, b))
            for events in ([first, other, approval, placement], [first, approval, placement, other]):
                with self.subTest(sources=(a, b), late=events[-1] == other):
                    self.path.write_text(json.dumps(fixture(events)), encoding="utf-8")
                    stdout, stderr = io.StringIO(), io.StringIO()
                    with redirect_stdout(stdout), redirect_stderr(stderr):
                        self.assertEqual(rcs.main([str(self.path)]), 2)
                    self.assertEqual(stdout.getvalue(), "")
                    self.assertIn("conflicting draft sources", stderr.getvalue())

    def test_conflicting_approval_or_placement_refuses_the_whole_export(self):
        # A first-wins reducer hides a second claim, especially after it has already displayed placement.
        draft, approval, placement = chain()
        for event, change in ((approval, {"decision_id": "D-other"}), (approval, {"from_revision": 0}),
                              (placement, {"decision_id": "D-other"}), (placement, {"message_id": "M-other"})):
            other = event | change
            for index in (1, 2, 3):  # before approval, before placement, after placement
                events = [draft, approval, placement]
                events.insert(index, other)
                with self.subTest(kind=event["kind"], change=change, index=index):
                    self.path.write_text(json.dumps(fixture(events)), encoding="utf-8")
                    stdout, stderr = io.StringIO(), io.StringIO()
                    with redirect_stdout(stdout), redirect_stderr(stderr):
                        self.assertEqual(rcs.main([str(self.path)]), 2)
                    self.assertEqual(stdout.getvalue(), "")
                    self.assertIn("conflicting", stderr.getvalue())

    def test_approval_and_placement_replays_and_separate_queues_keep_proof(self):
        draft, approval, placement = chain()
        events = [draft, approval, dict(approval), placement, dict(approval), dict(placement)]
        for scope in (NEW, {"queue_id": "q-other"}):
            events.extend([approval | scope | {"decision_id": "D-other"}, placement | scope | {"message_id": "M-other"}])
        rows = self.summary(fixture(events))
        reply = next(q for q in rows[("alpha", "R-OLD")]["replies"] if q["queue_id"] == LINK["queue_id"])
        self.assertEqual((reply["state"], reply["decision_id"], reply["message_id"]), (rcs.PLACED, "D-test", "M-test"))

    def test_draft_replays_and_independent_queues_do_not_conflict(self):
        draft, approval, placement = chain()
        absent = {k: v for k, v in draft.items() if k != "original_sha256"}
        for first, replay in ((draft, dict(draft)), (absent, draft | {"original_sha256": None})):
            events = [first, replay, approval, placement, replay,
                      draft | {"queue_id": "q-other", "original_sha256": B},
                      draft | NEW | {"original_sha256": C}]
            replies = self.summary(fixture(events))[("alpha", "R-OLD")]["replies"]
            self.assertEqual(next(q for q in replies if q["queue_id"] == LINK["queue_id"]),
                             {"queue_id": LINK["queue_id"], "state": rcs.PLACED, "revision": 2,
                              "decision_id": "D-test", "message_id": "M-test"})

    def test_corrected_draft_leaves_source_unattributed(self):
        # Review t_ad6b46ca item 2: attribution is re-evaluated on every later draft, both ways.
        link = OLD | {"queue_id": "q-fix"}
        wrong = link | {"kind": "draft", "revision": 1, "original_sha256": B}
        right = link | {"kind": "draft", "revision": 2, "original_sha256": A}
        approve = link | {"kind": "approval_applied", "from_revision": 2, "revision": 3, "decision_id": "D-fix"}
        rows = self.summary(fixture([wrong]))
        self.assertEqual(rows[("alpha", "R-OLD")]["replies"][0]["state"], rcs.UNATTRIBUTED)
        # Approval of the unattributed draft never advances it.
        rows = self.summary(fixture([wrong, link | {"kind": "approval_applied", "from_revision": 1, "revision": 2,
                                                     "decision_id": "D-bad"}]))
        self.assertEqual(rows[("alpha", "R-OLD")]["replies"][0]["state"], rcs.UNATTRIBUTED)
        rows = self.summary(fixture([wrong, right, approve]))
        reply = rows[("alpha", "R-OLD")]["replies"][0]
        self.assertEqual((reply["state"], reply["revision"], reply["decision_id"]), (rcs.APPROVED, 3, "D-fix"))
        # And a later draft that points away again is unattributed again.
        rows = self.summary(fixture([wrong, right, approve, link | {"kind": "draft", "revision": 5,
                                                                    "original_sha256": C}]))
        reply = rows[("alpha", "R-OLD")]["replies"][0]
        self.assertEqual((reply["state"], reply["decision_id"]), (rcs.UNATTRIBUTED, None))

    def test_draft_answering_another_requests_original_is_unattributed(self):
        data = fixture(chain(link=NEW | {"queue_id": "q-new"}, source=A))
        rows = self.summary(data)
        self.assertEqual(rows[("alpha", "R-NEW")]["replies"][0]["state"], rcs.UNATTRIBUTED)
        self.assertEqual(rows[("alpha", "R-NEW")]["replies"][0]["decision_id"], None)

    def test_blocked_queue_only_recovers_above_all_seen_revisions(self):
        # A blocked queue must retain later revision evidence without taking its approval/placement proof.
        draft, approval, placement = chain()
        first_gap = placement | {"revision": 5}
        stale_chain = [draft | {"revision": 6}, approval | {"from_revision": 6, "revision": 7},
                       placement | {"revision": 7}]
        for blocked, history in ((rcs.INCOMPLETE, [draft, first_gap]),
                                 (rcs.UNATTRIBUTED, [draft | {"original_sha256": B}, first_gap])):
            # A later revision may appear in the event revision or in an approval's claimed predecessor.
            for high in (placement | {"revision": 8}, approval | {"revision": 6, "from_revision": 8}):
                with self.subTest(blocked=blocked, high=high):
                    events = history + [high] + stale_chain
                    at_mark = events + [draft | {"revision": 8}]
                    for prefix in (events, at_mark):
                        reply = self.summary(fixture(prefix))[("alpha", "R-OLD")]["replies"][0]
                        self.assertEqual(
                            (reply["state"], reply["revision"], reply["decision_id"], reply["message_id"]),
                            (blocked, 8, None, None),
                        )
                    fresh = [draft | {"revision": 9}, approval | {"from_revision": 9, "revision": 10},
                             placement | {"revision": 10}]
                    reply = self.summary(fixture(at_mark + fresh))[("alpha", "R-OLD")]["replies"][0]
                    self.assertEqual((reply["state"], reply["revision"], reply["decision_id"], reply["message_id"]),
                                     (rcs.PLACED, 10, "D-test", "M-test"))

    def test_original_claimed_by_two_requests_is_withheld(self):
        data = fixture()
        data["received"].append(NEW | {"original_sha256": A, "item_id": "item-a3"})
        data["received"].append(NEW | {"original_sha256": B, "item_id": "item-b1"})
        rows = self.summary(data)
        old, new = rows[("alpha", "R-OLD")], rows[("alpha", "R-NEW")]
        self.assertEqual((old["incoming"], old["originals"], old["conflicting_originals"]), (rcs.NEEDS_ATTRIBUTION, [], [A]))
        self.assertEqual(new["incoming"], rcs.NEEDS_ATTRIBUTION)
        self.assertEqual(new["originals"], [{"original_sha256": B, "item_ids": ["item-b1"]}])
        # With the original withheld, R-OLD's draft answering it cannot progress.
        self.assertEqual(old["replies"][0]["state"], rcs.UNATTRIBUTED)

    def test_rows_outside_the_ledger_are_counted_not_attached(self):
        data = fixture(chain() + chain(link={"agency_id": "alpha", "request_id": "R-GONE", "queue_id": "q"}))
        data["received"].append({"agency_id": "alpha", "request_id": "R-GONE", "original_sha256": C, "item_id": "x"})
        self.path.write_text(json.dumps(data), encoding="utf-8")
        out = rcs.build(self.path)
        self.assertEqual((out["unmatched_received_rows"], out["unmatched_events"]), (1, 3))
        self.assertEqual([r["request_id"] for r in out["requests"]], ["R-OLD", "R-NEW"])

    def test_malformed_input_is_refused(self):
        bad = [{"schema": "other"}, fixture() | {"requests": [OLD, OLD]}, fixture() | {"events": "x"},
               fixture() | {"received": [OLD | {"original_sha256": "short", "item_id": "i"}]},
               fixture() | {"requests": [{"agency_id": "alpha"}]}]
        for data in bad:
            with self.subTest(data=str(data)[:60]):
                self.path.write_text(json.dumps(data), encoding="utf-8")
                with self.assertRaises(rcs.Refused):
                    rcs.build(self.path)

    def test_cli_refuses_malformed_event_fields(self):
        # Validate before hashing IDs or a draft digest, and never silently summarize a malformed export.
        draft, approval, placement = chain()
        cases = ((draft, "agency_id", []), (draft, "request_id", {}), (draft, "queue_id", []),
                 (draft, "revision", True), (draft, "kind", []),
                 (draft | {"revision": 3}, "original_sha256", []),
                 (draft, "original_sha256", "short"), (approval, "from_revision", "1"),
                 (approval, "decision_id", {}), (placement, "decision_id", []), (placement, "message_id", 7),
                 (draft | {"agency_id": "unmatched"}, "request_id", []))
        for event, field, value in cases:
            with self.subTest(kind=event["kind"], field=field, value=value):
                self.path.write_text(json.dumps(fixture(chain() + [event | {field: value}])), encoding="utf-8")
                out = subprocess.run([sys.executable, str(SCRIPT), str(self.path)], capture_output=True,
                                     text=True, check=False)
                self.assertEqual(out.returncode, 2, out.stderr)
                self.assertEqual(out.stdout, "")
                self.assertTrue(out.stderr.startswith("refused:"), out.stderr)
                self.assertIn(field, out.stderr)

    def test_cli_text_and_refusal_exit_codes_and_no_writes(self):
        self.path.write_text(json.dumps(fixture()), encoding="utf-8")
        before = sorted(p.name for p in Path(self._tmp.name).iterdir())
        out = subprocess.run([sys.executable, str(SCRIPT), str(self.path), "--format", "text"],
                             capture_output=True, text=True, check=False)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("alpha / R-OLD: RECEIVED, 1 original(s)", out.stdout)
        self.assertIn("alpha / R-NEW: AWAITING_REPLY, 0 original(s)", out.stdout)
        self.assertIn("reply q-synthetic: PLACED_IN_DRAFTS (not sent) (revision 2, decision D-test, message M-test)",
                      out.stdout)
        self.assertEqual(sorted(p.name for p in Path(self._tmp.name).iterdir()), before)
        self.path.write_text("{", encoding="utf-8")
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            self.assertEqual(rcs.main([str(self.path)]), 2)
        self.assertEqual(stdout.getvalue(), "")
        self.assertIn("refused", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
