"""DF2007-10 (CON-LINE-APPROVE-1): the console shows each open status line's exact payload and takes G's pasted signature."""
import html
import json
from unittest import mock

from campaign_tool import approval
from campaign_tool.records import console_apply, console_journal
from campaign_tool.records import public_updates as pu
from tests.records import test_console_apply as home  # module import only: an Interrupted bound here would run its tests again
from tests.records.test_console_apply import Apply
from tests.records.test_console_export import tree_state
from tests.records.test_console_snapshot import RUN2, Panel
from tests.records.test_public_update_line_approval import cands

T0 = 1_793_000_000


def revision_of(project, lid):
    with pu._Locked(project) as lock:
        return pu.line_revision(pu.fold(lock.events())[0][lid])


class JournalLine(Apply):
    """Journal mode: the console journals the pasted signature; decisions-apply verifies and records it."""
    lose_outcomes = home.Interrupted.lose_outcomes
    interrupted_run = home.Interrupted.interrupted_run
    assert_replays_to_applied = home.Interrupted.assert_replays_to_applied

    def setUp(self):
        super().setUp()
        pu.init(self.live)
        pu.propose(self.live, cands(n=2), T0)
        (self.line, self.other) = [x["id"] for x in cands(n=2)]
        self.make_export()
        self.model = json.loads((self.root / "current" / "console-model" / "public-updates.json").read_text())
        self.revision = next(r["revision"] for r in self.model["lines"] if r["id"] == self.line)
        self.payload = self.model["line_payloads"][self.line]

    def post_form(self, **fields):
        fields = {"id": self.line, "revision": self.revision, "signature": self.signer.sign(self.payload.encode()), **fields}
        return self.decide("/public-updates/approve-line", **fields)

    def live_events(self, kind="line_approval"):
        return [e for e in console_apply._events(pu, self.live) if e["event"] == kind]

    def test_the_export_carries_the_payload_and_never_a_signature(self):
        self.assertEqual(self.payload.encode(), pu.line_payload(self.live, self.line))
        self.assertEqual(self.revision, revision_of(self.live, self.line))
        self.assertEqual(sorted(self.model["line_payloads"]), sorted([self.line, self.other]))
        self.assertNotIn("signature", json.dumps(self.model).lower().replace("line_payloads", ""))
        self.up()
        page = html.unescape(self.get("/public-updates"))
        self.assertIn(self.payload, page)
        self.assertIn("approve-line", page)

    def test_a_read_only_export_shows_the_payload_but_no_form(self):
        Panel.up(self)  # no decisions dir: a read-only export
        page = html.unescape(self.get("/public-updates"))
        self.assertIn(self.payload, page)
        self.assertNotIn("approve-line", page)

    def test_the_form_only_journals_and_the_apply_step_verifies_once(self):
        self.up()
        live_before = tree_state(self.live)
        status, location, _ = self.post_form()
        self.assertEqual((status, location), (303, "/public-updates"))
        self.assertEqual(tree_state(self.live), live_before)  # nothing written to the live project
        (entry,) = self.lines()
        self.assertEqual((entry["action"], entry["target_id"], entry["revision_seen"], entry["route"]),
                         (console_journal.LINE_APPROVAL_ACTION, self.line, self.revision, "/public-updates/approve-line"))
        self.assertIn("recorded; pending apply (not approved until applied and verified)", self.get("/public-updates"))
        self.assertEqual(self.post_form()[0], 409)  # a duplicate form while one is waiting
        self.assertEqual(self.post_form(revision="0" * 64)[0], 409)
        self.assertEqual(self.post_form(id=self.other, revision="0" * 64)[0], 409)
        self.assertEqual(len(self.lines()), 1)
        self.assertEqual(self.apply(), ["APPLIED"])
        self.assertEqual(len(self.live_events()), 1)
        self.assertEqual(self.live_events("post") + self.live_events("hold") + self.live_events("switch"), [])
        self.assertEqual(self.apply(), ["ALREADY"])
        self.assertEqual(pu.advance(self.live, T0 + 3)["posted"], [self.line])

    def test_a_forged_signature_and_a_changed_line_are_refused_at_apply(self):
        self.up()
        self.assertEqual(self.post_form(signature="I approve")[0], 303)  # the console verifies nothing ...
        self.assertEqual(self.apply(), ["SIGNATURE_REFUSED"])  # ... the apply step refuses it, finally
        self.assertEqual(self.live_events(), [])
        self.assertEqual(self.apply(), ["ALREADY"])
        self.assertEqual(self.post_form(id=self.other, revision=next(r["revision"] for r in self.model["lines"] if r["id"] == self.other),
                                        signature=self.signer.sign(self.payload.encode()))[0], 303)
        self.assertEqual(self.apply()[-1], "SIGNATURE_REFUSED")  # a signature over another line's payload
        self.assertEqual(self.live_events(), [])

    def test_refusals_change_nothing(self):
        self.up()
        kept = lambda: (tree_state(self.root), tree_state(self.j))  # noqa: E731
        before = kept()
        for code, fields in ((403, {"signature": "  "}), (403, {"signature": "x" * (approval.MAX_SIGNATURE + 1)}),
                             (409, {"id": "0" * 16}), (400, {"id": "zz"}), (400, {"revision": "short"})):
            self.assertEqual(self.post_form(**fields)[0], code, fields)
        self.assertEqual(kept(), before)
        pu.retract(self.live, self.line, "g")  # a veto first: the line is no longer open
        self.make_export(RUN2)
        before = kept()
        self.assertEqual(self.post_form()[0], 409)
        self.assertEqual(kept(), before)

    def test_a_line_changed_or_vetoed_after_the_page_is_stale_or_refused_at_apply(self):
        self.up()
        self.post_form()
        pu.retract(self.live, self.line, "g")  # a veto lands first: it always wins
        self.assertEqual(self.apply(), ["INVALID_TRANSITION"])
        self.assertEqual(self.live_events(), [])
        self.post_form(id=self.other, revision=next(r["revision"] for r in self.model["lines"] if r["id"] == self.other),
                       signature=self.signer.sign(pu.line_payload(self.live, self.other)))
        raw = (self.live / pu.JOURNAL).read_text()
        (self.live / pu.JOURNAL).write_text(raw.replace("Example PD", "Changed PD"))
        self.assertEqual(self.apply()[-1], "STALE_REVISION")

    def test_trust_unavailable_defers_and_a_retry_applies_exactly_once(self):
        self.up()
        self.post_form()
        with mock.patch.object(approval, "verify", side_effect=approval.TrustUnavailable("anchor")):
            self.assertEqual(self.apply()[0], "DEFERRED")
        self.assertEqual(console_apply.receipts(self.live), {})
        self.assertEqual(self.live_events(), [])
        self.assertEqual(self.apply(), ["APPLIED"])
        self.assertEqual(len(self.live_events()), 1)

    def test_an_apply_whose_receipt_failed_replays_to_applied_without_a_second_approval(self):
        self.up()
        self.post_form()
        (entry,) = self.lines()
        self.interrupted_run()
        self.assertEqual(len(self.live_events()), 1)
        self.assert_replays_to_applied(entry["entry_id"])
        self.assertEqual(len(self.live_events()), 1)
        self.assertEqual(self.live_events("post"), [])
