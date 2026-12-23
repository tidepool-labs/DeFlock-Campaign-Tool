"""records decisions-apply: the console decision journal replayed on the live project inside the records run (DFGL-16C)."""
import errno
import html
import io
import json
import os
import shutil
import subprocess
import sys
import types
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from campaign_tool.records import approval_queue as aq
from campaign_tool.records import console_apply, console_export, console_journal
from campaign_tool.records import public_packets as pp
from campaign_tool.records import public_updates as pu
from tests.records.export_console import decisions_apply
from tests.records.test_console_export import tree_state
from tests.records.test_console_journal import Journal
from tests.records.test_console_model import RUN
from tests.records.test_console_oversight import candidate
from tests.records.test_correspondence_delegated import dir_sync_fails_after_rename

ROOT = Path(__file__).resolve().parents[2]
FOREIGN = "0" * 16


class Apply(Journal):
    def exported(self, name, ident):
        model = json.loads((self.root / "current" / "console-model" / name).read_text())
        return model["payloads"][ident]

    def sign(self, text):
        return self.signer.sign(text.encode())

    def journal_bytes(self):
        return (self.j / console_journal.FILE).read_bytes()

    def apply(self):
        code, ended, said = decisions_apply(self.live, self.j)
        self.assertEqual((code, said), (0, ""))
        return ended

    def row(self, ident):
        return next(r for r in aq.load_queue(self.live) if r["id"] == ident)

    def served(self, name):
        self.make_export(name)
        return self.get("/review?id=" + self.pending_id)


class FullCycle(Apply):
    def test_refresh_decide_apply_refresh_over_the_cli(self):
        self.make_export()
        self.up()
        self.assertEqual(self.decide("/approvals/reject", id=self.pending_id, reason="not ours", **{"return": "review"})[0], 303)
        (entry,) = self.lines()
        before = tree_state(self.live)
        result = subprocess.run([sys.executable, "-B", "-m", "campaign_tool.records", "decisions-apply", "--project",
                                 str(self.live), "--from-journal", "-"], input=self.journal_bytes(), cwd=ROOT,
                                capture_output=True)
        self.assertEqual((result.returncode, result.stderr), (0, b""))
        self.assertEqual(result.stdout.decode(), "decisions-apply: %s reject APPLIED\n" % entry["entry_id"][:12])
        self.assertEqual(self.row(self.pending_id)["status"], "rejected")
        self.assertNotEqual(tree_state(self.live), before)
        self.assertEqual(oct(os.stat(self.live / "approvals" / console_apply.FILE).st_mode & 0o777), "0o600")
        page = self.get("/review?id=" + self.pending_id)  # still export #1: the decision is pending apply
        self.assertIn("pending apply: reject", page)
        name = self.make_export(RUN + "-2")
        manifest = json.loads((self.root / "exports" / name / "EXPORT.json").read_text())
        self.assertEqual((manifest["applied_journal_ids"], manifest["apply_outcomes"]),
                         ([entry["entry_id"]], {entry["entry_id"]: {"outcome": "APPLIED"}}))
        model = json.loads((self.root / "current" / "console-model" / "queue.json").read_text())
        self.assertEqual({r["id"]: r["status"] for r in model["rows"]}[self.pending_id], "rejected")
        served = tree_state(self.root)
        page = self.get("/review?id=" + self.pending_id)
        self.assertIn("Turned down: not ours", page)
        self.assertNotIn("pending apply", page)
        self.assertEqual(tree_state(self.root), served)
        self.assertEqual(len(self.lines()), 1)  # the journal itself is never edited or truncated

    def test_reapplying_is_already_and_writes_nothing(self):
        self.make_export()
        self.up()
        self.decide("/approvals/reject", id=self.pending_id, reason="not ours")
        self.assertEqual(self.apply(), ["APPLIED"])
        queue, receipt = [(self.live / "approvals" / n).read_bytes() for n in ("queue.jsonl", console_apply.FILE)]
        self.assertEqual(self.apply(), ["ALREADY"])
        self.assertEqual([(self.live / "approvals" / n).read_bytes() for n in ("queue.jsonl", console_apply.FILE)],
                         [queue, receipt])
        self.server.actor = "operator-2"  # a second press of the same button: its own line, no second event
        self.assertEqual(self.decide("/approvals/reject", id=self.pending_id, reason="not ours")[0], 303)
        self.assertEqual(self.apply(), ["ALREADY", "APPLIED"])
        self.assertEqual((self.live / "approvals" / "queue.jsonl").read_bytes(), queue)


