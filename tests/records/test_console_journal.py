"""records panel --export-root DIR --run-id auto --decisions-dir J: every mutating console decision is checked against the
pinned snapshot, journaled outside the export and shown as pending apply across export swaps (DFGL-16B)."""
import hashlib
import html
import http.client
import io
import json
import os
import smtplib
import stat
import unittest
import urllib.parse
from contextlib import redirect_stderr
from unittest import mock

from campaign_tool import approval
from campaign_tool.records import admin_panel as ap
from campaign_tool.records import approval_queue as aq
from campaign_tool.records import ask_gate, console_journal, console_manual_events, console_snapshot
from campaign_tool.records import public_packets as pp
from campaign_tool.records import public_updates as pu
from tests.records.test_console_export import tree_state
from tests.records.test_console_model import RUN
from tests.records.test_console_snapshot import RUN2, RUN3, RUN4, OpenSpy, Panel

LINE = "a" * 16


def holding_line(dest):
    path = dest / "console-model" / "public-updates.json"
    doc = json.loads(path.read_text())
    doc.update(lines=[{"id": LINE, "state": "holding", "agency_key": "ex-pd", "text": "Policy released.",
                       "hold_until": 4102444800, "proposed_at": 1}])
    path.write_text(json.dumps(doc))


def set_manifest(**keys):
    def mutate(dest):
        path = dest / "EXPORT.json"
        path.write_text(json.dumps({**json.loads(path.read_text()), **keys}))
    return mutate


class Journal(Panel):
    def setUp(self):
        super().setUp()
        self.j = self.tmp / "journal"
        self.j.mkdir(mode=0o700)

    def up(self, **kw):
        super().up(decisions_dir=str(self.j), **kw)

    def lines(self):
        path = self.j / console_journal.FILE
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def kept(self):
        """What the console could have written to: the exports and the journal."""
        return tree_state(self.root), tree_state(self.j)

    def approve_fields(self, ident):
        row = next((r for r in console_snapshot.SnapshotSource(console_snapshot.Pinner(str(self.root)).pin()).queue_rows()
                    if r["id"] == ident), None)
        return {} if row is None or row["kind"] == "message_link" else {
            "body": row["body"], "expected_revision": str(row["revision"])}

    def decide(self, path, **fields):
        if path == "/approvals/approve":
            fields = {**self.approve_fields(fields["id"]), **fields}
        port = self.server.server_port
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        try:
            connection.request("POST", path, urllib.parse.urlencode({"csrf_token": self.server.csrf_token, **fields}),
                               {"Origin": "http://127.0.0.1:%d" % port, "Content-Type": "application/x-www-form-urlencoded"})
            response = connection.getresponse()
            return response.status, response.getheader("Location"), response.read().decode()
        finally:
            connection.close()

    def packet_revision(self, ident):
        return str(next(r for r in pp.pending(self.live) if r["id"] == ident)["revision"])


