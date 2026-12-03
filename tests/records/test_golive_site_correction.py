"""Stage 17b: withdraw a misattributed site capture and record the right release.

The same 16 page statuses served by two releases are byte-identical captures,
so the release named in the capture file is part of the evidence identity.
"""

from datetime import datetime, timezone
import io
import json
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
import tempfile
import unittest

from campaign_tool.records import golive_adapt_site as site, golive_evidence, golive_ledger, golive_record

ROSTER = ("alpha", "beta")
RAW = b"alpha\t200\nbeta\t200\n"
WRONG = "site-check-" + "a" * 40 + ".tsv"
RIGHT = "site-check-" + "b" * 40 + ".tsv"
T1, T2, T3, T4 = (datetime(2026, 11, 30, 18, minute, tzinfo=timezone.utc) for minute in (1, 2, 3, 4))
NOW = datetime(2026, 11, 30, 19, 0, tzinfo=timezone.utc)


class SiteCorrectionTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=Path.cwd())))
        self.evidence = self.root / "golive-evidence"
        self.evidence.mkdir()
        # Unrelated evidence that must read back unchanged.
        unrelated = golive_record.live_row("9", None, "records-agency-factsheets-v1", "c" * 64, "f.json", T1)
        golive_record.append(unrelated, self.evidence)

    def record(self, row):
        """Record one adapter row through the real recorder CLI; return (status, stderr)."""
        path = self.root / f"row-{len(list(self.root.iterdir()))}.json"
        path.write_text(json.dumps([row]), encoding="utf-8")
        err = io.StringIO()
        with redirect_stdout(io.StringIO()), redirect_stderr(err):
            status = golive_record.main(["live", str(path), "--evidence", str(self.evidence)])
        return status, err.getvalue()

    def ledger(self):
        return {row["stage"]: row for row in golive_ledger.build([], golive_evidence.load(self.evidence), NOW)}

    def test_withdraw_then_correct_release_with_identical_bytes(self):
        self.assertEqual(self.record(site.records(RAW, ROSTER, T1, source_name=WRONG)), (0, ""))
        before = self.ledger()
        self.assertEqual(before["17b"]["state"], "LIVE")

        # The exact misattributed row is withdrawn, append-only: 17b stops counting.
        self.assertEqual(self.record(site.withdrawal(RAW, T2, source_name=WRONG)), (1, ""))
        self.assertEqual(self.ledger()["17b"]["state"], "BLOCKED")

        # The same bytes bound to the right release are new evidence, not a duplicate.
        self.assertEqual(self.record(site.records(RAW, ROSTER, T3, source_name=RIGHT)), (0, ""))
        after = self.ledger()
        self.assertEqual((after["17b"]["state"], after["17b"]["next"]), ("LIVE", None))
        latest = golive_evidence.latest(golive_evidence.load(self.evidence), "17b", "live")
        self.assertEqual((latest["source"]["name"], latest["result"]), (RIGHT, "pass"))

        # Replays refuse and history survives: 1 unrelated + 3 stage 17b rows.
        duplicate = (2, "golive_record: EVIDENCE_DUPLICATE\n")
        self.assertEqual(self.record(site.records(RAW, ROSTER, T4, source_name=WRONG)), duplicate)
        self.assertEqual(self.record(site.withdrawal(RAW, T4, source_name=WRONG)), duplicate)
        self.assertEqual(self.record(site.records(RAW, ROSTER, T4, source_name=RIGHT)), duplicate)
        rows = golive_evidence.load(self.evidence)
        self.assertEqual(sorted((r["recorded_at"], r["stage"], r["result"], r["source"]["name"]) for r in rows),
                         [("2026-11-30T18:01:00Z", "17b", "pass", WRONG), ("2026-11-30T18:01:00Z", "9", "pass", "f.json"),
                          ("2026-11-30T18:02:00Z", "17b", "fail", WRONG), ("2026-11-30T18:03:00Z", "17b", "pass", RIGHT)])
        # Every other row of the ledger is unchanged.
        self.assertEqual({k: v for k, v in before.items() if k != "17b"},
                         {k: v for k, v in after.items() if k != "17b"})

    def test_withdrawal_needs_the_latest_recorded_pass(self):
        refused = (2, "golive_record: WITHDRAWAL_TARGET_NOT_LATEST_PASS\n")
        # Nothing recorded for this capture yet.
        self.assertEqual(self.record(site.withdrawal(RAW, T2, source_name=WRONG)), refused)
        # A newer correct capture exists: withdrawing the older one would hide it.
        self.assertEqual(self.record(site.records(RAW, ROSTER, T1, source_name=WRONG)), (0, ""))
        self.assertEqual(self.record(site.records(RAW, ROSTER, T2, source_name=RIGHT)), (0, ""))
        self.assertEqual(self.record(site.withdrawal(RAW, T3, source_name=WRONG)), refused)
        self.assertEqual(self.ledger()["17b"]["state"], "LIVE")

    def test_withdrawal_must_be_newer_than_the_pass(self):
        self.assertEqual(self.record(site.records(RAW, ROSTER, T2, source_name=WRONG)), (0, ""))
        self.assertEqual(self.record(site.withdrawal(RAW, T1, source_name=WRONG)),
                         (2, "golive_record: EVIDENCE_DUPLICATE\n"))

    def test_withdrawing_a_failed_capture_is_refused(self):
        raw = b"alpha\t200\n"
        self.assertEqual(self.record(site.records(raw, ROSTER, T1, source_name=WRONG)), (1, ""))
        self.assertEqual(self.record(site.withdrawal(raw, T2, source_name=WRONG)),
                         (2, "golive_record: WITHDRAWAL_TARGET_NOT_LATEST_PASS\n"))

    def test_other_schemas_keep_one_record_per_source(self):
        # Without the site-check schema the name is not part of the identity,
        # and the withdrawal code is an ordinary fail that cannot follow a pass.
        first = golive_record.live_row("9", None, "records-agency-factsheets-v1", "d" * 64, "a.json", T1)
        renamed = golive_record.live_row("9", None, "records-agency-factsheets-v1", "d" * 64, "b.json", T2)
        fake = golive_record.live_row("9", "SITE_RELEASE_WITHDRAWN", "records-agency-factsheets-v1",
                                      "d" * 64, "a.json", T3)
        self.assertEqual(self.record(first), (0, ""))
        self.assertEqual(self.record(renamed), (2, "golive_record: EVIDENCE_DUPLICATE\n"))
        self.assertEqual(self.record(fake), (2, "golive_record: EVIDENCE_DUPLICATE\n"))