class Outcomes(Apply):
    def test_a_signature_over_the_exported_payload_approves_and_a_copy_id_payload_is_refused(self):
        self.make_export()
        self.up()
        payload = self.exported("queue.json", self.pending_id)
        self.assertIn("\nproject: " + self.pid + "\n", payload)
        copy_id = aq._project_id(self.tmp / "copy")
        refused = payload.replace("\nproject: " + self.pid + "\n", "\nproject: " + copy_id + "\n")
        self.assertNotEqual(refused, payload)
        self.assertEqual(self.decide("/approvals/approve", id=self.pending_id, signature=self.sign(refused))[0], 303)
        self.assertEqual(self.apply(), ["SIGNATURE_REFUSED"])
        self.assertEqual(self.row(self.pending_id)["status"], "pending")
        self.assertEqual(self.decide("/approvals/approve", id=self.pending_id, signature=self.sign(payload))[0], 303)
        self.assertEqual(self.apply(), ["ALREADY", "APPLIED"])  # a refused entry is not retried, the new decision is applied
        row = self.row(self.pending_id)
        self.assertEqual((row["status"], row["approval_evidence"]["project"]), ("approved", self.pid))
        name = self.make_export(RUN + "-3")
        manifest = json.loads((self.root / "exports" / name / "EXPORT.json").read_text())
        first, second = (e["entry_id"] for e in self.lines())
        self.assertEqual(manifest["applied_journal_ids"], [second])
        self.assertEqual(manifest["apply_outcomes"][first], {"outcome": "SIGNATURE_REFUSED", "refusal": "SIGNATURE_REFUSED"})
        page = self.get("/review?id=" + self.pending_id)
        self.assertIn("The signature was checked.", page)
        self.assertNotIn("pending apply", page)

    def test_an_edit_after_another_edit_is_stale_and_changes_nothing(self):
        self.make_export()
        self.up()
        self.assertEqual(self.decide("/approvals/edit", id=self.pending_id, body="mine", expected_revision="0")[0], 303)
        aq.edit(self.live, self.pending_id, "other", "theirs", expected_revision=0)
        self.assertEqual(self.apply(), ["STALE_REVISION"])
        self.assertEqual((self.row(self.pending_id)["body"], self.row(self.pending_id)["revision"]), ("theirs", 1))
        name = self.make_export(RUN + "-2")
        manifest = json.loads((self.root / "exports" / name / "EXPORT.json").read_text())
        self.assertEqual((manifest["applied_journal_ids"], list(manifest["apply_outcomes"].values())),
                         ([], [{"outcome": "STALE_REVISION", "refusal": "STALE_REVISION"}]))
        self.assertIn("not applied: STALE_REVISION", self.get("/review?id=" + self.pending_id))

    def test_a_foreign_project_entry_is_refused_unreceipted_and_nothing_is_applied(self):
        self.make_export()
        pin = types.SimpleNamespace(source_project_id=FOREIGN, run_id=RUN, name="x")
        console_journal.append(str(self.j), pin, "operator", "/approvals/reject", "reject", self.pending_id, 0, "no")
        before = tree_state(self.live)
        self.assertEqual(self.apply(), ["PROJECT_MISMATCH"])
        self.assertEqual(tree_state(self.live), before)
        self.assertEqual(self.row(self.pending_id)["status"], "pending")
        self.assertFalse((self.live / "approvals" / console_apply.FILE).exists())

    def test_packet_and_oversight_decisions_go_through_the_existing_writers(self):
        self.make_export()
        self.up()
        revision = self.packet_revision(self.proposed)
        self.decide("/packets/approve", id=self.proposed, revision=revision,
                    signature=self.sign(self.exported("packets.json", self.proposed)))
        self.decide("/public-updates/off")
        self.assertEqual(self.apply(), ["APPLIED", "APPLIED"])
        self.assertEqual(next(r for r in pp.status(self.live)["packets"] if r["id"] == self.proposed)["status"], "approved")
        self.decide("/packets/reject", id=self.approved_packet, revision=self.packet_revision(self.approved_packet), reason="no")
        pp.decide(self.live, self.approved_packet, "rejected", "someone", reason="late")  # decided elsewhere first
        self.assertEqual(self.apply(), ["ALREADY", "ALREADY", "INVALID_TRANSITION"])

    def test_a_damaged_journal_or_receipt_file_refuses_before_anything_is_applied(self):
        (self.j / console_journal.FILE).write_text('{"schema": "x"}\n')
        err = io.StringIO()
        with redirect_stderr(err):
            code = console_apply.main(["--project", str(self.live), "--from-journal", str(self.j / console_journal.FILE)])
        self.assertEqual((code, err.getvalue()), (1, "decisions-apply: refused (journal_invalid)\n"))
        self.assertFalse((self.live / "approvals" / console_apply.FILE).exists())
        (self.j / console_journal.FILE).unlink()
        self.make_export()
        self.up()
        self.decide("/approvals/reject", id=self.pending_id, reason="no")
        receipts = self.live / "approvals" / console_apply.FILE
        receipts.write_text("not json\n")
        os.chmod(receipts, 0o600)
        with redirect_stderr(err):
            code = console_apply.main(["--project", str(self.live), "--from-journal", str(self.j / console_journal.FILE)])
        self.assertEqual(code, 1)
        self.assertIn("receipts_invalid", err.getvalue())
        self.assertEqual(self.row(self.pending_id)["status"], "pending")
        with self.assertRaises(console_export.ExportError):  # an export never claims an unreadable receipt file is empty
            console_export.build(str(self.live), RUN, str(self.tmp / "unused"))


