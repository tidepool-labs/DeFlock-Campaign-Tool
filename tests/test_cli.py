"""Newly authored M0 regressions, not recovered historical tests.

All fixtures are synthetic and temporary. Tests exercise the campaign-folder commands;
passing structural review checks is not authenticated or substantive review.
Run from the repository root: python3 -B tests/test_cli.py -v
"""

import copy
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
from campaign_tool import cli, review


class StarterCLITests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="synthetic-cli-test-")
        self.addCleanup(self.temporary.cleanup)
        self.base = Path(self.temporary.name)
        self.root = self.base / "campaign"

    def run_cli(self, command, *arguments, returncode=0, root=None):
        result = subprocess.run(
            [sys.executable, "-B", "-m", "campaign_tool", command,
             "--directory", str(root or self.root), *map(str, arguments)],
            cwd=REPO_ROOT, capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(
            result.returncode, returncode,
            f"{command}: stdout={result.stdout!r}; stderr={result.stderr!r}",
        )
        self.assertNotIn("Traceback", result.stderr)
        if returncode == 0:
            self.assertEqual(result.stderr, "")
        return result

    def initialize(self):
        return self.run_cli(
            "init", "--name", "Synthetic Campaign", "--county",
            "Synthetic County", "--state", "ca",
        )

    def config(self):
        return json.loads((self.root / "campaign.json").read_text())

    def write_config(self, config):
        (self.root / "campaign.json").write_text(json.dumps(config))

    def test_init_safe_defaults(self):
        self.initialize()
        self.assertEqual(self.config(), {
            "schema_version": 1, "name": "Synthetic Campaign",
            "county": "Synthetic County", "state": "CA",
        })
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), ["campaign.json", "private"])

    def test_init_rejects_blank_names_counties_and_invalid_states(self):
        cases = [(field, value) for field in ("name", "county")
                 for value in ("", " ", "\t\n")]
        cases += [("state", value) for value in ("", "C", "CAL", "C1", " CA ")]
        for index, (field, value) in enumerate(cases):
            with self.subTest(field=field, value=value):
                values = {"name": "Synthetic", "county": "Synthetic", "state": "CA"}
                values[field] = value
                root = self.base / f"invalid-{index}"
                result = self.run_cli(
                    "init", "--name", values["name"], "--county", values["county"],
                    "--state", values["state"], root=root, returncode=1,
                )
                expected = ("State must be a two-letter code" if field == "state"
                            else "Missing campaign field: " + field)
                self.assertIn(expected, result.stderr)
                self.assertFalse((root / "campaign.json").exists())
                self.assertFalse((root / "private").exists())

    def test_a_folder_of_the_older_init_still_starts_a_records_project(self):
        self.initialize()
        self.write_config({**self.config(), "country": "US", "jurisdiction_verified": False, "law_package_status": "unreviewed",
                           "external_sends": "disabled", "publication": "manual", "newsletter": {"mode": "not_configured"}})
        project = self.base / "records"
        done = subprocess.run([sys.executable, "-B", "-m", "campaign_tool.records", "project-init", "--project", str(project), "--campaign-root", str(self.root)],
                              cwd=REPO_ROOT, capture_output=True, text=True, timeout=60)
        self.assertEqual((done.returncode, json.loads((project / "campaign.json").read_text())["display_name"]), (0, "Synthetic Campaign"), done.stderr)

    def test_init_refuses_to_overwrite_existing_campaign(self):
        self.initialize()
        original = (self.root / "campaign.json").read_bytes()
        result = self.run_cli(
            "init", "--name", "Replacement", "--county", "Other Synthetic",
            "--state", "NY", returncode=1,
        )
        self.assertIn("Stopped:", result.stderr)
        self.assertEqual((self.root / "campaign.json").read_bytes(), original)

    def test_a_start_loads_no_page_of_the_records_console(self):
        # Every command pays for what its start loads: one import of a console page made each start 2.5 times as long.
        started = subprocess.run([sys.executable, "-B", "-X", "importtime", "-m", "campaign_tool", "init", "--help"],
                                 cwd=REPO_ROOT, capture_output=True, text=True, timeout=30)
        loaded = [line.split("|")[-1].strip() for line in started.stderr.splitlines()]
        self.assertIn("campaign_tool.cli", loaded)
        self.assertEqual([name for name in loaded if name.startswith("campaign_tool.records.console_")], [])

    def test_an_old_command_says_it_ended_and_init_names_itself(self):
        for command, text in (("kit", "archive-starter-1221"), ("init", "usage: campaign_tool init [-h]")):
            done = subprocess.run([sys.executable, "-B", "-m", "campaign_tool", command],
                                  cwd=REPO_ROOT, capture_output=True, text=True, timeout=30)
            self.assertEqual((done.returncode, text in done.stderr, "archive-starter" in done.stderr), (2, True, command == "kit"))

    def test_config_validation_rejects_malformed_or_missing_fields(self):
        self.initialize()
        original = self.config()
        cases = []
        for field in ("name", "county", "state"):
            missing = dict(original)
            del missing[field]
            cases.append((missing, "Missing campaign field: " + field))
            for value in (None, 7, "", " \t"):
                cases.append(({**original, field: value}, "Missing campaign field: " + field))
        for value in (0, 2, "1", None):
            cases.append(({**original, "schema_version": value}, "Unsupported campaign schema"))
        cases.append(([original], "Unsupported campaign schema"))  # not an object
        for value in ("ca", "C1", "CAL"):
            cases.append(({**original, "state": value}, "Use a two-letter state code"))
        for config, expected in cases:
            with self.subTest(config=config):
                self.write_config(config)
                with self.assertRaisesRegex(ValueError, expected):
                    cli.read_config(self.root)
        (self.root / "campaign.json").write_text("{not valid json")
        with self.assertRaises(ValueError):
            cli.read_config(self.root)