class WithdrawCliTests(unittest.TestCase):
    def test_withdraw_cli_emits_one_bound_row_without_a_campaign(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        capture = root / WRONG
        capture.write_bytes(RAW)
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(io.StringIO()):
            status = site.main([str(capture), "--withdraw", "--json"])
        row, = json.loads(out.getvalue())
        self.assertEqual(status, 0)
        self.assertEqual((row["stage"], row["result"], row["codes"], row["source"]["name"]),
                         ("17b", "fail", ["SITE_RELEASE_WITHDRAWN"], WRONG))
        self.assertEqual(row["source"]["sha256"], site.records(RAW, ROSTER, T1, source_name=WRONG)["source"]["sha256"])

    def test_withdraw_and_campaign_are_exclusive(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        capture = root / WRONG
        capture.write_bytes(RAW)
        for argv in ([str(capture)], [str(capture), str(root), "--withdraw"]):
            with self.subTest(argv=argv), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as cm:
                site.main(argv)
            self.assertEqual(cm.exception.code, 2)

    def test_withdraw_requires_a_release_named_capture(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        capture = root / "site-check.tsv"
        capture.write_bytes(RAW)
        err = io.StringIO()
        with redirect_stdout(io.StringIO()), redirect_stderr(err):
            self.assertEqual(site.main([str(capture), "--withdraw"]), 2)
        self.assertEqual(err.getvalue(), "golive_adapt_site: SITE_RELEASE_SHA_REQUIRED\n")


if __name__ == "__main__":
    unittest.main()