class Interrupted(Apply):
    """A run that dies after the live mutation but before its outcome line is receipted must replay to the true outcome."""

    def lose_outcomes(self):
        real = console_apply._receipt

        def receipt(project, ident, outcome, base=None):
            if outcome != console_apply.INTENT:
                raise OSError(errno.ENOSPC, "no space")
            return real(project, ident, outcome, base)
        return mock.patch.object(console_apply, "_receipt", receipt)

    def interrupted_run(self):
        err = io.StringIO()
        with self.lose_outcomes(), redirect_stdout(io.StringIO()), redirect_stderr(err):
            code = console_apply.main(["--project", str(self.live), "--from-journal", str(self.j / console_journal.FILE)])
        self.assertEqual((code, err.getvalue()), (1, "decisions-apply: refused (OSError)\n"))

    def entry(self, route, action, target, revision, value, actor="operator"):
        pin = types.SimpleNamespace(source_project_id=self.pid, run_id=RUN, name="x")
        return console_journal.append(str(self.j), pin, actor, route, action, target, revision, value)

    def assert_replays_to_applied(self, ident):
        self.assertEqual(console_apply.ledger(self.live)[0], {})  # no outcome was receipted ...
        self.assertEqual(list(console_apply.ledger(self.live)[1]), [ident])  # ... only the write-ahead line
        self.assertEqual(self.apply(), ["APPLIED"])
        self.assertEqual(console_apply.receipts(self.live), {ident: "APPLIED"})
        self.assertEqual(self.apply(), ["ALREADY"])
        name = self.make_export(RUN + "-2")
        manifest = json.loads((self.root / "exports" / name / "EXPORT.json").read_text())
        self.assertEqual((manifest["applied_journal_ids"], manifest["apply_outcomes"]),
                         ([ident], {ident: {"outcome": "APPLIED"}}))

    def test_an_edit_whose_receipt_failed_is_applied_not_stale_on_replay(self):
        self.make_export()
        self.up()
        self.decide("/approvals/edit", id=self.pending_id, body="mine", expected_revision="0")
        (entry,) = self.lines()
        self.interrupted_run()
        self.assertEqual((self.row(self.pending_id)["body"], self.row(self.pending_id)["revision"]), ("mine", 1))
        self.assert_replays_to_applied(entry["entry_id"])
        self.assertEqual((self.row(self.pending_id)["body"], self.row(self.pending_id)["revision"]), ("mine", 1))  # once

    def test_a_reject_and_an_approve_whose_receipt_failed_replay_to_applied(self):
        self.make_export()
        self.up()
        self.decide("/approvals/reject", id=self.pending_id, reason="not ours")
        (entry,) = self.lines()
        self.interrupted_run()
        self.assert_replays_to_applied(entry["entry_id"])
        self.assertEqual(self.row(self.pending_id)["status"], "rejected")

    def test_a_signed_approve_whose_receipt_failed_replays_to_applied(self):
        self.make_export()
        self.up()
        self.decide("/approvals/approve", id=self.pending_id,
                    signature=self.sign(self.exported("queue.json", self.pending_id)))
        (entry,) = self.lines()
        self.interrupted_run()
        self.assertEqual(self.row(self.pending_id)["status"], "approved")
        self.assert_replays_to_applied(entry["entry_id"])

    def test_packet_approve_whose_receipt_failed_replays_to_applied(self):
        self.make_export()
        self.up()
        self.decide("/packets/approve", id=self.proposed, revision=self.packet_revision(self.proposed),
                    signature=self.sign(self.exported("packets.json", self.proposed)))
        (entry,) = self.lines()
        self.interrupted_run()
        self.assertEqual(next(r for r in pp.status(self.live)["packets"] if r["id"] == self.proposed)["status"], "approved")
        self.assert_replays_to_applied(entry["entry_id"])

    def test_packet_reject_whose_receipt_failed_replays_to_applied(self):
        self.make_export()
        ident = self.entry("/packets/reject", "packet_reject", self.approved_packet,
                           int(self.packet_revision(self.approved_packet)), "no", actor="Operator (one)")
        self.interrupted_run()
        rejected = console_apply._events(pp, self.live)[-1]  # the packet journal refuses such a name: it is fitted to it
        self.assertEqual((rejected["event"], rejected["actor"], rejected["reason"]), ("rejected", "Operator -one-", "no"))
        self.assertEqual(next(r for r in pp.status(self.live)["packets"] if r["id"] == self.approved_packet)["status"],
                         "rejected")
        self.assert_replays_to_applied(ident)

    def test_an_oversight_retract_whose_receipt_failed_replays_to_applied(self):
        pu.init(self.live)
        cand = candidate()
        pu.propose(self.live, [cand])
        self.make_export()
        ident = self.entry("/public-updates/retract", "retract", cand["id"], 0, "undo")
        self.interrupted_run()
        self.assertEqual(pu.fold(console_apply._events(pu, self.live))[0][cand["id"]]["state"], "retracted")
        self.assert_replays_to_applied(ident)

    def test_a_lost_intent_applies_nothing_and_an_intent_without_a_landed_mutation_is_applied_once(self):
        self.make_export()
        self.up()
        self.decide("/approvals/reject", id=self.pending_id, reason="no")
        (entry,) = self.lines()
        real = console_apply._receipt

        def no_intent(project, ident, outcome, base=None):
            if outcome == console_apply.INTENT:
                raise OSError(errno.ENOSPC, "no space")
            return real(project, ident, outcome, base)
        before = tree_state(self.live)
        with mock.patch.object(console_apply, "_receipt", no_intent):
            self.assertEqual(self.apply(), ["DEFERRED"])  # no write-ahead line, so no mutation
        self.assertEqual((tree_state(self.live), self.row(self.pending_id)["status"]), (before, "pending"))
        base = console_apply._mark(self.live, console_journal.parse(self.journal_bytes())[0])
        console_apply._receipt(self.live, entry["entry_id"], console_apply.INTENT, base)  # died after intent, before mutation
        self.assertEqual(self.apply(), ["APPLIED"])
        self.assertEqual(self.row(self.pending_id)["status"], "rejected")

    def test_a_retry_after_a_deferred_attempt_and_an_intervening_edit_keeps_its_own_base(self):
        self.make_export()
        self.up()
        self.decide("/approvals/reject", id=self.pending_id, reason="no")
        (entry,) = self.lines()
        ident = entry["entry_id"]
        busy = aq.ApprovalQueueError("queue_busy")
        with mock.patch.object(aq, "reject", side_effect=busy):
            self.assertEqual(self.apply(), ["DEFERRED"])  # INTENT at base 0, the live writer failed before mutating
        self.assertEqual(console_apply.ledger(self.live), ({}, {ident: 0}))
        aq.edit(self.live, self.pending_id, "other", "someone else's edit", expected_revision=0)  # pending row -> revision 1
        self.interrupted_run()  # the retry rejects at revision 2 and loses its outcome line
        self.assertEqual((self.row(self.pending_id)["status"], self.row(self.pending_id)["revision"]), ("rejected", 2))
        self.assertEqual(console_apply.ledger(self.live), ({}, {ident: 1}))  # the retry's own, refreshed base
        self.assertEqual(self.apply(), ["APPLIED"])  # not INVALID_TRANSITION
        self.assertEqual(console_apply.receipts(self.live), {ident: "APPLIED"})
        self.assertEqual(self.row(self.pending_id)["revision"], 2)  # applied once

    def test_an_unsynced_decision_is_deferred_not_refused_and_the_retry_finds_it_landed(self):
        """#2232 RETURN x4: the reject is committed but its directory sync failed (queue_unsynced). The entry is not
        receipted as a refusal; the next run sees the landed mutation and records APPLIED without a second reject."""
        self.make_export()
        self.up()
        self.decide("/approvals/reject", id=self.pending_id, reason="no")
        real_reject = aq.reject

        def unsynced_reject(*args, **kwargs):
            with dir_sync_fails_after_rename([]):  # the barrier syncs; only the sync after the commit fails
                return real_reject(*args, **kwargs)
        with mock.patch.object(aq, "reject", unsynced_reject):
            self.assertEqual(self.apply(), ["DEFERRED"])
        self.assertEqual((self.row(self.pending_id)["status"], self.row(self.pending_id)["revision"]), ("rejected", 1))
        self.assertEqual(self.apply(), ["APPLIED"])
        self.assertEqual(self.row(self.pending_id)["revision"], 1)  # applied once

    def test_an_intent_is_not_an_outcome_and_a_damaged_intent_is_refused(self):
        self.make_export()
        self.up()
        self.decide("/approvals/reject", id=self.pending_id, reason="no")
        (entry,) = self.lines()
        console_apply._receipt(self.live, entry["entry_id"], console_apply.INTENT, 0)
        self.assertEqual(console_apply.ledger(self.live), ({}, {entry["entry_id"]: 0}))
        name = self.make_export(RUN + "-2")
        manifest = json.loads((self.root / "exports" / name / "EXPORT.json").read_text())
        self.assertEqual((manifest["applied_journal_ids"], manifest["apply_outcomes"]), ([], {}))
        receipts = self.live / "approvals" / console_apply.FILE
        receipts.write_text(json.dumps({"entry_id": "x", "outcome": "INTENT", "at": "t"}) + "\n")
        with self.assertRaises(aq.ApprovalQueueError):
            console_apply.ledger(self.live)


