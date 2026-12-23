"""Synthetic integration checks for reusable, offline gate entry points."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from campaign_tool.records.gates.reconcile_coverage import reconcile
from campaign_tool.records.gates.tests import test_gate


class PackagedGateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.sha = hashlib.sha256(b"synthetic document").hexdigest()

    def cli(self, *args):
        return subprocess.run([sys.executable, "-m", "campaign_tool.records", *map(str, args)],
                              capture_output=True, text=True)

    def test_all_commands_have_help(self):
        for cmd in ("validate-findings", "reconcile-coverage"):
            with self.subTest(command=cmd):
                result = self.cli(cmd, "--help")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("usage:", result.stdout)

    def test_empty_findings_are_not_ready(self):
        path = self.root / "findings.json"
        path.write_text("[]")
        result = self.cli("validate-findings", path, "--require-ready")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(json.loads(result.stdout)["ready"], 0)

    def test_duplicate_finding_ids_block(self):
        path = self.root / "findings.json"
        path.write_text(json.dumps([{"finding_id": "duplicate"}] * 2))
        result = self.cli("validate-findings", path, "--require-ready")
        self.assertEqual(result.returncode, 1)
        for finding in json.loads(result.stdout)["findings"]:
            self.assertIn("duplicate finding_id", finding["blockers"])

    def test_a_reviews_file_with_collection_errors_never_passes(self):
        fixture = test_gate.ReviewGateTest("runTest")
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        findings, reviews = self.root / "findings.json", self.root / "reviews.json"
        findings.write_text(json.dumps([fixture.f]))

        def ask(value):
            reviews.write_text(json.dumps(value))
            result = self.cli("validate-findings", findings, "--reviews", reviews, "--check-files", "--require-ready")
            return result.returncode, json.loads(result.stdout) if result.stdout else result.stderr.strip().split("\n")[-1]

        passing = fixture.reviews()
        for value in (passing, {"reviews": passing}, {"reviews": passing, "collection_errors": []}):
            code, report = ask(value)
            self.assertEqual((code, report["ready"], report["collection_errors"]), (0, 1, []))
        for errors in ([{"issue": "synthetic"}], None, {}, False):
            with self.subTest(errors=errors):
                code, report = ask({"reviews": passing, "collection_errors": errors})
                self.assertEqual((code, report["ready"], report["findings"][0]["blockers"]),
                                 (1, 0, ["review_collection_failed"]))
                self.assertTrue(report["collection_errors"])
        for value in (None, {"reviews": None}, {"approved": True}):
            with self.subTest(value=value):
                self.assertEqual(ask(value), (1, "ValueError: input must be an array or object with reviews"))
        # Reviews inside the finding count too, and like its status they do not change what was reviewed; they hide no failed collection.
        findings.write_text(json.dumps([{**fixture.f, "reviews": passing, "publication_status": "other", "gate_report": {}}]))
        self.assertEqual(ask([])[1]["ready"], 1)
        self.assertEqual(ask({"reviews": [], "collection_errors": ["synthetic"]})[1]["ready"], 0)

    def test_output_is_private_under_permissive_parent_umask(self):
        path = self.root / "findings.json"
        path.write_text("[]")
        output = self.root / "report.json"
        old = os.umask(0o022)
        try:
            result = self.cli("validate-findings", path, "--output", output)
        finally:
            os.umask(old)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(output.stat().st_mode & 0o777, 0o600)

    def test_reconcile_keeps_extraction_separate_from_review(self):
        summary, details = reconcile([{"sha256": self.sha, "stage": "complete"}], [])
        self.assertEqual(summary["intake_unique_hashes"], 1)
        self.assertEqual(summary["coverage_states"], {"no_analyst_digest": 1})
        self.assertEqual(details[0]["independent_legal_or_publication_approval"],
                         "not_established_by_this_report")

    def test_reconcile_rejects_duplicate_inventory(self):
        with self.assertRaisesRegex(ValueError, "duplicate"):
            reconcile([{"sha256": self.sha}] * 2, [])

    def test_reconcile_preserves_prior_full_partial_and_conflicts(self):
        inventory = [{"sha256": str(i) * 64} for i in range(1, 4)]
        digests = [{"sha256": str(i) * 64, "review_status": status,
                    "coverage": "page 1", "key_points": ["synthetic"]}
                   for i, status in ((1, "full"), (2, "partial"), (3, "full"), (3, "partial"))]
        summary, _ = reconcile(inventory, digests)
        self.assertEqual(summary["coverage_states"], {
            "author_declared_full": 1, "author_declared_partial": 1,
            "conflicting_coverage_declarations": 1})

    def test_reconcile_rejects_malformed_key_points_in_full_digest(self):
        inventory = [{"sha256": self.sha}]
        digest = {"sha256": self.sha, "review_status": "full", "coverage": "page 1"}
        # A truthy value is not enough: the digest must contain a list of text points.
        for key_points in ("synthetic", {"point": "synthetic"}, [], ["synthetic", 1]):
            with self.subTest(key_points=key_points):
                summary, details = reconcile(inventory, [dict(digest, key_points=key_points)])
                self.assertEqual(summary["coverage_states"], {"incomplete_digest": 1})
                self.assertEqual(summary["intake_unique_hashes"], 1)
                self.assertEqual(details[0]["analysis_state"], "incomplete_digest")

    def test_reconcile_cli_uses_configured_root(self):
        (self.root / "intake").mkdir()
        (self.root / "intake/all-agency-document-queue.jsonl").write_text(
            json.dumps({"sha256": self.sha}) + "\n")
        result = self.cli("reconcile-coverage", self.root)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["intake_unique_hashes"], 1)
        self.assertTrue((self.root / "DOCUMENT-REVIEW-QUEUE.jsonl").exists())


if __name__ == "__main__":
    unittest.main()