class StarterReviewTests(unittest.TestCase):
    def finding(self):
        return {
            "id": "synthetic-finding", "author": "synthetic-author",
            "classification": "documented_fact", "summary": "A synthetic policy was produced.",
            "sources": [{"sha256": hashlib.sha256(b"Synthetic policy only.\n").hexdigest(),
                         "locator": "page:1"}],
            "limitations": ["Synthetic fixture; not a real finding."], "counterevidence": [],
        }

    def receipts(self, finding):
        return [{
            "content_sha256": review.content_hash(finding), "decision": "approve",
            "reviewer": reviewer, "role": role, "rationale": "Synthetic structural check only.",
            "reviewed_at": "2026-01-01T00:00:00+00:00",
        } for role, reviewer in (("factual", "synthetic-reviewer-a"),
                                 ("legal", "synthetic-reviewer-b"),
                                 ("privacy", "synthetic-reviewer-a"))]

    def test_review_accepts_complete_content_bound_structural_receipts(self):
        finding = self.finding()
        receipts = self.receipts(finding)
        self.assertEqual(review.review_blockers(finding, receipts), [])
        reordered = dict(reversed(list(finding.items())))
        reordered["sources"] = [dict(reversed(list(finding["sources"][0].items())))]
        self.assertEqual(review.content_hash(reordered), review.content_hash(finding))
        self.assertEqual(review.review_blockers(reordered, receipts), [])
        for classification in ("documented_fact", "information_gap", "redaction",
                               "agency_assertion", "no_conflict"):
            with self.subTest(classification=classification):
                finding["classification"] = classification
                self.assertEqual(review.review_blockers(finding, self.receipts(finding)), [])

    def test_review_blocks_missing_evidence_fields_and_malformed_source_hashes(self):
        cases = []
        for field in ("id", "author", "summary", "sources", "limitations", "counterevidence"):
            finding = self.finding()
            del finding[field]
            cases.append(("absent-" + field, finding, "missing_" + field))
        for value in ("", " \t", None, 7):
            cases.append((f"summary-{value!r}", {**self.finding(), "summary": value}, "missing_summary"))
        for sources in ([], None):
            cases.append((f"evidence-{sources!r}", {**self.finding(), "sources": sources}, "missing_evidence"))
        for value in ("a" * 63, "a" * 65, "A" * 64, "g" * 64, "../synthetic", 123, ["a" * 64]):
            finding = self.finding()
            finding["sources"][0]["sha256"] = value
            cases.append((f"hash-{value!r}", finding, "invalid_source_hash"))
        for source in ({}, {"locator": "page:1"}, {"sha256": "a" * 64},
                       {"locator": "", "sha256": "a" * 64}, "synthetic-not-an-object"):
            cases.append((f"source-{source!r}", {**self.finding(), "sources": [source]},
                          "source_missing_locator_or_hash"))
        cases.append(("unknown-classification", {**self.finding(), "classification": "synthetic-unknown"},
                      "unknown_classification"))
        for label, finding, expected in cases:
            with self.subTest(case=label):
                # Invalid evidence must block even with receipts bound to that content.
                blockers = review.review_blockers(finding, self.receipts(finding))
                self.assertIn(expected, blockers)
                self.assertEqual(blockers, sorted(set(blockers)))

    def test_review_conflicts_require_event_date_rule_duty_and_exceptions(self):
        for classification in ("apparent_conflict", "confirmed_conflict"):
            complete = {**self.finding(), "classification": classification,
                        "event_date": "2025-12-01", "rule_version": "synthetic-rule-v1",
                        "duty": "Synthetic duty only", "exceptions": "Synthetic exception considered"}
            self.assertEqual(review.review_blockers(complete, self.receipts(complete)), [])
            for field in ("event_date", "rule_version", "duty", "exceptions"):
                for missing in (True, False):
                    with self.subTest(classification=classification, field=field, missing=missing):
                        finding = dict(complete)
                        if missing:
                            del finding[field]
                        else:
                            finding[field] = ""
                        self.assertEqual(review.review_blockers(finding, self.receipts(finding)),
                                         ["missing_" + field])

    def test_review_rejects_stale_incomplete_and_nonindependent_approvals(self):
        finding = self.finding()
        baseline = self.receipts(finding)
        cases = [("no-receipts", [], "need_two_independent_reviewers")]
        for role in ("factual", "legal", "privacy"):
            cases.append(("absent-" + role, [r for r in baseline if r["role"] != role],
                          "missing_" + role + "_review"))
        for field, value in (("reviewer", finding["author"]), ("reviewer", ""),
                             ("rationale", ""), ("reviewed_at", ""), ("decision", "pending"),
                             ("content_sha256", "malformed-hash"), ("role", "unknown-role")):
            changed = copy.deepcopy(baseline)
            changed[0][field] = value
            cases.append((f"invalid-{field}-{value}", changed, "missing_factual_review"))
        for field in ("content_sha256", "decision", "reviewer", "rationale", "reviewed_at", "role"):
            changed = copy.deepcopy(baseline)
            del changed[0][field]
            cases.append(("missing-" + field, changed, "missing_factual_review"))
        same_reviewer = [{**r, "reviewer": "synthetic-reviewer-a"} for r in baseline]
        cases.append(("one-reviewer-many-roles", same_reviewer, "need_two_independent_reviewers"))
        for label, receipts, expected in cases:
            with self.subTest(case=label):
                self.assertIn(expected, review.review_blockers(finding, receipts))
        changed_finding = {**finding, "summary": "Changed synthetic public statement."}
        self.assertNotEqual(review.content_hash(changed_finding), review.content_hash(finding))
        self.assertEqual(review.review_blockers(changed_finding, baseline), [
            "missing_factual_review", "missing_legal_review", "missing_privacy_review",
            "need_two_independent_reviewers",
        ])

    def test_review_current_challenges_block_but_stale_challenges_do_not(self):
        finding = self.finding()
        approvals = self.receipts(finding)
        for decision in ("reject", "changes_requested"):
            with self.subTest(decision=decision):
                challenge = {**approvals[0], "reviewer": "synthetic-challenger", "decision": decision}
                # Repeated approvals must not silently resolve a matching challenge.
                self.assertEqual(review.review_blockers(
                    finding, [challenge, challenge, *approvals, *approvals],
                ), ["unresolved_challenge"])
                stale_finding = {**finding, "summary": "Earlier synthetic wording."}
                stale = {**challenge, "content_sha256": review.content_hash(stale_finding)}
                self.assertEqual(review.review_blockers(finding, [*approvals, stale]), [])


if __name__ == "__main__":
    unittest.main()