class Decisions(Journal):
    def test_unverified_recorded_decisions_refuse_before_append(self):
        def unverified(dest):
            path = dest / "console-model" / "queue.json"
            doc = json.loads(path.read_text())
            row = next(r for r in doc["rows"] if r["id"] == self.pending_id)
            row["approval_unverified"] = marker
            path.write_text(json.dumps(doc))
        # Unknown nonempty markers fail closed too. Public rows do not contain approval_recorded.
        for run, marker in ((RUN, "untrusted"), (RUN2, "unavailable"), (RUN3, "future-marker")):
            self.make_export(run, unverified)
            if self.server is None:
                self.up()
            page = self.get("/review?id=" + self.pending_id)
            self.assertIn("An approval is on record, but it cannot be checked now", page)
            self.assertNotIn("Your approval is saved", page)  # an unverified record's origin is unknown (#2385)
            self.assertNotIn('id="approval-payload"', page)
            for route, fields in (("approve", {"signature": "signature"}), ("reject", {"reason": "no"})):
                self.assertEqual(self.decide("/approvals/" + route, id=self.pending_id, **fields)[0], 409)
            self.assertEqual(self.lines(), [])
        self.assertEqual(self.decide("/approvals/edit", id=self.pending_id, body="recovery", expected_revision="0")[0], 303)
        self.assertEqual([e["action"] for e in self.lines()], ["edit"])

    def test_old_approved_export_is_not_current_trust_after_rotation(self):
        from tests.approval_signing import Signer
        from campaign_tool.records import console_review
        from datetime import datetime, timezone
        self.make_export(RUN, set_manifest(exported_at="2026-11-01T00:00:00Z"))
        self.up()
        new = Signer("replacement@example.invalid")
        self.addCleanup(new.close)
        with new.trust(), mock.patch.object(approval, "verify", side_effect=AssertionError("host verifier")), \
                mock.patch.object(console_review, "datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime(2026, 11, 16, 0, tzinfo=timezone.utc)
            page = self.get("/review?id=" + self.approved_id)
        self.assertIn("Approved by", page)  # historical truth, not a new live verification
        self.assertIn("2026-11-01T00:00:00Z", page)
        self.assertIn("(15 days ago)", page)
        self.assertIn("It does not show whether this draft was approved or sent since.", page)
        # The key was replaced after the update, with no new approval or send: the page must still say the old
        # signature check is not proof of trust today.
        self.assertIn("A signature checked then may no longer be trusted now.", page)
        self.assertEqual(self.lines(), [])

    def test_a_decision_between_two_refreshes_persists_while_export_and_project_stay_unchanged(self):
        self.make_export()
        live_before = tree_state(self.live)
        self.up()
        root_before = tree_state(self.root)
        spy = OpenSpy(self.root)
        with mock.patch.object(os, "open", spy):
            status, location, _ = self.decide("/approvals/reject", id=self.pending_id, reason="not ours", **{"return": "review"})
            self.assertEqual((status, location), (303, "/review?id=" + self.pending_id))
            self.assertIn("pending apply: reject", self.get("/review?id=" + self.pending_id))
        self.assertEqual(spy.writes, [])
        self.assertEqual(tree_state(self.root), root_before)
        self.assertEqual(tree_state(self.live), live_before)
        (entry,) = self.lines()
        body = {k: v for k, v in entry.items() if k != "entry_id"}
        self.assertEqual(entry["entry_id"], hashlib.sha256(console_journal._canon(body).encode()).hexdigest())
        self.assertEqual((entry["schema"], entry["route"], entry["action"], entry["target_id"], entry["revision_seen"],
                          entry["value"], entry["actor"], entry["source_project_id"], entry["export_run_id"]),
                         ("records-console-decision-v1", "/approvals/reject", "reject", self.pending_id, 0, "not ours",
                          "operator", self.pid, RUN))
        self.assertEqual(stat.S_IMODE(os.stat(self.j / console_journal.FILE).st_mode), 0o600)
        name = self.make_export(RUN2)  # the next refresh: a new run, the journal is untouched
        page = self.get("/review?id=" + self.pending_id)
        self.assertIn("pending apply: reject", page)
        self.assertIn(name, page)
        approved = self.get("/review?id=" + self.approved_id)
        self.assertIn("The signature was checked.", approved)
        self.assertNotIn("pending apply", approved)
        self.assertEqual(len(self.lines()), 1)

    def test_refusals_match_the_writer_and_journal_nothing(self):
        self.make_export()
        self.up()
        edit, before = {"id": self.pending_id, "body": "new text", "expected_revision": "7"}, self.kept()
        status, _, page = self.decide("/approvals/edit", **edit)
        self.assertEqual(status, 409)
        self.assertIn("Draft changed", page)
        self.assertNotIn("new text", page)
        unknown = "f" * 64
        for path, fields, code in (("/approvals/reject", {"id": unknown, "reason": "x"}, 404),
                                   ("/approvals/approve", {"id": self.approved_id, "signature": "sig"}, 409),
                                   ("/approvals/reject", {"id": self.approved_id, "reason": "x"}, 409),
                                   ("/approvals/reject", {"id": self.pending_id, "reason": "x" * 2001}, 400),
                                   ("/approvals/edit", {**edit, "body": "x" * (aq.MAX_BODY + 1), "expected_revision": "0"}, 400),
                                   ("/approvals/reject", {"id": self.pending_id, "reason": "  "}, 400)):
            self.assertEqual(self.decide(path, **fields)[0], code, (path, fields))
        self.assertEqual(self.kept(), before)
        self.assertEqual(self.decide("/approvals/edit", **{**edit, "expected_revision": "0"})[0], 303)
        self.assertEqual([(e["action"], e["revision_seen"], e["value"]) for e in self.lines()], [("edit", 0, "new text")])
        self.assertIn("pending apply: edit", self.get("/review?id=" + self.pending_id))

    def test_the_approve_page_shows_the_live_payload_and_the_signature_is_journaled_verbatim(self):
        self.make_export()
        self.up()
        page = html.unescape(self.get("/review?id=" + self.pending_id))
        self.assertIn(aq.approval_payload(self.live, self.pending_id).decode(), page)
        # AGE-3184: the line above Approve never promises the choice takes effect (an update may turn it down).
        self.assertIn("<p>Approving saves your choice here. A later records update may use it or turn it down.</p>", page)
        self.assertNotIn("takes effect", page)
        self.assertIn("\nproject: " + self.pid + "\n", page)
        self.assertIn('formaction="/approvals/approve"', page)
        before = tree_state(self.root)
        signature = "-----BEGIN SSH SIGNATURE-----\nabc\n-----END SSH SIGNATURE-----\n"
        self.assertEqual(self.decide("/approvals/approve", id=self.pending_id, signature=signature)[0], 303)
        (entry,) = self.lines()
        self.assertEqual((entry["action"], entry["value"], entry["revision_seen"]), ("approve", signature, 0))
        self.assertEqual(tree_state(self.root), before)
        after = self.get("/review?id=" + self.pending_id)
        self.assertIn("pending apply: approve", after)
        self.assertNotIn("Approved by", after)
        self.assertEqual(next(r for r in aq.load_queue(self.live) if r["id"] == self.pending_id)["status"], "pending")

    # AGE-3184 one journey (G 12-14: "After I approve a message, it should go away and show me the next thing to
    # do"): approving a letter from its page lands on Approve with the saved note on top, never back on the same
    # letter with a second "Check Drafts and continue" tap. Edit and Turn down still come back to the letter.
    def test_approving_a_letter_from_its_page_goes_on_to_the_next_thing(self):
        self.make_export()
        self.up()
        self.assertIn(next(r for r in aq.load_queue(self.live) if r["id"] == self.pending_id)["kind"], ask_gate.MAIL)
        status, location, _ = self.decide("/approvals/approve", id=self.pending_id, signature="sig", **{"return": "review"})
        self.assertEqual((status, location), (303, "/approve?done=" + self.pending_id))
        page = self.get(location)
        self.assertIn("Your approval is saved. The system has not checked it yet", page)
        self.assertIn('<a href="/review?id=%s">Open the letter you just approved</a>' % self.pending_id, page)
        self.assertNotIn("/approve?id=" + self.pending_id, page)  # the approved letter is not offered again
        self.assertEqual([e["action"] for e in self.lines()], ["approve"])

    def test_packet_and_oversight_decisions_are_journaled_not_applied(self):
        self.make_export(RUN3, holding_line)
        self.up()
        live_before = tree_state(self.live)
        rev = self.packet_revision(self.proposed)
        for path, fields, code in (
                ("/packets/approve", {"id": self.proposed, "revision": rev, "signature": "SIG"}, 303),
                ("/packets/reject", {"id": self.approved_packet, "revision": self.packet_revision(self.approved_packet),
                                     "reason": "no"}, 303),
                ("/packets/approve", {"id": self.approved_packet, "revision": "0", "signature": "SIG"}, 409),
                ("/packets/approve", {"id": self.proposed, "revision": "9", "signature": "SIG"}, 409),
                ("/packets/approve", {"id": "0" * 16, "revision": "0", "signature": "SIG"}, 409),
                ("/packets/reject", {"id": self.proposed, "revision": rev, "reason": "a\x07"}, 400),
                ("/packets/reject", {"id": self.proposed, "revision": rev, "reason": " " * 501 + "x"}, 400),
                ("/packets/reject", {"id": self.proposed, "revision": rev, "reason": "x" * 501}, 400),
                ("/public-updates/retract", {"id": "1" * 16}, 409),
                ("/public-updates/retract", {"id": "xyz"}, 400),
                ("/public-updates/retract", {"id": LINE}, 303),
                ("/public-updates/off", {}, 303), ("/public-updates/kill", {}, 303)):
            before = self.kept()
            self.assertEqual(self.decide(path, **fields)[0], code, (path, fields))
            self.assertEqual(self.kept() != before, code == 303, (path, fields))  # only a press that is taken writes
        before = self.kept()
        with mock.patch.object(console_journal, "_now", return_value=2 ** 33):  # past the packet's expiry
            self.assertEqual(self.decide("/packets/approve", id=self.proposed, revision=rev, signature="SIG")[0], 409)
        self.assertEqual(self.kept(), before)
        self.assertEqual([(e["action"], e["target_id"], e["value"]) for e in self.lines()],
                         [("packet_approve", self.proposed, "SIG"), ("packet_reject", self.approved_packet, "no"),
                          ("retract", LINE, ""), ("off", "switch", ""), ("kill", "switch", "")])
        packets, public = html.unescape(self.get("/packets")), html.unescape(self.get("/public-updates"))
        self.assertIn("pending apply: packet_approve", packets)
        self.assertIn("pending apply: packet_reject", packets)
        self.assertIn("pending apply: retract", public)
        self.assertIn("pending apply: kill (" + console_journal.LATER, public)
        self.assertEqual({r["id"]: r["status"] for r in pp.pending(self.live)},
                         {self.proposed: "proposed", self.approved_packet: "approved"})
        self.assertEqual(pu.switch_state(self.live, read_only=True), "OFF")
        self.assertEqual(tree_state(self.live), live_before)

    def test_send_is_not_found_and_no_writer_or_live_reader_runs_in_journal_mode(self):
        self.make_export()
        self.up()
        boom = AssertionError("a writer or live reader ran")
        targets = [(aq, n) for n in ("approve", "reject", "edit", "load_queue", "approval_payload")]
        targets += [(pp, n) for n in ("approve", "decide", "payload", "pending", "status")]
        targets += [(pu, n) for n in ("retract", "turn_off", "kill")]
        targets += [(approval, "verify"), (smtplib, "SMTP"), (console_manual_events, "append")]
        for module, name in targets:
            patch = mock.patch.object(module, name, side_effect=boom)
            patch.start()
            self.addCleanup(patch.stop)
        spy = OpenSpy(self.root)
        with mock.patch.object(os, "open", spy):
            for path in ("/", "/next-steps", "/review?id=" + self.pending_id, "/packets", "/oversight",
                         "/public-updates"):
                self.get(path)
            self.get("/send?id=" + self.approved_id, 404)
            before = self.kept()
            self.assertEqual(self.decide("/send", id=self.approved_id)[0], 404)
            self.assertEqual(self.kept(), before)
            self.assertEqual(self.decide("/approvals/reject", id=self.pending_id, reason="no")[0], 303)
            self.assertEqual(self.decide("/packets/reject", id=self.proposed, revision="0", reason="no")[0], 303)
            self.assertEqual(self.decide("/public-updates/off")[0], 303)
        self.assertEqual(spy.writes, [])
        self.assertGreater(spy.opened, 20)
        self.assertEqual(len(self.lines()), 3)

    def test_applied_entries_drop_out_and_refused_ones_show_their_code(self):
        self.make_export()
        self.up()
        self.decide("/approvals/reject", id=self.pending_id, reason="no")
        self.decide("/approvals/edit", id=self.pending_id, body="text", expected_revision="0")
        first, second = (e["entry_id"] for e in self.lines())
        self.make_export(RUN2, set_manifest(applied_journal_ids=[first]))
        self.assertIn("pending apply: edit", self.get("/review?id=" + self.pending_id))
        self.make_export(RUN3, set_manifest(applied_journal_ids=[first, second]))
        self.assertNotIn("pending apply", self.get("/review?id=" + self.pending_id))
        self.make_export(RUN4, set_manifest(applied_journal_ids=[first], apply_outcomes={second: {"refusal": "stale_revision"}}))
        page = self.get("/review?id=" + self.pending_id)
        self.assertIn("not applied: stale_revision", page)  # kept in Technical details
        # AGE-3184: G reads the refusal in words; the saved note and its code stay in the closed box.
        from tests.records.test_console_copy import visible_text
        self.assertIn("Your last choice here could not be used. Technical details say why.", visible_text(page))
        self.assertNotIn("stale_revision", visible_text(page))

    def test_pending_history_is_item_and_project_scoped_and_terminal_refusal_is_not_deferred(self):
        self.make_export()
        self.up()
        pin = console_snapshot.Pinner(str(self.root)).pin()
        console_journal.append(str(self.j), pin, "operator", "/approvals/edit", "edit", self.pending_id, 0, "new words")
        edit = self.lines()[0]["entry_id"]
        console_journal.append(str(self.j), pin, "operator", "/approvals/reject", "reject", self.pending_id, 0, "later")
        self.assertTrue(console_journal.pending_edit(self.server, self.pending_id))
        before = (self.j / console_journal.FILE).read_bytes()
        response = self.decide("/approvals/approve", id=self.pending_id, signature="old signature")
        self.assertEqual(response[0], 409)
        self.assertIn("approve_edit_pending", response[2])
        self.assertEqual((self.j / console_journal.FILE).read_bytes(), before)
        self.assertFalse(console_journal.pending_edit(self.server, self.approved_id))
        self.make_export(RUN2, set_manifest(apply_outcomes={edit: {"outcome": "DEFERRED"}}))
        self.assertTrue(console_journal.pending_edit(self.server, self.pending_id))
        self.make_export(RUN3, set_manifest(apply_outcomes={edit: {"outcome": "STALE_REVISION", "refusal": "STALE_REVISION"}}))
        self.assertFalse(console_journal.pending_edit(self.server, self.pending_id))
        self.assertIn('id="approval-payload"', self.get("/review?id=" + self.pending_id))

    def test_a_saved_edit_keeps_the_drafts_own_status_and_never_promises_it_takes_effect(self):
        # AGE-3184 RETURN at e8b96a37: a saved edit replaced the status line with "It takes effect after the next records
        # update", hiding that the copy was already approved, and promising an edit that apply may defer or refuse.
        from campaign_tool.records import console_review
        from tests.records.test_console_copy import visible_text
        import re
        self.make_export()
        self.up()
        status = lambda: re.search(r'<p role="status">(.*?)</p>', self.get("/review?id=" + self.approved_id), re.S)[1]
        before = status()
        self.assertTrue(before)
        pin = console_snapshot.Pinner(str(self.root)).pin()
        console_journal.append(str(self.j), pin, "operator", "/approvals/edit", "edit", self.approved_id, 0, "new words")
        edit = self.lines()[0]["entry_id"]
        for run, outcomes in ((None, None), (RUN2, {edit: {"outcome": "DEFERRED"}})):
            if run:
                self.make_export(run, set_manifest(apply_outcomes=outcomes))
            line = status()
            self.assertTrue(line.startswith(before), line)  # the draft's own status first, unchanged
            self.assertIn(console_review.SAVED_WAITING, html.unescape(line))
            page = visible_text(self.get("/review?id=" + self.approved_id))
            self.assertNotIn("takes effect", page)
            # AGE-3184 RETURN at d9e40b6d: a deferred choice stays waiting with no reason after that update, so the
            # waiting line never promises what the next update does or that this page will say why.
            for promise in ("The next records update uses", "says why it could not", "next records update uses it"):
                self.assertNotIn(promise, html.unescape(line))
            self.assertNotIn("could not be used", html.unescape(line))
        self.make_export(RUN3, set_manifest(apply_outcomes={edit: {"outcome": "STALE_REVISION", "refusal": "stale_revision"}}))
        line = html.unescape(status())
        self.assertTrue(line.startswith(html.unescape(before)), line)
        self.assertIn("Your last choice here could not be used.", line)
        self.assertNotIn(console_review.SAVED_WAITING, line)

    def test_an_unreadable_journal_fails_closed(self):
        self.make_export()
        self.up()
        (self.j / console_journal.FILE).write_text("not json\n")
        for path in ("/", "/review?id=" + self.pending_id):
            self.assertIn("journal_unavailable", self.get(path, 503))
        self.assertEqual(self.decide("/approvals/reject", id=self.pending_id, reason="no")[0], 503)
        self.assertEqual((self.j / console_journal.FILE).read_text(), "not json\n")

    def test_a_journal_past_its_size_cap_is_refused_not_grown_or_crashed_on(self):
        self.make_export()
        self.up()
        self.assertEqual(self.decide("/approvals/reject", id=self.pending_id, reason="no")[0], 303)
        with mock.patch.object(console_journal, "MAX_JOURNAL", 50):
            self.assertIn("journal_unavailable", self.get("/", 503))  # reading refuses an oversize file
            with self.assertRaises(console_journal.JournalError):
                console_journal.append(str(self.j), console_snapshot.Pinner(str(self.root)).pin(), "a", "/x", "reject", "t", 0, "v")
        self.assertEqual(len(self.lines()), 1)

    def test_without_a_journal_every_post_stays_refused_and_nothing_is_journaled(self):
        self.make_export()
        Panel.up(self)
        self.assertEqual(self.decide("/approvals/reject", id=self.pending_id, reason="no")[:2], (503, None))
        self.assertNotIn("<form", self.get("/review?id=" + self.pending_id))
        self.assertEqual(self.lines(), [])

    def test_a_deferred_choice_waits_without_a_promise_and_a_refused_one_says_so(self):
        # AGE-3184 RETURN at 9da85cbd: apply can defer a saved choice with no refusal (an unreadable store), so after
        # that records update it is still shown as waiting, with no reason. The waiting words on update packets,
        # public updates and next steps must never promise what the next update does or that the page says why.
        from campaign_tool.records import console_oversight, console_packets, console_page_next_steps
        self.make_export()
        console_journal.append(str(self.j), console_snapshot.Pinner(str(self.root)).pin(), "operator",
                               "/approvals/edit", "edit", self.approved_id, 0, "new words")
        entry = self.lines()[0]["entry_id"]
        words = (console_packets._saved, console_oversight._saved_note, console_page_next_steps._step_saved)
        for run, outcomes in ((None, None), (RUN2, {entry: {"outcome": "DEFERRED"}})):
            if run:
                self.make_export(run, set_manifest(apply_outcomes=outcomes))
            note = console_journal.overlay(str(self.j), console_snapshot.Pinner(str(self.root)).pin())[self.approved_id]
            for say in words:
                line = say(note)
                self.assertIn("saved but not used yet", line)
                self.assertIn("A later records update may use it or turn it down.", line)
                for promise in ("next records update uses", "says why it could not", "could not be used"):
                    self.assertNotIn(promise, line)
        self.make_export(RUN3, set_manifest(apply_outcomes={entry: {"outcome": "STALE_REVISION",
                                                                    "refusal": "stale_revision"}}))
        note = console_journal.overlay(str(self.j), console_snapshot.Pinner(str(self.root)).pin())[self.approved_id]
        for say in words:
            self.assertIn("could not be used. Technical details say why.", say(note))
            self.assertNotIn("not used yet", say(note))

    def test_a_refused_choice_says_why_in_words(self):
        # AGE-3184 live census 12-15: Approve read "Your last choice here could not be used. Technical details say
        # why." Contract: for each refusal code console_apply writes, every page that shows the saved note gives the
        # reason in words, never the code; an unknown code still points at Technical details. Fails if a known
        # reason is dropped, the code is shown, or an off/kill note's tail hides the reason.
        from campaign_tool.records import (console_layout, console_ocr, console_oversight, console_packets, console_page_next_steps,
                                           console_review)
        self.make_export()
        self.up()
        console_journal.append(str(self.j), console_snapshot.Pinner(str(self.root)).pin(), "operator",
                               "/approvals/edit", "edit", self.approved_id, 0, "new words")
        entry = self.lines()[0]["entry_id"]
        self.make_export(RUN2, set_manifest(apply_outcomes={entry: {"outcome": "STALE_REVISION",
                                                                    "refusal": "STALE_REVISION"}}))
        note = console_journal.overlay(str(self.j), console_snapshot.Pinner(str(self.root)).pin())[self.approved_id]
        self.assertEqual(note, "not applied: STALE_REVISION")
        why = "It changed after you decided. Decide again if you still want it."
        self.assertEqual([say(note) for say in (console_page_next_steps._step_saved, console_oversight._saved_note, console_packets._saved)],
                         ["Your last choice here could not be used. " + why] * 2 +
                         ["Your last decision could not be used. " + why])
        self.assertEqual(html.unescape(console_review.saved_status({"pending_apply": note}, "Waiting for you.")),
                         "Waiting for you. Your last choice here could not be used. " + why)
        self.assertEqual(console_ocr.status_words({"state": "pending", "pending_apply": note}),
                         "Awaiting confirmation. Your last choice could not be used. " + why)
        from tests.records.test_console_copy import visible_text
        page = visible_text(self.get("/review?id=" + self.approved_id))
        self.assertIn("could not be used. " + why, page)
        self.assertNotIn("STALE_REVISION", page)
        for code, reason in console_layout.REFUSAL_REASONS.items():
            for tail in ("", " (%s)" % console_journal.LATER):  # an off/kill note carries the later-apply tail
                with self.subTest(code=code, tail=bool(tail)):
                    said = console_layout.not_used("not applied: " + code + tail)
                    self.assertEqual(said, "Your last choice here could not be used. " + reason)
                    self.assertNotIn(code, said)
        for unknown in ("not applied: REFUSED queue_io", "not applied: stale_revision", "not applied:", "not applied: x (y)"):
            with self.subTest(unknown=unknown):
                self.assertEqual(console_layout.not_used(unknown),
                                 "Your last choice here could not be used. Technical details say why.")


class StartRefusals(Journal):
    def refused(self, code, **kw):
        with self.assertRaises(ap.PanelError) as caught:
            ap.build_server(run_id="auto", actor="operator", system=False, export_root=str(self.root), **kw)
        self.assertEqual(caught.exception.code, code)

    def test_the_journal_needs_an_export_and_a_private_real_directory_outside_it(self):
        with self.assertRaises(ap.PanelError) as caught:
            ap.build_server(str(self.live), RUN, actor="operator", system=False, decisions_dir=str(self.j))
        self.assertEqual(caught.exception.code, "journal_needs_export")
        inside = self.root / "journal"
        inside.mkdir(mode=0o700)
        around = self.tmp / "around"
        around.mkdir(mode=0o700)
        link = self.tmp / "link"
        link.symlink_to(self.j)
        loose = self.tmp / "loose"
        loose.mkdir(mode=0o750)
        os.chmod(loose, 0o750)
        for path in (str(inside), str(self.root), str(link), str(loose), "relative", str(self.tmp / "absent")):
            self.refused("decisions_dir_invalid", decisions_dir=path)
        self.assertEqual(console_journal.check_dir(str(self.j), str(self.root)), None)

    def test_command_line_refusals(self):
        base = ["--run-id", "auto", "--actor", "operator", "--port", "1"]
        for args, code in ((["--project", str(self.live), "--decisions-dir", str(self.j), "--run-id", RUN, "--actor", "o"],
                            "journal_needs_export"),
                           (["--export-root", str(self.root), "--decisions-dir", str(self.root / "j")] + base,
                            "decisions_dir_invalid")):
            with redirect_stderr(io.StringIO()) as err:
                self.assertEqual(ap.main(args), 2, args)
            self.assertIn(code, err.getvalue())


class FormTokenAcrossRestarts(Journal):
    """G card 54 (AGE-3184): a page opened before a console restart still saves after it."""

    def setUp(self):
        super().setUp()
        self.make_export()

    def start(self, **kw):
        server = ap.build_server(run_id="auto", actor="operator", system=False, export_root=str(self.root), **kw)
        server.server_close()
        return server.csrf_token

    def test_a_form_from_before_a_restart_saves_after_it(self):
        old = self.start(decisions_dir=str(self.j))  # the console before the restart; G's page carries this token
        self.up()  # the restarted console
        status, _, _ = self.decide("/approvals/edit", id=self.pending_id, body="typed before the restart",
                                   expected_revision="0", csrf_token=old)
        self.assertEqual(status, 303)
        self.assertEqual([e["action"] for e in self.lines()], ["edit"])
        self.assertEqual(self.server.csrf_token, old)
        path = self.j / console_journal.FORM_TOKEN
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(path.read_text(), old)
        self.assertFalse((self.j / console_journal.FORM_TOKEN_TMP).exists())

    def test_without_a_journal_each_start_has_its_own_token_and_writes_no_file(self):
        before = sorted(os.listdir(self.j))
        self.assertNotEqual(self.start(), self.start())
        self.assertEqual(sorted(os.listdir(self.j)), before)

    def test_two_starts_at_once_share_one_token(self):
        import threading
        for round_ in range(5):
            journal = self.tmp / ("race%d" % round_)
            journal.mkdir(mode=0o700)
            tokens, gate = [], threading.Barrier(2)

            def start():
                gate.wait()
                tokens.append(self.start(decisions_dir=str(journal)))
            threads = [threading.Thread(target=start) for _ in range(2)]
            [t.start() for t in threads]
            [t.join() for t in threads]
            self.assertEqual(len(tokens), 2)
            self.assertEqual(tokens[0], tokens[1])
            self.assertEqual((journal / console_journal.FORM_TOKEN).read_text(), tokens[0])

    def test_a_temp_file_left_by_a_crash_does_not_stop_the_start(self):
        (self.j / console_journal.FORM_TOKEN_TMP).write_text("half a tok")
        token = self.start(decisions_dir=str(self.j))
        self.assertEqual((self.j / console_journal.FORM_TOKEN).read_text(), token)
        self.assertEqual(sorted(p.name for p in self.j.glob(console_journal.FORM_TOKEN_TMP + ".*")), [])

    def test_a_start_comes_up_while_the_installer_holds_the_journal_lock(self):
        # The engine installer holds J/decisions.lock across the console restart it verifies (upgrade.py exclusion);
        # the 7e24540 switch failed because the new console waited for that lock and never came up.
        import fcntl
        import threading
        for name, made in (("token not made yet", False), ("token already made", True)):
            with self.subTest(name=name):
                journal = self.tmp / ("held-" + name.replace(" ", "-"))
                journal.mkdir(mode=0o700)
                first = self.start(decisions_dir=str(journal)) if made else None
                lock = os.open(journal / console_journal.LOCK, os.O_RDWR | os.O_CREAT, 0o600)
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX)
                    tokens = []
                    thread = threading.Thread(target=lambda: tokens.append(self.start(decisions_dir=str(journal))),
                                              daemon=True)
                    thread.start()
                    thread.join(timeout=10)
                    self.assertFalse(thread.is_alive(), "the start waited for the held journal lock")
                finally:
                    os.close(lock)
                self.assertEqual(tokens, [(journal / console_journal.FORM_TOKEN).read_text()])
                if made:
                    self.assertEqual(tokens, [first])

    def test_an_unusable_token_file_refuses_the_start_and_is_left_alone(self):
        path = self.j / console_journal.FORM_TOKEN
        good = "A" * 43
        other = self.tmp / "elsewhere"
        other.write_text(good)
        os.chmod(other, 0o600)
        for name, make in (("loose mode", lambda: (path.write_text(good), os.chmod(path, 0o644))),
                           ("empty", lambda: (path.write_text(""), os.chmod(path, 0o600))),
                           ("newline", lambda: (path.write_text(good + "\n"), os.chmod(path, 0o600))),
                           ("too short", lambda: (path.write_text(good[:-1]), os.chmod(path, 0o600))),
                           ("not token text", lambda: (path.write_text("!" * 43), os.chmod(path, 0o600))),
                           ("symlink", lambda: path.symlink_to(other)),
                           ("fifo", lambda: os.mkfifo(path, 0o600)),
                           ("directory", lambda: path.mkdir(mode=0o700))):
            with self.subTest(name=name):
                make()
                before = os.lstat(path), path.read_bytes() if stat.S_ISREG(os.lstat(path).st_mode) else None
                with self.assertRaises(ap.PanelError) as caught:
                    self.start(decisions_dir=str(self.j))
                self.assertEqual(caught.exception.code, "form_token_unusable")
                after = os.lstat(path), path.read_bytes() if stat.S_ISREG(os.lstat(path).st_mode) else None
                self.assertEqual((before[0].st_ino, before[0].st_mode, before[1]), (after[0].st_ino, after[0].st_mode, after[1]))
                path.rmdir() if path.is_dir() and not path.is_symlink() else path.unlink()
        self.assertEqual(other.read_text(), good)


if __name__ == "__main__":
    unittest.main()