class StoreFaults(Apply):
    """An unreadable store says nothing about the decision: the entry is deferred (no receipt), never a final refusal."""

    def run_apply(self, project):
        return decisions_apply(project, self.j)

    def entry(self, pid, route, action, target, revision, value, actor="operator"):
        pin = types.SimpleNamespace(source_project_id=pid, run_id=RUN, name="x")
        return console_journal.append(str(self.j), pin, actor, route, action, target, revision, value)

    def test_a_moved_project_defers_its_queue_decisions_and_applies_them_once_readable(self):
        self.make_export()
        moved = self.tmp / "moved"
        shutil.copytree(self.live, moved, symlinks=True)  # its approvals still name the old path's project id
        new_pid = aq._project_id(moved)
        self.assertNotEqual(new_pid, self.pid)
        with self.assertRaises(aq.ApprovalQueueError) as raised:
            aq.load_queue(moved)
        self.assertEqual(raised.exception.code, "queue_invalid")
        ident = self.entry(new_pid, "/approvals/reject", "reject", self.pending_id, 0, "not ours")
        queue = moved / "approvals" / "queue.jsonl"
        before = tree_state(moved)
        for _ in range(2):  # not burned: the next pass is no ALREADY
            code, results, err = self.run_apply(moved)
            self.assertEqual((code, results), (0, ["DEFERRED"]))
            self.assertIn("deferred (store unreadable: queue_invalid)", err)
            self.assertEqual(tree_state(moved), before)  # no receipt, not even a write-ahead line
        self.assertFalse((moved / "approvals" / console_apply.FILE).exists())
        queue.write_bytes(queue.read_bytes().replace(self.pid.encode(), new_pid.encode()))  # the store is readable again
        self.assertEqual(self.run_apply(moved), (0, ["APPLIED"], ""))
        self.assertEqual(console_apply.receipts(moved), {ident: "APPLIED"})
        self.assertEqual(next(r for r in aq.load_queue(moved) if r["id"] == self.pending_id)["status"], "rejected")
        self.assertEqual(self.run_apply(moved), (0, ["ALREADY"], ""))

    def test_a_damaged_packet_or_public_updates_journal_defers_only_its_own_entries(self):
        pu.init(self.live)
        cand = candidate()
        pu.propose(self.live, [cand])
        self.make_export()
        self.entry(self.pid, "/approvals/reject", "reject", self.pending_id, 0, "no")
        packet = self.entry(self.pid, "/packets/reject", "packet_reject", self.approved_packet,
                            int(self.packet_revision(self.approved_packet)), "no")
        retract = self.entry(self.pid, "/public-updates/retract", "retract", cand["id"], 0, "undo")
        files = {name: self.live / name for name in (pp.JOURNAL, pu.JOURNAL)}
        good = {name: path.read_bytes() for name, path in files.items()}
        for path in files.values():
            path.write_bytes(path.read_bytes() + b"torn")
        code, results, err = self.run_apply(self.live)
        self.assertEqual((code, results), (0, ["APPLIED", "DEFERRED", "DEFERRED"]))  # the queue itself is readable
        self.assertEqual(err.count("deferred (store unreadable: journal_invalid)"), 2)
        self.assertEqual(set(console_apply.receipts(self.live).values()), {"APPLIED"})
        self.assertNotIn(packet, console_apply.receipts(self.live))
        self.assertNotIn(retract, console_apply.receipts(self.live))
        for name, path in files.items():
            path.write_bytes(good[name])
        self.assertEqual(self.run_apply(self.live), (0, ["ALREADY", "APPLIED", "APPLIED"], ""))

    def test_per_entry_refusals_stay_final(self):
        self.make_export()
        self.up()
        self.decide("/approvals/edit", id=self.pending_id, body="mine", expected_revision="0")
        aq.edit(self.live, self.pending_id, "other", "theirs", expected_revision=0)
        self.assertEqual(self.run_apply(self.live), (0, ["STALE_REVISION"], ""))
        self.assertEqual(self.run_apply(self.live), (0, ["ALREADY"], ""))
        self.assertEqual(set(console_apply.STORE_FAULTS) & set(console_apply.CODES), set())


