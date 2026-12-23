"""DF2007-06: the next ``records analysis-tick --from-journal`` applies journaled console finding decisions, receipted, before staging.

Real chain: console POST -> decision journal -> analysis-tick -> finding_review (the DF2007-05 writer) -> receipts -> packet outbox.
Synthetic only; the approver is a throwaway SSH key trusted in-process.
"""
import json
import os
import stat
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

from campaign_tool import approval
from campaign_tool.records import analysis_bridge as ab, console_apply, console_journal as cj, finding_review as fr, finding_review_apply as fa
from tests.approval_signing import Signer
from tests.records import test_analysis_runtime as cycle, test_console_findings as cf
from tests.records.test_console_export import tree_state
from tests.records.test_console_model import RUN


class FindingApply(cf.FindingConsole):
    def start(self):
        self.up_findings()

    def tick(self, *more):
        code, out = self.o.t.tick(*self.tick_args(*more))
        return code, out

    def lines_of(self, out, prefix="finding-decision"):
        return [line.split(" ", 2)[2] for line in out.splitlines() if line.startswith(prefix)]

    def receipts(self):
        path = self.ar / ".analysis" / "finding-decisions-applied.jsonl"
        return [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []

    def review_events(self):
        path = self.ar / ".analysis" / "finding-reviews.jsonl"
        return [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []

    def packet_line(self, out):
        return next(x for x in out.splitlines() if x.startswith("%s PACKET_" % self.slug))

    def test_journal_signed_approve_then_next_tick_stages_packet(self):
        self.start()
        signature = self.sign()
        self.assertEqual(self.post("approve", signature=signature)[0], 303)
        (entry,) = self.lines()
        self.assertEqual(self.o.outbox(), [])  # the console wrote nothing: still unreviewed and unstaged
        code, out = self.tick()
        self.assertEqual(code, 0, out)
        self.assertEqual(self.lines_of(out), ["finding_approve APPLIED"])
        self.assertLess(out.index("finding-decision"), out.index("PACKET_"))  # applied before any staging
        self.assertIn("PACKET_STAGED", self.packet_line(out))
        (path,) = self.o.outbox()
        self.assertEqual(json.loads(path.read_text())["packets"][0]["provenance"]["finding_id"], "N1")
        self.assertEqual([(e["decision"], e["entry_id"]) for e in self.review_events()], [("approve", entry["entry_id"])])
        (receipt,) = self.receipts()
        self.assertEqual((set(receipt), receipt["entry_id"], receipt["outcome"]), ({"entry_id", "at", "outcome"}, entry["entry_id"], "APPLIED"))
        self.assertEqual(stat.S_IMODE(os.stat(self.ar / ".analysis" / "finding-decisions-applied.jsonl").st_mode), 0o600)
        self.assertNotIn("SSH SIGNATURE", (self.ar / ".analysis" / "finding-decisions-applied.jsonl").read_text())
        code, out = self.tick()  # a repeat: no second review event, no second packet
        self.assertEqual((code, self.lines_of(out)), (0, ["finding_approve ALREADY"]))
        self.assertIn("PACKET_UNCHANGED", self.packet_line(out))
        self.assertEqual((len(self.review_events()), len(self.receipts()), self.o.outbox()), (1, 1, [path]))

    def rendered_cycle(self, decisions):
        """The real rendered run-analysis.sh over this analysis root -> its exit code and stdout."""
        c, b = cycle.AnalysisCycleTests("test_lane_off_is_a_no_op_without_docker_and_the_records_lock_is_never_made"), self.o.t.b
        c.root, c.project, c.tmp = self.ar, b.project, Path(tempfile.mkdtemp(dir=b.tmp))
        c.log, c.runtime = c.tmp / "docker.log", c.tmp / "runtime"
        os.chmod(self.ar, 0o700)
        c.runtime.mkdir()
        c.render(decisions=decisions)
        return c.cycle()

    def test_the_rendered_analysis_cycle_applies_a_console_decision(self):
        self.start()
        self.assertFalse(self.journal.exists())
        code, out = self.rendered_cycle(self.j)  # no decision recorded yet: an ordinary cycle
        self.assertEqual((code, self.receipts()), (0, []), out)
        self.post("reject", reason="Overstates what the log shows.")
        (entry,) = self.lines()
        code, out = self.rendered_cycle(None)  # a kit rendered without the journal leaves the decision waiting
        self.assertEqual((code, self.receipts()), (0, []), out)
        for _ in range(2):  # the second cycle changes nothing
            code, out = self.rendered_cycle(self.j)
            self.assertEqual(code, 0, out)
            self.assertEqual([(r["entry_id"], r["outcome"]) for r in self.receipts()], [(entry["entry_id"], "APPLIED")])
        self.assertEqual(self.frow()["review_state"], "rejected")
        self.assertEqual(self.o.outbox(), [])
        self.journal.write_text("not json\n")  # an unusable journal is reported, never skipped
        self.assertEqual(self.rendered_cycle(self.j)[0], 22)

    def test_the_rendered_analysis_cycle_stops_when_the_journal_path_is_unusable(self):
        """Only an absent journal in a searchable directory is "no decision yet"; the saved rejection is never passed over."""
        self.start()
        self.post("reject", reason="Overstates what the log shows.")
        saved = self.journal.with_name("saved.jsonl")
        self.journal.rename(saved)

        def stopped(decisions=self.j):
            ticks = [e for e in ab._ledger(self.ar) if e["kind"] == "tick"]
            self.assertEqual(self.rendered_cycle(decisions)[0], 22)
            self.assertEqual([e for e in ab._ledger(self.ar) if e["kind"] == "tick"], ticks)
            self.assertEqual((self.receipts(), self.o.outbox()), ([], []))

        with self.subTest("missing directory"):
            stopped(self.j.with_name("no-such-directory"))
        with self.subTest("directory in place of the journal"):
            self.journal.mkdir()
            stopped()
            self.journal.rmdir()
        with self.subTest("dangling symlink"):
            self.journal.symlink_to("gone.jsonl")
            stopped()
            self.journal.unlink()
        with self.subTest("unreadable journal"):
            saved.rename(self.journal)
            self.journal.chmod(0)
            stopped()
        with self.subTest("unsearchable directory"):
            self.j.chmod(0)
            try:
                stopped()
            finally:
                self.j.chmod(0o700)
        self.journal.chmod(0o600)  # usable again: the same rejection is applied once
        self.assertEqual(self.rendered_cycle(self.j)[0], 0)
        self.assertEqual([r["outcome"] for r in self.receipts()], ["APPLIED"])

    def test_reject_applies_private_reason_and_never_stages(self):
        self.start()
        self.post("reject", reason="Overstates what the log shows.")
        code, out = self.tick()
        self.assertEqual((code, self.lines_of(out)), (0, ["finding_reject APPLIED"]))
        self.assertIn("PACKET_ALL_HELD", self.packet_line(out))
        self.assertIn("FINDING_REJECTED=1", self.packet_line(out))
        self.assertEqual(self.o.outbox(), [])
        row = self.frow()
        self.assertEqual((row["review_state"], row["reason"], row["hold_code"]), ("rejected", "Overstates what the log shows.", "FINDING_REJECTED"))
        for name in ("finding-decisions-applied.jsonl", "analysis-ledger.jsonl"):  # the reason never reaches a receipt or the code-only ledger
            self.assertNotIn("Overstates", (self.ar / ".analysis" / name).read_text())

    def test_stale_claim_entry_is_receipted_stale_without_review(self):
        self.start()
        self.post("approve", signature=self.sign())
        self.edit_claim("A claim that changed after the page was loaded.")  # between journal and apply
        code, out = self.tick()
        self.assertEqual((code, self.lines_of(out)), (0, ["finding_approve STALE_FINDING"]))
        self.assertEqual(self.review_events(), [])  # a signature valid for the old finding appended nothing
        self.assertEqual(self.o.outbox(), [])
        self.assertEqual([r["outcome"] for r in self.receipts()], ["STALE_FINDING"])
        self.assertEqual(self.lines_of(self.tick()[1]), ["finding_approve ALREADY"])  # receipted once

    def test_an_existing_identical_event_does_not_skip_the_stale_check(self):
        self.start()
        signature = self.sign()
        self.post("approve", signature=signature)
        fr.approve(self.ar, self.slug, "N1", signature)  # same signature from the command line, without the entry id
        self.edit_claim("A claim that changed after the page was loaded.")
        code, out = self.tick()
        self.assertEqual((code, self.lines_of(out)), (0, ["finding_approve STALE_FINDING"]))
        self.assertEqual([r["outcome"] for r in self.receipts()], ["STALE_FINDING"])

    def test_an_existing_identical_event_does_not_skip_the_trust_check(self):
        self.start()
        signature = self.sign()
        self.post("approve", signature=signature)
        fr.approve(self.ar, self.slug, "N1", signature)
        with mock.patch.object(approval, "TRUSTED_SIGNERS", Path("/nonexistent/deflock-trust/approvers.allowed_signers")):
            code, out = self.tick()
        self.assertEqual((code, self.lines_of(out), self.receipts()), (0, ["finding_approve DEFERRED"], []))
        code, out = self.tick()  # trust restored: the event already there settles it
        self.assertEqual(self.lines_of(out), ["finding_approve APPLIED"])
        self.assertEqual(len(self.review_events()), 1)

    def test_one_bad_entry_does_not_block_a_healthy_one(self):
        self.start()
        pin = types.SimpleNamespace(source_project_id=self.pid, run_id=RUN, name="x")
        binding = fa.root_binding(self.ar)
        cj.append(str(self.j), pin, "operator", "/findings/review/reject", "finding_reject", self.slug + ":NOPE", "a" * 64,
                  cj._canon({"analysis_root_sha256": binding, "reason": "x"}), kind=cj.FINDING_KIND)
        self.post("reject", reason="Real reason.")
        code, out = self.tick()
        self.assertEqual((code, self.lines_of(out)), (0, ["finding_reject REFUSED finding_unknown", "finding_reject APPLIED"]))

    def test_root_mismatch_and_wrong_kind_are_not_consumed(self):
        self.start()
        pin = types.SimpleNamespace(source_project_id=self.pid, run_id=RUN, name="x")
        cj.append(str(self.j), pin, "operator", "/findings/review/reject", "finding_reject", self.slug + ":N1", self.frow()["finding_sha256"],
                  cj._canon({"analysis_root_sha256": "b" * 64, "reason": "other root"}), kind=cj.FINDING_KIND)
        code, out = self.tick()
        self.assertEqual((code, self.lines_of(out), self.receipts(), self.review_events()), (0, [], [], []))  # another root owns it
        # the project apply leaves a finding entry for the tick (no receipt, no permanent refusal) and still applies an old action
        self.decide("/approvals/reject", id=self.pending_id, reason="not ours")
        before = (self.live / "approvals" / console_apply.FILE).exists()
        self.assertEqual(self.apply(), ["ANALYSIS_TICK_REQUIRED", "APPLIED"])
        self.assertFalse(before)
        self.assertEqual(set(console_apply.receipts(self.live).values()), {"APPLIED"})
        self.assertEqual(self.row(self.pending_id)["status"], "rejected")

    def test_unavailable_trust_defers_and_a_forged_signature_is_refused_for_good(self):
        self.start()
        self.post("approve", signature=self.sign())
        with mock.patch.object(approval, "TRUSTED_SIGNERS", Path("/nonexistent/deflock-trust/approvers.allowed_signers")):
            code, out = self.tick()
        self.assertEqual((code, self.lines_of(out)), (0, ["finding_approve DEFERRED"]))
        self.assertEqual((self.receipts(), self.review_events(), self.o.outbox()), ([], [], []))  # not final: nothing receipted
        code, out = self.tick()  # trust restored
        self.assertEqual(self.lines_of(out), ["finding_approve APPLIED"])
        self.assertEqual(len(self.o.outbox()), 1)

    def test_a_malformed_or_untrusted_signature_is_a_final_refusal(self):
        self.start()
        stranger = Signer("stranger@example.invalid", trusted=False)
        self.addCleanup(stranger.close)
        self.post("approve", signature=stranger.sign(self.frow()["payload"].encode("utf-8")))
        code, out = self.tick()
        self.assertEqual((code, self.lines_of(out)), (0, ["finding_approve SIGNATURE_REFUSED"]))
        self.assertEqual((self.review_events(), self.o.outbox(), [r["outcome"] for r in self.receipts()]), ([], [], ["SIGNATURE_REFUSED"]))

    def test_crash_after_review_before_receipt_is_exactly_once(self):
        self.start()
        self.post("approve", signature=self.sign())
        (entry,) = self.lines()
        with mock.patch.object(fa, "_receipt", side_effect=OSError("disk")):
            code, out = self.tick()
        self.assertEqual(code, 1)
        self.assertIn("FINDING_APPLY_REFUSED finding_apply_io", out)
        self.assertEqual(([e["entry_id"] for e in self.review_events()], self.receipts(), self.o.outbox()), ([entry["entry_id"]], [], []))
        fr.reject(self.ar, self.slug, "N1", "Changed my mind.")  # a later, intervening decision stays effective
        code, out = self.tick()
        self.assertEqual((code, self.lines_of(out)), (0, ["finding_approve APPLIED"]))
        self.assertEqual([e["decision"] for e in self.review_events()], ["approve", "reject"])  # the approve was not replayed
        self.assertEqual(self.frow()["review_state"], "rejected")
        self.assertEqual(self.o.outbox(), [])

    def test_an_identical_decision_already_latest_is_receipted_before_any_write_and_never_replayed(self):
        self.start()
        signature = self.sign()
        self.post("approve", signature=signature)
        (entry,) = self.lines()
        fr.approve(self.ar, self.slug, "N1", signature)  # the same signature applied from the command line first
        with mock.patch.object(fa, "_receipt", side_effect=OSError("disk")):
            code, out = self.tick()
        self.assertEqual((code, self.receipts(), [e["decision"] for e in self.review_events()]), (1, [], ["approve"]))
        fr.reject(self.ar, self.slug, "N1", "Changed my mind.")  # a later decision, made while the receipt was missing
        code, out = self.tick()
        self.assertEqual((code, self.lines_of(out)), (0, ["finding_approve SUPERSEDED"]))
        self.assertEqual([e["decision"] for e in self.review_events()], ["approve", "reject"])  # the old approval was not replayed
        self.assertEqual((self.frow()["review_state"], self.o.outbox(), [r["entry_id"] for r in self.receipts()]), ("rejected", [], [entry["entry_id"]]))

    def test_dry_run_writes_nothing(self):
        self.start()
        self.post("approve", signature=self.sign())
        before = tree_state(self.ar)
        code, out = self.o.t.tick(*self.tick_args("--dry-run"))
        self.assertEqual((code, self.lines_of(out)), (0, ["finding_approve WOULD_APPLY"]))
        self.assertEqual(tree_state(self.ar), before)

    def test_an_unreadable_receipt_file_refuses_the_pass_before_any_staging(self):
        self.start()
        self.post("approve", signature=self.sign())
        receipts = self.ar / ".analysis" / "finding-decisions-applied.jsonl"
        receipts.write_text("{broken\n")
        os.chmod(receipts, 0o600)
        code, out = self.tick()
        self.assertEqual(code, 1)
        self.assertIn("FINDING_APPLY_REFUSED finding_receipts_unreadable", out)
        self.assertNotIn("PACKET_", out)
        self.assertEqual((self.review_events(), self.o.outbox()), ([], []))

    def test_the_journal_kind_is_strict_and_old_entries_stay_byte_compatible(self):
        pin = types.SimpleNamespace(source_project_id=self.pid, run_id=RUN, name="x")
        cj.append(str(self.j), pin, "operator", "/approvals/reject", "reject", "x", 0, "no")
        old = (self.j / cj.FILE).read_bytes()
        self.assertNotIn(b'"kind"', old)
        self.assertEqual(len(cj.parse(old)), 1)
        with self.assertRaises(cj.JournalError):  # an edited line no longer has its own id
            cj.parse(old.replace(b'"reject"', b'"approve"'))
        for action, kind in (("finding_approve", cj.FINDING_KIND), ("reject", "other_kind")):  # one entry each, alone in its own journal
            journal = self.tmp / ("j-" + action)
            journal.mkdir(mode=0o700)
            cj.append(str(journal), pin, "operator", "/x", action, "a:b", "c" * 64, "{}", kind=kind)
            with self.assertRaises(cj.JournalError):  # a malformed finding envelope and an unknown kind are never parsed
                cj.parse((journal / cj.FILE).read_bytes())


if __name__ == "__main__":
    unittest.main()
