"""Contract tests for the stage 6 (OCR) run-bound evidence adapter.

The OCR import is a REAL enrollment (extraction_ledger adapter over a real WP4 extract() of a mixed synthetic PDF with
injected per-page OCR), so the manifest closure, the unit provenance and the evidence CAS are the engine's own bytes.
"""

import contextlib
import io
import json
import shutil
import sqlite3
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from campaign_tool.records import golive_adapt_ocr as adapter, golive_evidence, golive_ledger
from campaign_tool.records.extraction_ledger import canonical, sha
from tests.records import test_extraction_ledger as fixture_module
from tests.records.test_pipeline_health import report_for


class OcrEvidenceTests(unittest.TestCase):
    setUpClass = classmethod(fixture_module.ExtractionLedgerTests.setUpClass.__func__)
    write = fixture_module.ExtractionLedgerTests.write
    bundle = fixture_module.ExtractionLedgerTests.bundle
    enroll = fixture_module.ExtractionLedgerTests.enroll
    ocr_bundle = fixture_module.ExtractionLedgerTests.ocr_bundle

    def setUp(self):
        fixture_module.ExtractionLedgerTests.setUp(self)
        self.addCleanup(self.temp.cleanup)
        self.evidence = self.root / "evidence"

    # --- helpers --------------------------------------------------------------------------------
    def enroll_ocr(self):
        source, receipt, result, _ = self.ocr_bundle()
        enrolled = self.adapter.enroll(original_path=source, receipt_path=receipt,
                                       receipt_sha256=sha(receipt.read_bytes()))
        return enrolled, result["ocr_receipts"][0]["receipt_id"]

    def snapshot(self, name="snapshot.sqlite"):
        """A self-contained, checkpointed copy of the live WAL ledger (what a sealed export carries)."""
        copy = self.root / name
        copy.unlink(missing_ok=True)
        with contextlib.closing(sqlite3.connect(self.database)) as src, \
                contextlib.closing(sqlite3.connect(copy)) as dst:
            src.backup(dst)
            dst.execute("PRAGMA journal_mode=DELETE")
        return copy

    def created(self):
        with contextlib.closing(sqlite3.connect(self.database)) as con:
            return [datetime.fromisoformat(row[0]) for row in
                    con.execute("SELECT created_at FROM extraction_adapter_imports ORDER BY created_at")]

    def report(self, finished, **changes):
        report = report_for(finished.replace(microsecond=0))
        report.update(changes)
        path = self.root / f"{report['run_id']}.json"
        path.write_text(json.dumps(report) + "\n", encoding="utf-8")
        return path, report

    def around(self, when, **changes):
        """A finished run whose 60 s window contains ``when``."""
        return self.report(when + timedelta(seconds=30), **changes)

    def assess(self, report_path, ledger=None, evidence_root=None, now=None):
        stamp = now or datetime.now(timezone.utc) + timedelta(hours=1)
        return adapter.assess(ledger or self.snapshot(), report_path, stamp, evidence_root)

    def refused(self, code, *args, **kwargs):
        with self.assertRaises(adapter.Refused) as caught:
            self.assess(*args, **kwargs)
        self.assertEqual(caught.exception.args, (code,))

    def tampered_copy(self, change):
        """A ledger copy with the append-only triggers dropped and ``change(manifest)`` applied to the OCR import."""
        copy = self.snapshot("tampered.sqlite")
        with contextlib.closing(sqlite3.connect(copy)) as con, con:
            for (name,) in con.execute("SELECT name FROM sqlite_master WHERE type='trigger'").fetchall():
                con.execute(f'DROP TRIGGER "{name}"')
            for import_id, manifest_json in con.execute(
                    "SELECT id, manifest_json FROM extraction_adapter_imports").fetchall():
                manifest = json.loads(manifest_json)
                if "ocr_closure_version" in manifest:
                    keep_sha = change(manifest)
                    raw = canonical(manifest)
                    con.execute("UPDATE extraction_adapter_imports SET manifest_json=?, manifest_sha256=? WHERE id=?",
                                (raw, sha(raw.encode()) if not keep_sha else keep_sha, import_id))
        return copy

    # --- T1 positive ------------------------------------------------------------------------------
    def test_t1_in_window_enrolled_receipt_gives_one_pass_row(self):
        enrolled, receipt_id = self.enroll_ocr()
        path, report = self.around(self.created()[0])
        row, counts = self.assess(path)
        golive_evidence.validate(row)
        self.assertEqual((row["stage"], row["kind"], row["result"], row["codes"], row["engine"], row["actor"]),
                         ("6", "live", "pass", [], None, "pipeline"))
        self.assertEqual((row["source"]["schema"], row["source"]["name"]), (adapter.SCHEMA, path.name))
        self.assertEqual(counts, {"run_id": report["run_id"], "ocr_documents": 1, "ocr_receipts": 1,
                                  "verified": 1, "verification": "enrolled"})
        cas_row, cas_counts = self.assess(path, evidence_root=self.evidence)
        self.assertEqual(cas_counts["verification"], "cas")
        self.assertNotEqual(cas_row["source"]["sha256"], row["source"]["sha256"])
        self.assertEqual(len(enrolled["import_id"]), 64)
        self.assertNotIn(receipt_id, json.dumps(counts))  # counts only

    # --- T2 negatives: other run's window, idle run, native-only run --------------------------------
    def test_t2_receipt_enrolled_in_another_runs_window_is_not_this_runs_ocr(self):
        self.enroll_ocr()
        when = self.created()[0]
        earlier, _ = self.report(when - timedelta(minutes=5))
        later, _ = self.report(when + timedelta(minutes=10))
        self.refused(adapter.NO_PAGES, earlier)
        self.refused(adapter.NO_PAGES, later)

    def test_t2_native_only_import_in_window_is_not_ocr(self):
        self.enroll(self.bundle())
        path, _ = self.around(self.created()[0])
        self.refused(adapter.NO_PAGES, path)

    def test_t2_zone_less_legacy_stamp_is_never_counted(self):
        self.enroll_ocr()
        when = self.created()[0]
        copy = self.snapshot("legacy.sqlite")
        with contextlib.closing(sqlite3.connect(copy)) as con, con:
            con.execute("DROP TRIGGER extraction_adapter_imports_update")
            con.execute("UPDATE extraction_adapter_imports SET created_at=?", (when.strftime("%Y-%m-%dT%H:%M"),))
        path, _ = self.around(when)
        self.refused(adapter.NO_PAGES, path, ledger=copy)

    # --- T3 unverified receipts --------------------------------------------------------------------
    def test_t3_incomplete_or_altered_closure_is_unverified(self):
        self.enroll_ocr()
        path, _ = self.around(self.created()[0])

        def drop_asset(manifest):
            name = next(k for k in manifest["artifacts"] if k.endswith(":sidecar.txt"))
            del manifest["artifacts"][name]

        def unpinned_runtime(manifest):
            manifest["gaps"] = manifest["gaps"] + ["ocr_runtime_version_unverified"]

        def wrong_version(manifest):
            manifest["ocr_closure_version"] = "other"

        def stale_digest(manifest):
            return "0" * 64

        for change in (drop_asset, unpinned_runtime, wrong_version, stale_digest):
            with self.subTest(change.__name__):
                self.refused(adapter.UNVERIFIED, path, ledger=self.tampered_copy(change))

    def test_t3_altered_cas_byte_is_unverified(self):
        self.enroll_ocr()
        path, _ = self.around(self.created()[0])
        with contextlib.closing(sqlite3.connect(self.database)) as con:
            manifest = json.loads(con.execute("SELECT manifest_json FROM extraction_adapter_imports").fetchone()[0])
        copy = self.root / "evidence-copy"
        shutil.copytree(self.evidence, copy)
        digest = next(ref["sha256"] for name, ref in manifest["artifacts"].items() if name.endswith(":sidecar.txt"))
        target = copy / digest
        target.chmod(0o600)
        target.write_bytes(target.read_bytes() + b"x")
        self.refused(adapter.UNVERIFIED, path, evidence_root=copy)
        (copy / digest).unlink()
        self.refused(adapter.UNVERIFIED, path, evidence_root=copy)

    # --- T4 report binding -------------------------------------------------------------------------
    def test_t4_test_stub_future_or_unfinished_extract_report_is_refused(self):
        self.enroll_ocr()
        when = self.created()[0]
        test_mode, _ = self.around(when, mode="test")
        self.refused(adapter.UNBOUND, test_mode)
        stub, report = self.around(when)
        report["needs_g"] = [{"code": "STUB_STAGE_BACKEND", "stage": "extract", "severity": "action", "count": 1}]
        stub.write_text(json.dumps(report), encoding="utf-8")
        self.refused(adapter.UNBOUND, stub)
        good, report = self.around(when)
        self.refused(adapter.UNBOUND, good, now=when - timedelta(minutes=5))  # finished after the clock
        for stage in report["stages"]:
            if stage["name"] == "extract":
                stage.update(status="fail", error_code="EXTRACT_RUN_FAILED")
        good.write_text(json.dumps(report), encoding="utf-8")
        self.refused(adapter.UNBOUND, good)
        self.refused(adapter.UNBOUND, self.root / "absent.json")

    def test_t4_unreadable_or_live_ledger_is_refused(self):
        self.enroll_ocr()
        path, _ = self.around(self.created()[0])
        self.refused(adapter.UNREADABLE, path, ledger=self.root / "absent.sqlite")
        junk = self.root / "junk.sqlite"
        junk.write_bytes(b"not a database")
        self.refused(adapter.UNREADABLE, path, ledger=junk)
        live = self.snapshot("live.sqlite")
        Path(str(live) + "-wal").write_bytes(b"\0" * 32)  # immutable=1 would silently skip it
        self.refused(adapter.UNREADABLE, path, ledger=live)

    # --- T5 ledger join and CLI --------------------------------------------------------------------
    def test_t5_only_the_pass_row_makes_stage_6_live_evidence(self):
        self.enroll_ocr()
        path, _ = self.around(self.created()[0])
        row, _ = self.assess(path)
        now = datetime.now(timezone.utc) + timedelta(hours=2)
        without = {r["stage"]: r for r in golive_ledger.build([], [], now)}
        with_row = {r["stage"]: r for r in golive_ledger.build([], [row], now)}
        self.assertNotEqual(without["6"]["live"]["status"], "evidence")
        self.assertEqual(with_row["6"]["live"]["status"], "evidence")

    def test_t5_cli_exit_codes(self):
        self.enroll_ocr()
        when = self.created()[0]
        path, report = self.report(when)  # finished (whole second) before the real clock; window still holds `when`
        ledger = self.snapshot()

        def cli(report_path, *args):
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = adapter.main(["--ledger", str(ledger), "--run-report", str(report_path), *args])
            return code, out.getvalue(), err.getvalue()

        code, out, err = cli(path)
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(out, f"6\tlive\tpass\t-\trun_id={report['run_id']}\tocr_documents=1\tocr_receipts=1"
                              "\tverified=1\tverification=enrolled\n")
        code, out, _ = cli(path, "--json", "--evidence-root", str(self.evidence))
        rows = json.loads(out)
        self.assertEqual((code, len(rows), rows[0]["stage"], rows[0]["result"]), (0, 1, "6", "pass"))
        earlier, _ = self.report(when - timedelta(minutes=10))
        self.assertEqual(cli(earlier), (2, "", adapter.NO_PAGES + "\n"))


if __name__ == "__main__":
    unittest.main()
