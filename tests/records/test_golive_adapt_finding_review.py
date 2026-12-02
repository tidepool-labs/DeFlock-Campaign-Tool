"""WP-16-1: stage 16 live evidence only for one human-reviewed finding at its exact revision.

Synthetic throughout: the real analysis fixture (export, sync, DAG to DONE, real second-reviewer fact check) and a throwaway SSH
key trusted in-process (tests.approval_signing), as in test_finding_review. Each test names the believable bug it catches.
"""
import contextlib
import csv
import io
import json
import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from campaign_tool import approval
from campaign_tool.records import finding_review as fr, golive_adapt_finding_review as ga, golive_record
from campaign_tool.records.run_stages import SANDBOX_MARKER
from tests.approval_signing import Signer
from tests.records import test_analysis_packet_outbox as to, test_analysis_tick as tt

NOW = datetime(2030, 1, 1, tzinfo=timezone.utc)
UNAVAILABLE = Path("/nonexistent/deflock-trust/approvers.allowed_signers")


class FindingReviewAdapterTests(unittest.TestCase):
    def setUp(self):
        self.o = to.PacketOutboxTests("test_empty_received_at_holds_the_finding_as_date_unavailable")
        self.o.start()
        self.addCleanup(self.o.doCleanups)
        self.root, self.slug = self.o.root, tt.SLUG
        os.chmod(self.root / ".analysis", 0o700)
        config = json.loads(self.o.t.config().read_text())
        self.findings = (Path(config["compare"]["f3"]["store"]) / "agencies" / self.slug / "runs" / config["review"]["run_date"]
                         / "FINDINGS.csv")

    def sha(self, finding):
        (row,) = [r for r in fr.list_findings(self.root, agency=self.slug) if r["finding_id"] == finding]
        return row["finding_sha256"]

    def assess(self, finding="N1", digest=None):
        return ga.assess(self.root, self.slug, finding, digest or self.sha(finding), NOW)

    def refused(self, code, finding="N1", digest=None):
        with self.assertRaises(ga.Refused) as caught:
            self.assess(finding, digest)
        self.assertEqual(caught.exception.args[0], code)

    def edit(self, finding, **change):
        with open(self.findings, newline="") as handle:
            reader = csv.DictReader(handle)
            names, rows = list(reader.fieldnames or []), list(reader)
        with open(self.findings, "w", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=names, lineterminator="\n")
            writer.writeheader()
            writer.writerows(dict(r, **change) if r["finding_id"] == finding else r for r in rows)

    def tree(self):
        return {p.relative_to(self.root).as_posix(): p.read_bytes() for p in self.root.rglob("*") if p.is_file()}

    def test_1_reviewed_finding_binds_revision_reviewer_and_sources_and_records_as_stage_16(self):
        # Bug caught: a row that drops the reviewer, revision or source locator, or that the real recorder rejects.
        self.o.review("N1")
        before = self.tree()
        row, counts = self.assess()
        self.assertEqual(self.tree(), before)  # read-only: no journal append, no outbox file
        self.assertEqual((row["stage"], row["kind"], row["result"], row["actor"], row["engine"], row["codes"]),
                         ("16", "live", "pass", "operator", None, []))
        self.assertEqual(row["source"]["schema"], ga.SCHEMA)
        self.assertEqual((counts["finding_id"], counts["finding_sha256"], counts["reviewer"], counts["sources"]),
                         ("N1", self.sha("N1"), self.o.signer.principal, 1))
        (entry,) = [json.loads(x) for x in (self.root / ".analysis" / "finding-reviews.jsonl").read_text().splitlines()]
        self.assertEqual(counts["reviewed_at"], entry["at"])
        dump = json.dumps([row, counts])
        self.assertNotIn("search-purpose", dump)  # no finding text leaves the adapter
        with tempfile.TemporaryDirectory() as scratch:
            evd = Path(scratch) / "evd"
            evd.mkdir()
            receipt = Path(scratch) / "live.json"
            receipt.write_text(json.dumps([dict(row, recorded_at="2026-01-01T00:00:00Z")]))
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(golive_record.main(["live", str(receipt), "--evidence", str(evd), "--stage", "16"]), 0)
            self.assertEqual(len(list(evd.glob("*-16-live-*.json"))), 1)

    def test_2_binding_digest_changes_with_the_source_locator_and_the_journal(self):
        # Bug caught: a digest that does not cover the journal state, so a later decision could reuse an old row.
        self.o.review("N1")
        first = self.assess()[0]["source"]["sha256"]
        self.assertEqual(self.assess()[0]["source"]["sha256"], first)  # deterministic for the same inputs
        with mock.patch.object(approval, "TRUSTED_SIGNERS", UNAVAILABLE):
            fr.reject(self.root, self.slug, "O1", "unrelated decision")  # another finding's entry moves the tail
        self.assertNotEqual(self.assess()[0]["source"]["sha256"], first)

    def test_3_proposal_only_finding_is_refused(self):
        # Bug caught: counting a model PUBLIC-OK finding (facts checked, no human approve) as reviewed.
        self.o.review("N1", approve=False)
        self.refused("FINDING_UNREVIEWED")

    def test_4_approved_finding_with_an_unchecked_fact_is_held(self):
        # Bug caught: trusting the signature alone while the packet step would still hold the finding.
        self.o.approve_finding("N1")  # signed, but no second-reviewer fact check
        self.refused("FINDING_HELD")

    def test_5_changed_finding_is_stale_and_its_new_text_unreviewed(self):
        # Bug caught: a review of an older revision counting for edited text, or a caller-named stale revision passing.
        self.o.review("N1")
        old = self.sha("N1")
        self.edit("N1", claim="The sample search log lacks a purpose field.")
        self.refused("FINDING_STALE", digest=old)
        self.refused("FINDING_UNREVIEWED")
        self.refused("FINDING_STALE", digest="0" * 64)
        self.refused("FINDING_STALE", digest="not-a-digest")

    def test_6_rejected_deferred_and_untrusted_signer_are_refused(self):
        # Bug caught: a rejection, an unavailable anchor or a no-longer-trusted key yielding a pass.
        self.o.review("N1")
        for patch in (mock.patch.object(approval, "TRUSTED_SIGNERS", UNAVAILABLE),
                      mock.patch.object(approval, "SSH_KEYGEN", Path("/nonexistent/ssh-keygen"))):
            with patch:
                self.refused("FINDING_REVIEW_DEFERRED")
        other = Signer("other@example.invalid")
        self.addCleanup(other.close)
        with mock.patch.object(approval, "TRUSTED_SIGNERS", other.signers):
            self.refused("FINDING_UNREVIEWED")
        with mock.patch.object(approval, "TRUSTED_SIGNERS", UNAVAILABLE):
            fr.reject(self.root, self.slug, "N1", "overreaches")
        self.refused("FINDING_REJECTED")

    def test_7_unknown_finding_tampered_journal_and_sandbox_are_refused(self):
        # Bug caught: a missing id passing, a broken chain read as empty, or a rehearsal sandbox recorded as live.
        self.o.review("N1")
        self.refused("FINDING_NOT_FOUND", finding="ZZ", digest="0" * 64)
        marker = self.root / SANDBOX_MARKER
        marker.write_text("")
        self.refused("FINDING_EVIDENCE_SANDBOX")
        marker.unlink()
        journal = self.root / ".analysis" / "finding-reviews.jsonl"
        journal.write_bytes(journal.read_bytes().replace(b'"approve"', b'"approve" '))
        self.refused("FINDING_REVIEW_DEFERRED")  # the engine defers on an unreadable chain; never a pass

    def test_8_cli_prints_one_row_or_one_code(self):
        # Bug caught: the CLI printing a row on refusal or exiting 0 without one.
        self.o.review("N1")
        args = ["--root", str(self.root), "--agency", self.slug, "--finding-id", "N1", "--finding-sha256", self.sha("N1")]
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(ga.main(args + ["--json"]), 0)
        (row,) = json.loads(out.getvalue())
        self.assertEqual(row["stage"], "16")
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            self.assertEqual(ga.main(args[:-1] + ["0" * 64, "--json"]), 2)
        self.assertEqual((out.getvalue(), err.getvalue()), ("", "FINDING_STALE\n"))


if __name__ == "__main__":
    unittest.main()