class EditedApprovalCycle(Apply):
    def test_save_wait_apply_refresh_then_sign_exact_edited_export(self):
        self.make_export()
        self.up()
        old = self.approve_fields(self.pending_id)
        old_payload = self.exported("queue.json", self.pending_id)
        old_signature = self.sign(old_payload)
        body = "Edited complete words <unsafe>&\n" + "Long reviewed sentence. " * 500 + "EDITED-TAIL"
        other = self.row(self.approved_id)
        self.assertEqual(self.decide("/approvals/edit", id=self.pending_id, body=body, expected_revision="0")[0], 303)
        before = self.journal_bytes()
        for fields in (old, {**old, "body": body}):
            response = self.decide("/approvals/approve", id=self.pending_id, signature=old_signature, **fields)
            self.assertEqual(response[0], 409)
            self.assertEqual(self.journal_bytes(), before)
        # An unrelated action remains independently applicable while the edit is deferred.
        self.decide("/public-updates/off")
        before = self.journal_bytes()
        page = self.get("/review?id=" + self.pending_id)
        self.assertIn("Your edit is saved and still being applied", page)
        # AGE-3184 (#2372 RETURN rule): this edit is deferred, so the page never promises the next update shows it.
        self.assertIn("A later records update may use it or turn it down.", page)
        self.assertNotIn("after the next records update", page)
        # A pending draft has no approval to lose, so the page does not mention one (#2376 RETURN).
        self.assertIn("This page still shows the text from before your edit.", page)
        self.assertNotIn("earlier approval no longer counts", page)
        self.assertNotIn("No approval has been removed", page)
        self.assertNotIn('id="approval-payload"', page)
        self.assertNotIn('formaction="/approvals/approve"', page)
        self.assertEqual(self.decide("/approvals/approve", id=self.pending_id, signature=old_signature, **old)[0], 409)
        self.assertEqual(self.journal_bytes(), before)
        # Defer the edit; no receipt/export may pretend it applied.
        with mock.patch.object(aq, "edit", side_effect=aq.ApprovalQueueError("queue_busy")):
            self.assertEqual(self.apply(), ["DEFERRED", "APPLIED"])
        self.served(RUN + "-2")
        self.assertIn("Your edit is saved and still being applied", self.get("/review?id=" + self.pending_id))
        self.assertEqual(self.apply(), ["APPLIED", "ALREADY"])
        # The old pinned export remains unsignable even after live apply, until refresh.
        self.assertIn("Your edit is saved and still being applied", self.get("/review?id=" + self.pending_id))
        page = self.served(RUN + "-3")
        self.assertIn("EDITED-TAIL", page)
        self.assertIn("Edited complete words &lt;unsafe&gt;&amp;", page)
        self.assertNotIn("Your edit is saved and still being applied", page)
        fresh = self.approve_fields(self.pending_id)
        self.assertEqual((fresh["body"], fresh["expected_revision"]), (body, "1"))
        payload = self.exported("queue.json", self.pending_id)
        import hashlib
        self.assertIn(hashlib.sha256(body.encode()).hexdigest(), page)
        self.assertEqual(payload, aq.approval_payload(self.live, self.pending_id).decode())
        self.assertNotEqual(payload.split("sha256: ", 1)[1].splitlines()[0],
                            old_payload.split("sha256: ", 1)[1].splitlines()[0])
        self.assertNotEqual(payload, old_payload)
        self.assertIn("\nproject: " + self.pid + "\n", payload)
        before = self.journal_bytes()
        self.assertEqual(self.decide("/approvals/approve", id=self.pending_id, signature=old_signature, **old)[0], 409)
        self.assertEqual(self.journal_bytes(), before)
        self.assertEqual(self.decide("/approvals/approve", id=self.pending_id, signature=old_signature, **fresh)[0], 303)
        self.assertEqual(self.apply(), ["ALREADY", "ALREADY", "SIGNATURE_REFUSED"])
        self.assertEqual(self.row(self.pending_id)["status"], "pending")
        self.assertEqual(self.decide("/approvals/approve", id=self.pending_id, signature=self.sign(payload), **fresh)[0], 303)
        self.assertEqual(self.apply(), ["ALREADY", "ALREADY", "ALREADY", "APPLIED"])
        self.assertEqual(self.row(self.pending_id)["status"], "approved")
        self.assertEqual(self.row(self.approved_id), other)


