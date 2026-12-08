"""Contract tests for the stage A6 (phone signing) evidence adapter.

Exports come from ``console_export.build`` over a task-local project with real ``decisions-applied.jsonl`` receipts
(the A5 tests' builder), and journal entries from ``console_journal.append``; only the anchor probe is mocked. No
trust file, key, tap or signature is verified here: decisions-apply owns that before it records APPLIED.
"""

import contextlib
import hashlib
import io
import json
import shutil
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from campaign_tool.records import console_export as ce, console_journal, golive_adapt_phone as adapter
from campaign_tool.records import golive_evidence, golive_ledger, golive_record
from tests.records import test_golive_adapt_decisions as a5
from tests.records.test_console_export import tree_state, unlock

APPLIED, STALE = a5.APPLIED, a5.STALE
HIDDEN_TAP = "HIDDENZQ-PHONE-TAP"


class PhoneEvidenceTests(unittest.TestCase):
    make, reset = a5.DecisionsEvidenceTests.make, a5.DecisionsEvidenceTests.reset

    def setUp(self):
        self.now = datetime.now(timezone.utc).replace(microsecond=0)
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.addCleanup(unlock, self.base)
        self.addCleanup(shutil.rmtree, self.base, ignore_errors=True)
        self.report_path = self.base / "run-report.json"
        self.journal = self.base / "decisions"
        self.journal.mkdir(mode=0o700)
        pin = SimpleNamespace(source_project_id="0" * 16, run_id="run", name="export")
        self.phone = console_journal.append(self.journal, pin, "G", "/approvals/phone-approve", "phone_approve",
                                            "c3" * 32, 0, json.dumps({"envelope": HIDDEN_TAP}))
        self.typed = console_journal.append(self.journal, pin, "G", "/approvals/approve", "approve", "d4" * 32, 0,
                                            "-----BEGIN SSH SIGNATURE----- typed")

    def row(self, journal=None):
        row = adapter.records(self.root, self.report_path, journal or self.journal, self.now + timedelta(minutes=1))
        self.assertIsNone(golive_evidence.validate(row))
        return row

    def cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = adapter.main(["--export-root", str(self.root), "--run-report", str(self.report_path),
                                 "--journal", str(self.journal), *args])
        return code, out.getvalue(), err.getvalue()

    def test_an_applied_phone_entry_passes_bound_to_the_manifest(self):
        """A phone_approve entry the manifest lists as APPLIED (next to a typed one) is an A6 pass on the manifest.

        Believable bug: a wrong stage, or a source other than the manifest bytes A5 already checked."""
        self.make([(self.phone, APPLIED), (self.typed, APPLIED)])
        self.assertEqual(self.row(), {
            "schema": "records-golive-evidence-v1", "stage": "A6", "kind": "live", "result": "pass", "engine": None,
            "recorded_at": (self.now + timedelta(minutes=1)).isoformat().replace("+00:00", "Z"), "actor": "pipeline",
            "codes": [], "source": {"schema": ce.SCHEMA, "name": ce.MANIFEST,
                                    "sha256": hashlib.sha256(self.manifest.read_bytes()).hexdigest()}})

    def test_typed_only_or_a_refused_phone_entry_is_none_applied(self):
        """Only the typed approval applied, or the phone entry refused: PHONE_NONE_APPLIED although A5 passes.

        Believable bug: counting any applied approval, or a phone entry whatever its outcome, as a phone signature."""
        for receipts in ([(self.typed, APPLIED)], [(self.typed, APPLIED), (self.phone, STALE)]):
            with self.subTest(receipts=len(receipts)):
                self.make(receipts)
                self.assertEqual((self.row()["result"], self.row()["codes"]), ("fail", [adapter.NONE_APPLIED]))
                self.reset()

    def test_an_a5_failure_is_reported_as_is_without_reading_the_journal(self):
        """No APPLIED entry: A5's code alone, even when the journal is unreadable.

        Believable bug: a phone code hiding the A5 cause, or the journal read before the manifest is trusted."""
        self.make([(self.phone, STALE)])
        self.assertEqual(self.row(self.base / "no-journal")["codes"], ["DECISIONS_NONE_APPLIED"])

    def test_a_missing_or_altered_journal_is_invalid(self):
        """A missing journal directory or an entry whose id no longer matches its bytes: PHONE_JOURNAL_INVALID.

        Believable bug: trusting an edited journal line that relabels a typed approval as phone_approve."""
        self.make([(self.typed, APPLIED)])
        self.assertEqual(self.row(self.base / "no-journal")["codes"], [adapter.JOURNAL_INVALID])
        path = self.journal / console_journal.FILE
        path.write_text(path.read_text().replace('"approve"', '"phone_approve"'), encoding="utf-8")
        self.assertEqual(self.row()["codes"], [adapter.JOURNAL_INVALID])

    def test_cli_output_is_recorded_and_carries_no_ids_or_tap_and_writes_nothing(self):
        """Exit 0/1/2; the --json row is what golive_record live records (A6 LIVE); no id or tap text; no writes.

        Believable bug: the recorder refusing the adapter's own row, or a journal id or tap echoed in output."""
        self.make([(self.phone, APPLIED)])
        before = tree_state(self.base)
        code, out, err = self.cli("--json")
        self.assertEqual((code, err, self.cli()[:2]), (0, "", (0, "A6 pass\n")))
        self.assertEqual(tree_state(self.base), before)
        for hidden in (self.phone, self.typed, HIDDEN_TAP):
            self.assertNotIn(hidden, out)
        adapted, evd = self.base / "live-a6.json", self.base / "evd"
        adapted.write_text(out, encoding="utf-8")
        evd.mkdir(mode=0o700)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(golive_record.main(["live", str(adapted), "--evidence", str(evd)]), 0)
        rows = golive_ledger.build([], golive_evidence.load(evd), self.now + timedelta(minutes=1))
        self.assertEqual(next(item for item in rows if item["stage"] == "A6")["state"], "LIVE")
        self.reset()
        self.make([(self.typed, APPLIED)])
        self.assertEqual(self.cli()[:2], (1, f"A6 fail {adapter.NONE_APPLIED}\n"))
        self.report_path.write_text("{", encoding="utf-8")
        self.root = self.base / "empty"
        self.assertEqual(self.cli(), (2, "", a5.adapter.BAD_INPUT + "\n"))


if __name__ == "__main__":
    unittest.main()