class ApprovedRevisionCycle(Apply):
    def test_hosted_revise_waits_for_applied_edit_and_new_export(self):
        # A recorded mailbox copy would independently hide the manual handoff.
        ident = self.pending_id
        aq.approve(self.live, ident, {"kind": "ssh", "signature": self.signer.sign(aq.approval_payload(self.live, ident))})
        original = aq.history(self.live, ident)["original"]
        other = self.row(self.approved_id)
        handoff = ('id="send-yourself"', 'id="approved-message"')
        old = self.sign(aq.approval_payload(self.live, ident).decode())
        queue = self.live / "approvals/queue.jsonl"
        before = queue.read_bytes()
        self.make_export()
        self.up()
        page = self.get("/review?id=" + ident)
        self.assertIn("Revise; clears approval", page)
        self.assertNotIn('id="approval-payload"', page)
        self.assertIn('id="send-yourself"', page)
        self.assertIn('id="approved-message"', page)
        body = "\nRevised copy café <unsafe>&\n" + "complete words " * 500 + "NEW-TAIL"
        self.assertEqual(self.decide("/approvals/edit", id=ident, body=body, expected_revision="1")[0], 303)
        self.assertEqual(queue.read_bytes(), before)  # intent only
        self.assertEqual(self.row(ident)["status"], "approved")
        page = self.get("/review?id=" + ident)
        self.assertIn("Your edit is saved and still being applied", page)
        # AGE-3184 (#2376 RETURN): the stale copy says only what it shows, before and after the live apply.
        stale = ("This page still shows the text from before your edit. Once your edit is used, the earlier "
                 "approval no longer counts and the new text needs a new approval.")
        self.assertIn(stale, page)
        self.assertNotIn("No approval has been removed", page)
        self.assertNotIn("NEW-TAIL", page)
        self.assertFalse(any(marker in page for marker in handoff), "handoff shown before edit applies")
        self.assertEqual(self.apply(), ["APPLIED"])
        page = self.get("/review?id=" + ident)
        self.assertIn("Your edit is saved and still being applied", page)
        self.assertIn(stale, page)
        self.assertNotIn("No approval has been removed", page)
        self.assertFalse(any(marker in page for marker in handoff), "handoff shown on stale approved export")
        self.assertTrue(queue.read_bytes().startswith(before))
        row = self.row(ident)
        self.assertEqual((row["status"], row["revision"], row["body"]), ("pending", 2, body))
        self.assertEqual({"approval_evidence", "approved_by", "approval_unverified"} & set(row), set())
        self.assertEqual(aq.history(self.live, ident)["original"], original)
        self.make_export(RUN + "-2")
        page = self.get("/review?id=" + ident)
        self.assertIn("NEW-TAIL", page)
        self.assertNotIn("Your edit is saved and still being applied", page)
        self.assertFalse(any(marker in page for marker in handoff), "handoff shown on unsigned revision")
        self.assertEqual(self.decide("/approvals/approve", id=ident, signature=old)[0], 303)
        self.assertEqual(self.apply(), ["ALREADY", "SIGNATURE_REFUSED"])
        fresh = self.exported("queue.json", ident)
        self.assertEqual(fresh, aq.approval_payload(self.live, ident).decode())
        self.assertEqual(self.decide("/approvals/approve", id=ident, signature=self.sign(fresh))[0], 303)
        self.assertEqual(self.apply(), ["ALREADY", "ALREADY", "APPLIED"])
        self.assertEqual(self.row(ident)["status"], "approved")
        self.assertEqual(self.row(self.approved_id), other)
        page = self.get("/review?id=" + ident)
        self.assertFalse(any(marker in page for marker in handoff), "handoff shown before verified export")
        self.make_export(RUN + "-3")
        page = self.get("/review?id=" + ident)
        self.assertIn('id="send-yourself"', page)
        self.assertIn('<textarea id="approved-message" rows="12" readonly>\n'
                      + html.escape(body) + "</textarea>", page)

    def test_revoked_signer_edit_new_export_current_key_approval(self):
        from tests.approval_signing import Signer
        ident = self.approved_id
        new = Signer("replacement@example.invalid")
        self.addCleanup(new.close)
        with new.trust():
            self.make_export()
            self.up()
            page = self.get("/review?id=" + ident)
            self.assertIn("the key that signed it may no longer be trusted here", page)
            self.assertNotIn('id="approval-payload"', page)
            for route, fields in (("approve", {"signature": "sig"}), ("reject", {"reason": "no"})):
                self.assertEqual(self.decide("/approvals/" + route, id=ident, **fields)[0], 409)
            self.assertEqual(self.lines(), [])
            self.assertEqual(self.decide("/approvals/edit", id=ident, body="New current-key copy", expected_revision="1")[0], 303)
            self.assertEqual(self.apply(), ["APPLIED"])
            self.make_export(RUN + "-2")
            self.assertNotIn("approval_unverified", self.row(ident))
            payload = self.exported("queue.json", ident)
            self.assertEqual(self.decide("/approvals/approve", id=ident, signature=new.sign(payload.encode()))[0], 303)
            self.assertEqual(self.apply(), ["ALREADY", "APPLIED"])
            self.assertEqual(self.row(ident)["approved_by"], new.principal)
