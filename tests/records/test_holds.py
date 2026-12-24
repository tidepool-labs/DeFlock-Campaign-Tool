"""HOLD-INSPECT-1: ``records holds`` lists held extract documents from a read-only ledger snapshot."""
import contextlib
from contextlib import closing, redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
import fcntl
import hashlib
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))

from campaign_tool.records import holds  # noqa: E402
from campaign_tool.records import native_extract as ne  # noqa: E402
from campaign_tool.records import run as records_run  # noqa: E402
from campaign_tool.records.ledger import store  # noqa: E402
from campaign_tool.records.ledger.migrations import v001  # noqa: E402

RUN = "run_20261113T150000Z_0a1b2c3d"
PRIVATE = "/srv/records/Agency Records/jane.doe@example.org Subject line.pdf"
REFUSED = "extract:{}:extraction_check_refused:accept_status_rejected"


def digest(n):
    return f"{n:x}" * 64  # n < 16: distinct 64-hex digests and distinct 12-hex prefixes


def make_project(root, docs, initialized=False):
    """docs: (n, preserved, alert_key_suffix or None, alert_count); ``initialized``: a store.initialize ledger."""
    processing = Path(root) / "processing-v1"
    processing.mkdir(parents=True, mode=0o700)
    if initialized:
        mask = os.umask(0o077)
        try:
            store.initialize(processing / "ledger.sqlite")
        finally:
            os.umask(mask)
    with closing(sqlite3.connect(processing / "ledger.sqlite")) as db:
        if not initialized:
            db.executescript(v001.SQL)
        db.execute("INSERT INTO runs VALUES ('r1','records-runner','2026-11-01T00:00:00Z',NULL,'e',NULL,NULL,"
                   "NULL,'completed','{}')")
        for n, preserved, suffix, count in docs:
            sha = digest(n)
            db.execute("INSERT INTO originals(sha256,bytes,first_seen_at,role,scope,storage_path,"
                       "preservation_status,provenance_json) VALUES (?,1,?,'agency_original','in_scope',?,?,?)",
                       (sha, "2026-10-01T00:00:00+00:00", PRIVATE, "preserved" if preserved else "pending",
                        json.dumps({"subject": PRIVATE})))
            db.execute("INSERT INTO stage_state VALUES (?,'extract','pending',NULL,'runtime','t','r1',NULL)", (sha,))
            db.execute("INSERT INTO stage_state VALUES (?,'preserve',?,?,'runtime','t','r1',NULL)",
                       (sha, "done" if preserved else "pending", "x" if preserved else None))
            if suffix:
                key = suffix.format(sha) if "{}" in suffix else f"extract:{sha}:{suffix}"
                db.execute("INSERT INTO alerts VALUES (?,?,?,?,?,'runtime','open')",
                           (sha[-32:], key, "2026-11-01T07:00:00+00:00", "2026-11-13T07:00:00+00:00", count))
        db.commit()
    return processing


def write_report(path, needs):
    rows = [{"code": c, "stage": s, "severity": "info", "count": n} for s, c, n in needs]
    Path(path).write_text(json.dumps({"run_id": RUN, "needs_g": rows}), encoding="utf-8")


def run_main(argv):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = holds.main(argv)
    return code, out.getvalue(), err.getvalue()


DOCS = [(1, True, "extraction_stage_error", 3), (2, True, "extraction_stage_error", 3),
        (3, True, REFUSED, 1), (4, False, None, 0), (5, False, None, 0), (6, False, None, 0),
        (7, True, "ocr_runtime_unconfigured", 1)]


class HoldsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.project = self.root / "project"
        make_project(self.project, DOCS)

    def test_counts_dispositions_and_metadata_only(self):
        code, out, _ = run_main(["--project", str(self.project), "--json"])
        self.assertEqual(code, 0)
        doc = json.loads(out)
        self.assertEqual(doc["schema"], "records-holds-v1")
        self.assertEqual(doc["counts"], {"EXTRACT_ERROR": 2, "EXTRACT_NOT_ACCEPTED": 1,
                                         "PRESERVE_PENDING": 3, "AWAITING_OCR": 1})
        by_code = {}
        for item in doc["items"]:
            by_code.setdefault(item["code"], set()).add(item["disposition"])
        self.assertEqual(by_code, {"EXTRACT_ERROR": {"retryable"}, "EXTRACT_NOT_ACCEPTED": {"review_required"},
                                   "PRESERVE_PENDING": {"custodian"}, "AWAITING_OCR": {"retryable"}})
        errors = [i for i in doc["items"] if i["code"] == "EXTRACT_ERROR"]
        self.assertEqual([i["attempts"] for i in errors], [3, 3])
        refused = next(i for i in doc["items"] if i["code"] == "EXTRACT_NOT_ACCEPTED")
        self.assertEqual(refused["detail_code"], "accept_status_rejected")
        self.assertEqual(sum(not i["preserved"] for i in doc["items"]), 3)
        self.assertTrue(all(len(i["sha256_prefix"]) == 12 for i in doc["items"]))
        # Acceptance 2: no path, subject or address in the output.
        self.assertFalse(any("/" in json.dumps(item) for item in doc["items"]))
        for text in (out, run_main(["--project", str(self.project)])[1]):
            self.assertNotIn("@", text)
            self.assertNotIn("Subject line", text)
            self.assertNotIn(digest(1), text)

    def test_ledger_opened_read_only(self):
        real = sqlite3.connect
        with mock.patch("sqlite3.connect", side_effect=real) as connect:
            code, _, _ = run_main(["--project", str(self.project), "--json"])
        self.assertEqual(code, 0)
        self.assertTrue(connect.call_args_list)
        for call in connect.call_args_list:
            self.assertIn("mode=ro", call.args[0])
            self.assertTrue(call.kwargs.get("uri"))

    def test_count_mismatch_against_report(self):
        report = self.root / "run-report.json"
        write_report(report, [("extract", "EXTRACT_ERROR", 3), ("extract", "EXTRACT_NOT_ACCEPTED", 1),
                              ("extract", "EXTRACT_PRESERVE_PENDING", 3), ("extract", "AWAITING_OCR", 1),
                              ("adoption", "ADOPTION_CODED_GAPS", 120)])
        code, out, _ = run_main(["--project", str(self.project), "--report", str(report)])
        self.assertEqual(code, 0)
        self.assertIn("COUNT_MISMATCH EXTRACT_ERROR 2 3", out.splitlines())
        self.assertEqual(sum(line.startswith("COUNT_MISMATCH") for line in out.splitlines()), 1)
        self.assertIn("NOT_IN_LEDGER ADOPTION_CODED_GAPS 120", out)
        _, out, err = run_main(["--project", str(self.project), "--report", str(report), "--json"])
        self.assertEqual(json.loads(out)["report"]["mismatches"],
                         [{"code": "EXTRACT_ERROR", "ledger": 2, "report": 3}])
        self.assertIn("COUNT_MISMATCH EXTRACT_ERROR 2 3", err)

    def test_run_list_codes_an_unalerted_pending_document_and_code_filter(self):
        # 8: image without an alert; 9: deferred; 10: retryable alert below MAX_ATTEMPTS, deferred this run.
        docs = [(8, True, None, 0), (9, True, None, 0), (10, True, "extraction_stage_error", 1)]
        make_project(self.root / "p2", docs)
        runs = self.root / "p2" / "processing-v1" / "runs"
        runs.mkdir()
        (runs / f"extract-{RUN}.json").write_text(json.dumps({
            "schema": "records-extract-outcomes-v1", "run_id": RUN, "documents": [
                {"original_sha256": digest(8), "form": "png", "outcome": "AWAITING_OCR"},
                {"original_sha256": digest(9), "form": "pdf", "outcome": "DEFERRED_RUN_BUDGET"},
                {"original_sha256": digest(10), "form": "pdf", "outcome": "DEFERRED_RUN_BUDGET"}]}))
        report = self.root / "r2.json"
        write_report(report, [("extract", "AWAITING_OCR", 1), ("extract", "EXTRACT_DEFERRED", 2)])
        _, out, err = run_main(["--project", str(self.root / "p2"), "--report", str(report), "--json"])
        doc = json.loads(out)
        self.assertEqual(doc["counts"], {"AWAITING_OCR": 1, "DEFERRED_RUN_BUDGET": 2})
        self.assertEqual([(i["code"], i["attempts"]) for i in doc["items"]],
                         [("AWAITING_OCR", 0), ("DEFERRED_RUN_BUDGET", 0), ("DEFERRED_RUN_BUDGET", 1)])
        self.assertEqual(err, "")
        _, out, _ = run_main(["--project", str(self.root / "p2"), "--report", str(report),
                              "--code", "AWAITING_OCR", "--json"])
        self.assertEqual([i["code"] for i in json.loads(out)["items"]], ["AWAITING_OCR"])

    def test_retried_error_is_named_by_its_run_internal(self):
        # BACKLOG-EXTRACT-1: a released EXTRACT_ERROR that fails again (attempt 1 < MAX_ATTEMPTS) shows the
        # run's validated internal {type, where}; a held one has no run detail, so no internal is shown.
        docs = [(10, True, "extraction_stage_error", 1), (11, True, "extraction_stage_error", 3)]
        make_project(self.root / "p4", docs)
        runs = self.root / "p4" / "processing-v1" / "runs"
        runs.mkdir()
        internal = {"type": "Rejected", "where": "campaign_tool.records.intake.document_drop.require"}
        (runs / f"extract-{RUN}.json").write_text(json.dumps({
            "schema": "records-extract-outcomes-v1", "run_id": RUN, "documents": [
                {"original_sha256": digest(10), "form": None, "outcome": "EXTRACT_ERROR", "refusal_code": "unlisted",
                 "accept_status": None, "refusal_source": "form_resolution", "internal": internal},
                {"original_sha256": digest(11), "form": None, "outcome": "EXTRACT_ERROR"}]}))
        _, out, _ = run_main(["--project", str(self.root / "p4"), "--json"])
        items = {i["sha256_prefix"]: i for i in json.loads(out)["items"]}
        retried, held = items[digest(10)[:12]], items[digest(11)[:12]]
        self.assertEqual((retried["detail_code"], retried["internal"]), ("unlisted", internal))
        self.assertNotIn("internal", held)
        lines = run_main(["--project", str(self.root / "p4")])[1].splitlines()
        self.assertTrue(lines[0].endswith(" disposition internal"))
        row = next(line for line in lines if line.startswith(digest(10)[:12]))
        self.assertTrue(row.endswith(" retryable Rejected@campaign_tool.records.intake.document_drop.require"))
        self.assertTrue(next(line for line in lines if line.startswith(digest(11)[:12])).endswith(" retryable -"))

    def test_project_only_uses_newest_run_list_and_reconciles(self):
        # No --report: 8 is an image with no alert (AWAITING_OCR in the newest list); 11 is a held error;
        # 12 was extracted since that run, so the run counted 2 AWAITING_OCR and the ledger holds 1.
        make_project(self.root / "p3", [(8, True, None, 0), (11, True, "extraction_stage_error", 3)])
        runs = self.root / "p3" / "processing-v1" / "runs"
        runs.mkdir()
        old = "run_20261112T150000Z_0a1b2c3d"
        for run_id, docs in ((old, [(8, "DEFERRED_RUN_BUDGET")]),
                             (RUN, [(8, "AWAITING_OCR"), (11, "EXTRACT_ERROR"), (12, "AWAITING_OCR")])):
            (runs / f"extract-{run_id}.json").write_text(json.dumps({
                "schema": "records-extract-outcomes-v1", "run_id": run_id, "documents": [
                    {"original_sha256": digest(n), "form": "png", "outcome": o} for n, o in docs]}))
        (runs / f"extract-failures-{RUN}.json").write_text("{}")
        code, out, err = run_main(["--project", str(self.root / "p3"), "--json"])
        self.assertEqual(code, 0)
        doc = json.loads(out)
        self.assertEqual(doc["counts"], {"AWAITING_OCR": 1, "EXTRACT_ERROR": 1})
        self.assertEqual((doc["report"]["source"], doc["report"]["run_id"]), ("run_list", RUN))
        self.assertEqual(doc["report"]["mismatches"], [{"code": "AWAITING_OCR", "ledger": 1, "report": 2}])
        self.assertEqual(err.splitlines(), ["COUNT_MISMATCH AWAITING_OCR 1 2"])
        _, out, _ = run_main(["--project", str(self.root / "p3")])
        self.assertIn("COUNT_MISMATCH AWAITING_OCR 1 2", out.splitlines())
        # No outcome list and no report: said so, never a silent complete listing.
        code, _, err = run_main(["--project", str(self.project), "--json"])
        self.assertEqual((code, err.splitlines()), (0, [
            "RUN_LIST_MISSING (unalerted pending documents are not coded)",
            "NOT_RECONCILED (no run report and no run outcome list)"]))

    def test_unreadable_ledger_exits_2(self):
        code, out, err = run_main(["--project", str(self.root / "absent")])
        self.assertEqual((code, out), (2, ""))
        self.assertEqual(err.strip(), "LEDGER_UNREADABLE missing")
        wal = self.project / "processing-v1" / "ledger.sqlite-wal"
        wal.write_bytes(b"x")
        self.assertEqual(run_main(["--project", str(self.project)])[2].strip(), "LEDGER_UNREADABLE busy")

    def test_cli_dispatch_help(self):
        env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
        done = subprocess.run([sys.executable, "-B", "-m", "campaign_tool.records", "holds", "--help"],
                              cwd=REPO, env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("--project", done.stdout)


NOW = datetime(2026, 11, 13, 16, 0, tzinfo=timezone.utc)  # one hour after RUN


def tree(root):
    return {str(p.relative_to(root)): p.read_bytes() for p in sorted(Path(root).rglob("*")) if p.is_file()}


class ReleaseTests(unittest.TestCase):
    """HOLD-RELEASE-1: ``records holds release`` resets retryable attempt counters with a receipt."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.project = self.root / "project"
        self.processing = make_project(self.project, [(1, True, "extraction_stage_error", 3),
                                                      (2, True, "extraction_stage_error", 3),
                                                      (3, True, "extraction_stage_error", 3), (4, True, REFUSED, 1),
                                                      (5, False, None, 0)], initialized=True)
        (self.processing / "runs").mkdir()
        (self.processing / "run.lock").touch()  # as on a project that has run (root_lock creates it)
        (self.processing / "runs" / f"extract-{RUN}.json").write_text(json.dumps({
            "schema": "records-extract-outcomes-v1", "run_id": RUN, "documents": []}))
        self.report = self.root / "run-report.json"
        write_report(self.report, [("extract", "EXTRACT_ERROR", 3)])
        self.receipts = self.root / "receipts"
        self.lock = self.root / "run-records.lock"  # the wrapper's overlap lock, outside the project
        self.lock.touch()

    def apply(self, limit, **kwargs):
        options = dict(apply=True, limit=limit, receipt=self.receipts, report=self.report,
                       runtime_lock=self.lock, now=NOW)
        return holds.release(self.project, "EXTRACT_ERROR", **{**options, **kwargs})

    def counts(self):
        with closing(sqlite3.connect(self.processing / "ledger.sqlite")) as db:
            return {key.split(":")[1][:1]: n for key, n in db.execute("SELECT key,count FROM alerts ORDER BY key")}

    def refused(self, status, code, **kwargs):
        before = tree(self.project)
        with self.assertRaises(holds.Refused) as caught:
            self.apply(**{"limit": 2, **kwargs})
        self.assertEqual(caught.exception.args, (status, code))
        self.assertEqual(tree(self.project), before)

    def test_dry_run_lists_and_changes_no_byte(self):
        before = tree(self.project)
        code, out, err = run_main(["release", "--project", str(self.project), "--code", "EXTRACT_ERROR"])
        self.assertEqual((code, err), (0, ""))
        lines = out.splitlines()
        self.assertEqual([line.split()[1:] for line in lines[1:4]], [["EXTRACT_ERROR", "3"]] * 3)
        self.assertIn("eligible 3 selected 3 held_by_other_code 0", lines)
        self.assertTrue(lines[-1].startswith("DRY_RUN nothing changed"))
        self.assertEqual(tree(self.project), before)
        self.assertFalse(self.receipts.exists())

    def test_legacy_release_bytes_and_mixed_source(self):
        expected_dry = {"schema": holds.RELEASE_SCHEMA, "mode": "dry_run", "code": "EXTRACT_ERROR",
                        "released": 0, "receipt_file": None, "run_id": None, "runtime_lock": "not_checked",
                        "eligible": 3, "held_by_other_code": 0,
                        "items": [{"sha256_prefix": digest(n)[:12], "attempts": 3} for n in (1, 2, 3)]}
        argv = ["release", "--project", str(self.project), "--code", "EXTRACT_ERROR"]
        self.assertEqual(run_main([*argv, "--json"]),
                         (0, json.dumps(expected_dry, indent=1, sort_keys=True) + "\n", ""))
        expected_text = "sha256_prefix code attempts\n" + "".join(
            f"{digest(n)[:12]} EXTRACT_ERROR 3\n" for n in (1, 2, 3)) + (
            "eligible 3 selected 3 held_by_other_code 0\n"
            "DRY_RUN nothing changed (apply: --apply --max N --receipt DIR --report RUN-REPORT "
            "--runtime-lock RUNTIME_DIR/run-records.lock)\n")
        self.assertEqual(run_main(argv), (0, expected_text, ""))
        with mock.patch.object(holds.os, "urandom", return_value=b"\x01" * 4):
            doc = self.apply(1)
        name = "holds-release-20261113T160000Z-01010101.jsonl"
        expected_apply = {**expected_dry, "mode": "apply", "released": 1, "receipt_file": name,
                          "run_id": RUN, "runtime_lock": "held", "items": expected_dry["items"][:1]}
        self.assertEqual(json.dumps(doc, sort_keys=True), json.dumps(expected_apply, sort_keys=True))
        expected_row = {"schema": holds.RELEASE_SCHEMA, "sha256_prefix": digest(1)[:12],
                        "code": "EXTRACT_ERROR", "attempts_before": 3, "released_at": NOW.isoformat(),
                        "run_report_sha256": hashlib.sha256(self.report.read_bytes()).hexdigest()}
        self.assertEqual((self.receipts / name).read_bytes(),
                         (json.dumps(expected_row, sort_keys=True) + "\n").encode())
        self.refused(2, "RUNTIME_SOCKET_UNSAFE", runtime_socket="unused")
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as caught:
            run_main([*argv, "--runtime-lock", str(self.lock), "--runtime-socket", "unused"])
        self.assertEqual(caught.exception.code, 2)

    def test_apply_resets_at_most_max_with_a_receipt_then_the_rest(self):
        doc = self.apply(2)
        self.assertEqual((doc["released"], doc["eligible"]), (2, 3))
        self.assertEqual(self.counts(), {"1": 0, "2": 0, "3": 3, "4": 1})
        receipt = (self.receipts / doc["receipt_file"]).read_text()
        rows = [json.loads(line) for line in receipt.splitlines()]
        self.assertEqual([r["sha256_prefix"] for r in rows], [digest(1)[:12], digest(2)[:12]])
        self.assertEqual({(r["code"], r["attempts_before"], r["released_at"]) for r in rows},
                         {("EXTRACT_ERROR", 3, NOW.isoformat())})
        self.assertEqual(rows[0]["run_report_sha256"], hashlib.sha256(self.report.read_bytes()).hexdigest())
        self.assertNotIn("/", receipt)
        self.assertNotIn(digest(1), receipt)
        self.assertEqual(oct(self.receipts.stat().st_mode & 0o777), "0o700")
        self.assertEqual(oct((self.receipts / doc["receipt_file"]).stat().st_mode & 0o777), "0o600")
        second = self.apply(2)
        self.assertEqual((second["released"], [i["sha256_prefix"] for i in second["items"]]), (1, [digest(3)[:12]]))
        self.assertEqual(self.counts(), {"1": 0, "2": 0, "3": 0, "4": 1})
        self.assertEqual((self.apply(2)["released"], len(list(self.receipts.iterdir()))), (0, 2))

    def test_refusals_change_nothing(self):
        for argv, code in ((["--code", "CORRUPT_DOCUMENT"], "CODE_NOT_RETRYABLE"),
                           (["--code", "EXTRACT_INCOMPLETE"], "CODE_NOT_RETRYABLE"),
                           (["--code", "PRESERVE_PENDING"], "CODE_CUSTODIAN"),
                           (["--code", "EXTRACT_ERROR", "--apply"], "MAX_REQUIRED"),
                           (["--code", "EXTRACT_ERROR", "--apply", "--max", "26"], "MAX_OUT_OF_RANGE")):
            with self.subTest(code=code):
                self.assertEqual(run_main(["release", "--project", str(self.project), *argv])[::2], (2, code + "\n"))
        self.refused(2, "REPORT_REQUIRED", report=None)
        self.refused(2, "REPORT_STALE", now=NOW + timedelta(hours=25))
        write_report(self.root / "old.json", [])
        old = json.loads((self.root / "old.json").read_text())
        (self.root / "old.json").write_text(json.dumps({**old, "run_id": "run_20261113T080000Z_0a1b2c3d"}))
        self.refused(2, "REPORT_NOT_LATEST", report=self.root / "old.json")
        self.refused(2, "RECEIPT_UNSAFE", receipt=self.project / "receipts")
        stale = [(digest(1), [(f"extract:{digest(1)}:extraction_stage_error", 2)])]  # the ledger moved since the read
        with mock.patch.object(holds, "candidates", return_value=(stale, 0)):
            self.refused(3, "LEDGER_CHANGED")
        self.assertEqual(list(self.receipts.iterdir()), [])  # the staged receipt was removed
        self.assertEqual(self.counts(), {"1": 3, "2": 3, "3": 3, "4": 1})

    def test_held_locks_refuse_ledger_busy(self):
        lock = self.lock
        for path in (lock, self.processing / "run.lock"):
            with self.subTest(lock=path.name), open(path, "a") as handle:
                fcntl.flock(handle, fcntl.LOCK_EX)
                self.refused(3, "LEDGER_BUSY", runtime_lock=lock)
        self.refused(2, "RUNTIME_LOCK_UNREADABLE", runtime_lock=self.root / "absent.lock")
        self.refused(2, "RUNTIME_LOCK_UNREADABLE", runtime_lock=self.root)  # not a regular file
        self.assertEqual(self.apply(1, runtime_lock=lock)["runtime_lock"], "held")
        self.assertEqual(sorted(self.counts().values()), [0, 1, 3, 3])

    def test_apply_without_runtime_lock_fails_closed_while_the_wrapper_runs(self):
        # The wrapper holds run-records.lock across preflight and every stage; between stages the extract
        # stage's run.lock is free. The normal apply with --runtime-lock omitted must not write.
        with open(self.lock, "a") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            self.refused(2, "RUNTIME_LOCK_REQUIRED", runtime_lock=None)
            before = tree(self.project)
            argv = ["release", "--project", str(self.project), "--code", "EXTRACT_ERROR", "--apply", "--max", "2",
                    "--receipt", str(self.receipts), "--report", str(self.report)]
            self.assertEqual(run_main(argv)[::2], (2, "RUNTIME_LOCK_REQUIRED\n"))
            self.assertEqual(tree(self.project), before)
            # The lock is taken before the report is checked: a held wrapper lock wins over a stale report.
            self.refused(3, "LEDGER_BUSY", now=NOW + timedelta(hours=25))
        self.assertFalse(self.receipts.exists())
        self.assertEqual(self.counts(), {"1": 3, "2": 3, "3": 3, "4": 1})

    def test_another_holding_code_is_not_released(self):
        with closing(sqlite3.connect(self.processing / "ledger.sqlite")) as db:
            db.execute("INSERT INTO alerts VALUES ('x',?,'t','t',1,'runtime','open')", (REFUSED.format(digest(1)),))
            db.commit()
        doc = holds.release(self.project, "EXTRACT_ERROR")
        self.assertEqual((doc["eligible"], doc["held_by_other_code"]), (2, 1))

    def test_an_ocr_only_hold_is_another_holding_code(self):
        # native_extract holds an OCR-runtime-only alert while OCR is off, so the error reset would not free it.
        with closing(sqlite3.connect(self.processing / "ledger.sqlite")) as db:
            db.execute("INSERT INTO alerts VALUES ('x',?,'t','t',1,'runtime','open')",
                       (f"extract:{digest(1)}:ocr_runtime_unconfigured",))
            db.commit()
        doc = holds.release(self.project, "EXTRACT_ERROR")
        self.assertEqual((doc["eligible"], doc["held_by_other_code"]), (2, 1))
        self.assertNotIn(digest(1)[:12], [i["sha256_prefix"] for i in doc["items"]])
        with closing(sqlite3.connect(self.processing / "ledger.sqlite")) as db:  # what a reset would have done
            db.execute("UPDATE alerts SET count=0 WHERE key=?", (f"extract:{digest(1)}:extraction_stage_error",))
            db.commit()
        pipeline = records_run.Pipeline.__new__(records_run.Pipeline)
        pipeline.root = records_run.Root(self.processing)
        self.assertEqual(ne.held_outcome(pipeline, digest(1)), ne.AWAITING_OCR)  # still held by native_extract

    def test_a_newer_run_between_the_report_check_and_the_locks_is_refused(self):
        taken = holds._locked

        @contextlib.contextmanager
        def newer_run_completes_while_waiting(*args):
            with taken(*args) as state:
                (self.processing / "runs" / "extract-run_20261113T150001Z_0a1b2c3d.json").write_text("{}")
                yield state

        before = tree(self.project)
        with mock.patch.object(holds, "_locked", newer_run_completes_while_waiting):
            with self.assertRaises(holds.Refused) as caught:
                self.apply(2)
        self.assertEqual(caught.exception.args, (2, "REPORT_NOT_LATEST"))
        self.assertEqual(sorted(self.counts().values()), [1, 3, 3, 3])
        self.assertFalse(self.receipts.exists())
        (self.processing / "runs" / "extract-run_20261113T150001Z_0a1b2c3d.json").unlink()
        self.assertEqual(tree(self.project), before)

    def test_a_released_document_is_retried_then_held_again(self):
        self.apply(1)
        pipeline = records_run.Pipeline.__new__(records_run.Pipeline)
        pipeline.root = records_run.Root(self.processing)
        subject = digest(1)
        for attempt in range(ne.MAX_ATTEMPTS):
            self.assertIsNone(ne.held_outcome(pipeline, subject), attempt)  # parsed again on this run
            ne._hold(pipeline, subject, ne.ERROR_CODE)  # ... and failed again
        self.assertEqual(ne.held_outcome(pipeline, subject), ne.ERROR)  # held after MAX_ATTEMPTS: no loop
        self.assertEqual(holds.release(self.project, "EXTRACT_ERROR")["eligible"], 3)

    def test_only_a_recheckable_refusal_is_released_by_resolving_its_alert(self):
        # EXTRACT_NOT_ACCEPTED holds at any count, so a reset frees nothing: the alert is resolved instead, and only
        # for a refusal an engine fix to the OCR receipt check can clear. Other refusals still need review.
        recheck = "extract:{}:extraction_check_refused:ocr_receipt_unverified"
        self.assertEqual(holds.release(self.project, "EXTRACT_NOT_ACCEPTED")["eligible"], 0)  # 4: accept_status
        project = self.root / "recheck"
        processing = make_project(project, [(1, True, recheck, 1), (2, True, REFUSED, 1), (3, True, recheck, 1)],
                                  initialized=True)
        with closing(sqlite3.connect(processing / "ledger.sqlite")) as db:
            db.execute("INSERT INTO alerts VALUES ('x',?,'t','t',3,'runtime','open')",
                       (f"extract:{digest(3)}:extraction_stage_error",))
            db.commit()
        (processing / "runs").mkdir()
        (processing / "run.lock").touch()
        (processing / "runs" / f"extract-{RUN}.json").write_text(json.dumps({
            "schema": "records-extract-outcomes-v1", "run_id": RUN, "documents": []}))

        def alerts():
            with closing(sqlite3.connect(processing / "ledger.sqlite")) as db:
                return {key.split(":")[1][:1] + ":" + key.rsplit(":", 1)[1]: (count, state, last)
                        for key, count, state, last in db.execute("SELECT key,count,state,last_seen FROM alerts")}

        before = alerts()
        dry = holds.release(project, "EXTRACT_NOT_ACCEPTED")
        self.assertEqual((dry["eligible"], dry["held_by_other_code"], dry["items"]),
                         (1, 1, [{"sha256_prefix": digest(1)[:12], "attempts": 1}]))
        doc = holds.release(project, "EXTRACT_NOT_ACCEPTED", apply=True, limit=2, receipt=self.receipts,
                            report=self.report, runtime_lock=self.lock, now=NOW)
        self.assertEqual((doc["released"], doc["runtime_lock"]), (1, "held"))
        after = alerts()
        self.assertEqual(after.pop("1:ocr_receipt_unverified"), (1, "resolved", before.pop("1:ocr_receipt_unverified")[2]))
        self.assertEqual(after, before)  # the other refusal and the doubly held document are untouched
        row, = [json.loads(line) for line in (self.receipts / doc["receipt_file"]).read_text().splitlines()]
        self.assertEqual(row, {"schema": holds.RELEASE_SCHEMA, "sha256_prefix": digest(1)[:12],
                               "code": "EXTRACT_NOT_ACCEPTED", "attempts_before": 1, "released_at": NOW.isoformat(),
                               "run_report_sha256": hashlib.sha256(self.report.read_bytes()).hexdigest(),
                               "action": "alert_resolved"})
        pipeline = records_run.Pipeline.__new__(records_run.Pipeline)
        pipeline.root = records_run.Root(processing)
        self.assertIsNone(ne.held_outcome(pipeline, digest(1)))  # parsed again on the next run
        self.assertEqual(ne.held_outcome(pipeline, digest(2)), ne.NOT_ACCEPTED)
        ne._hold(pipeline, digest(1), ne.REFUSED_CODE + ":ocr_receipt_unverified")  # ... and refused again
        self.assertEqual(ne.held_outcome(pipeline, digest(1)), ne.NOT_ACCEPTED)  # held again: no loop
        self.assertEqual(alerts()["1:ocr_receipt_unverified"][:2], (2, "open"))

    def test_a_source_acceptance_limit_refusal_is_recheckable(self):
        # An original over the old 8 MiB acceptance bound (#2196 raised it to 64 MiB) is refused on every parse
        # until released; once the larger bound is installed a fresh parse can accept it.
        limit = "extract:{}:extraction_check_refused:source_acceptance_limit"
        project = self.root / "source-limit"
        make_project(project, [(1, True, limit, 1), (2, True, REFUSED, 1)], initialized=True)
        dry = holds.release(project, "EXTRACT_NOT_ACCEPTED")
        self.assertEqual((dry["eligible"], dry["held_by_other_code"], dry["items"]),
                         (1, 0, [{"sha256_prefix": digest(1)[:12], "attempts": 1}]))

    def test_an_invalid_evidence_size_refusal_is_recheckable(self):
        # A scan whose OCR artifacts exceeded the old 64 MiB acceptance total (now the 128 MiB enrollment bound) is
        # refused on every parse until released; once the larger total is installed a fresh parse can accept it.
        size = "extract:{}:extraction_check_refused:invalid_evidence_size"
        project = self.root / "evidence-size"
        make_project(project, [(1, True, size, 1), (2, True, REFUSED, 1)], initialized=True)
        dry = holds.release(project, "EXTRACT_NOT_ACCEPTED")
        self.assertEqual((dry["eligible"], dry["held_by_other_code"], dry["items"]),
                         (1, 0, [{"sha256_prefix": digest(1)[:12], "attempts": 1}]))

    def test_an_installed_reparse_timeout_refusal_is_recheckable(self):
        # A long scan (old bound 20 s, now 120 s) or a large workbook (60 s, now 240 s) whose acceptance reparse
        # outran its bound can be accepted on a fresh parse.
        for form in ("pdf", "workbook"):
            with self.subTest(form=form):
                slow = "extract:{}:extraction_check_refused:installed_" + form + "_reparse_timeout"
                project = self.root / f"reparse-timeout-{form}"
                make_project(project, [(1, True, slow, 1), (2, True, REFUSED, 1)], initialized=True)
                dry = holds.release(project, "EXTRACT_NOT_ACCEPTED")
                self.assertEqual((dry["eligible"], dry["held_by_other_code"], dry["items"]),
                                 (1, 0, [{"sha256_prefix": digest(1)[:12], "attempts": 1}]))

    def test_an_unsupported_complete_parser_refusal_is_recheckable(self):
        # A CSV held before acceptance had a complete parser for it (#2633 added csv/tsv) stays held on every run
        # until released, also under the engine that now accepts it.
        parser = "extract:{}:extraction_check_refused:unsupported_complete_parser"
        project = self.root / "parser-added"
        make_project(project, [(1, True, parser, 1), (2, True, REFUSED, 1)], initialized=True)
        dry = holds.release(project, "EXTRACT_NOT_ACCEPTED")
        self.assertEqual((dry["eligible"], dry["held_by_other_code"], dry["items"]),
                         (1, 0, [{"sha256_prefix": digest(1)[:12], "attempts": 1}]))

    def test_an_aggregate_evidence_bound_refusal_is_recheckable(self):
        # A long scan whose OCR artifacts exceeded the old 128 MiB enrollment total (now 768 MiB) stays held until
        # released; a scan still over the total is refused and held again.
        total = "extract:{}:extraction_check_refused:aggregate_evidence_bound"
        project = self.root / "evidence-total"
        make_project(project, [(1, True, REFUSED, 1), (2, True, total, 1)], initialized=True)
        dry = holds.release(project, "EXTRACT_NOT_ACCEPTED")
        self.assertEqual((dry["eligible"], dry["held_by_other_code"], dry["items"]),
                         (1, 0, [{"sha256_prefix": digest(2)[:12], "attempts": 1}]))

    def test_a_refusal_with_no_reason_on_record_is_recheckable(self):
        # A legacy refusal written before refusals carried a code, or one whose reason was not a fixed code, has
        # no reason on record (unlisted): a fresh parse by the current engine either accepts it or holds it again
        # under its real code. A refusal with a recorded reason (accept_status_rejected) still needs review.
        legacy, unlisted = "extract:{}:extraction_check_refused", "extract:{}:extraction_check_refused:unlisted"
        project = self.root / "unlisted"
        processing = make_project(project, [(1, True, legacy, 2), (2, True, unlisted, 1), (3, True, REFUSED, 1)],
                                  initialized=True)
        (processing / "runs").mkdir()
        (processing / "run.lock").touch()
        (processing / "runs" / f"extract-{RUN}.json").write_text(json.dumps({
            "schema": "records-extract-outcomes-v1", "run_id": RUN, "documents": []}))
        dry = holds.release(project, "EXTRACT_NOT_ACCEPTED")
        self.assertEqual((dry["eligible"], dry["held_by_other_code"], dry["items"]),
                         (2, 0, [{"sha256_prefix": digest(1)[:12], "attempts": 2},
                                 {"sha256_prefix": digest(2)[:12], "attempts": 1}]))
        doc = holds.release(project, "EXTRACT_NOT_ACCEPTED", apply=True, limit=2, receipt=self.receipts,
                            report=self.report, runtime_lock=self.lock, now=NOW)
        self.assertEqual(doc["released"], 2)
        pipeline = records_run.Pipeline.__new__(records_run.Pipeline)
        pipeline.root = records_run.Root(processing)
        self.assertIsNone(ne.held_outcome(pipeline, digest(1)))  # parsed again on the next run
        self.assertEqual(ne.held_outcome(pipeline, digest(3)), ne.NOT_ACCEPTED)
        ne._hold(pipeline, digest(1), ne.REFUSED_CODE + ":accept_status_rejected")  # refused again, now with a reason
        self.assertEqual(ne.held_outcome(pipeline, digest(1)), ne.NOT_ACCEPTED)  # held under its real code
        self.assertEqual(holds.release(project, "EXTRACT_NOT_ACCEPTED")["eligible"], 0)  # and not recheckable again

    def test_with_ocr_enabled_an_ocr_only_alert_no_longer_holds(self):
        # Live 1d7caf7c2ffe: a legacy refusal with no reason (recheckable) plus an October alert held only for the
        # then-missing OCR runtime. Once the stage plan runs OCR, native_extract skips that alert (held_outcome
        # ocr_enabled), so --ocr-enabled must not count it as another holding code; without it nothing changes.
        legacy = "extract:{}:extraction_check_refused"
        ocr_only = "extract:{}:ocr_needed_or_blank_page,ocr_runtime_unconfigured"
        project = self.root / "ocr-on"
        processing = make_project(project, [(1, True, legacy, 2), (2, True, REFUSED, 1)], initialized=True)
        with closing(sqlite3.connect(processing / "ledger.sqlite")) as db:
            db.execute("INSERT INTO alerts VALUES ('x',?,'t','t',1,'runtime','open')", (ocr_only.format(digest(1)),))
            db.commit()
        (processing / "runs").mkdir()
        (processing / "run.lock").touch()
        (processing / "runs" / f"extract-{RUN}.json").write_text(json.dumps({
            "schema": "records-extract-outcomes-v1", "run_id": RUN, "documents": []}))
        off = holds.release(project, "EXTRACT_NOT_ACCEPTED")
        self.assertEqual((off["eligible"], off["held_by_other_code"]), (0, 1))
        on = holds.release(project, "EXTRACT_NOT_ACCEPTED", ocr_enabled=True)
        self.assertEqual((on["eligible"], on["held_by_other_code"], on["items"]),
                         (1, 0, [{"sha256_prefix": digest(1)[:12], "attempts": 2}]))
        argv = ["release", "--project", str(project), "--code", "EXTRACT_NOT_ACCEPTED", "--json"]
        self.assertEqual(json.loads(run_main([*argv, "--ocr-enabled"])[1])["eligible"], 1)
        doc = holds.release(project, "EXTRACT_NOT_ACCEPTED", apply=True, limit=1, receipt=self.receipts,
                            report=self.report, runtime_lock=self.lock, now=NOW, ocr_enabled=True)
        self.assertEqual(doc["released"], 1)
        pipeline = records_run.Pipeline.__new__(records_run.Pipeline)
        pipeline.root = records_run.Root(processing)
        self.assertIsNone(ne.held_outcome(pipeline, digest(1), ocr_enabled=True))  # parsed with OCR on the next run
        self.assertEqual(ne.held_outcome(pipeline, digest(1)), ne.AWAITING_OCR)  # with OCR off it stays held

    def test_a_workbook_policy_hold_is_released_by_resolving_its_alert(self):
        # A workbook held while no native workbook policy qualified it holds at any count: once the stage plan loads
        # --workbook-policy, release resolves its alert so the next run parses it under the policy.
        held = "workbook_cached_values_and_objects_not_reviewed"
        project = self.root / "workbook"
        processing = make_project(project, [(1, True, held, 1), (2, True, REFUSED, 1)], initialized=True)
        (processing / "runs").mkdir()
        (processing / "run.lock").touch()
        (processing / "runs" / f"extract-{RUN}.json").write_text(json.dumps({
            "schema": "records-extract-outcomes-v1", "run_id": RUN, "documents": []}))
        dry = holds.release(project, "WORKBOOK_POLICY_REQUIRED")
        self.assertEqual((dry["eligible"], dry["held_by_other_code"], dry["items"]),
                         (1, 0, [{"sha256_prefix": digest(1)[:12], "attempts": 1}]))
        doc = holds.release(project, "WORKBOOK_POLICY_REQUIRED", apply=True, limit=1, receipt=self.receipts,
                            report=self.report, runtime_lock=self.lock, now=NOW)
        self.assertEqual(doc["released"], 1)
        row, = [json.loads(line) for line in (self.receipts / doc["receipt_file"]).read_text().splitlines()]
        self.assertEqual((row["code"], row["action"]), ("WORKBOOK_POLICY_REQUIRED", "alert_resolved"))
        pipeline = records_run.Pipeline.__new__(records_run.Pipeline)
        pipeline.root = records_run.Root(processing)
        self.assertIsNone(ne.held_outcome(pipeline, digest(1)))  # parsed again on the next run
        self.assertEqual(ne.held_outcome(pipeline, digest(2)), ne.NOT_ACCEPTED)
        ne._hold(pipeline, digest(1), ne.WORKBOOK_REFUSED_CODE)  # ... and a policy refusal holds it again
        self.assertEqual(ne.held_outcome(pipeline, digest(1)), ne.WORKBOOK_HELD)

    def test_a_reader_failure_is_released_only_by_its_exact_code(self):
        # A large audit workbook the old reader failed on holds as CORRUPT_DOCUMENT at any count. After a reader
        # change, release resolves that one alert; another corrupt code stays held, and a repeat failure holds again.
        failed = "decoder_unavailable_or_failed"
        project = self.root / "reader"
        processing = make_project(project, [(1, True, failed, 1), (2, True, "invalid_or_bounded_parser_output", 1),
                                            (3, True, failed + ",extraction_error", 1)], initialized=True)
        (processing / "runs").mkdir()
        (processing / "run.lock").touch()
        (processing / "runs" / f"extract-{RUN}.json").write_text(json.dumps({
            "schema": "records-extract-outcomes-v1", "run_id": RUN, "documents": []}))
        doc = holds.release(project, failed, apply=True, limit=3, receipt=self.receipts,
                            report=self.report, runtime_lock=self.lock, now=NOW)
        self.assertEqual((doc["released"], doc["items"]), (1, [{"sha256_prefix": digest(1)[:12], "attempts": 1}]))
        pipeline = records_run.Pipeline.__new__(records_run.Pipeline)
        pipeline.root = records_run.Root(processing)
        self.assertIsNone(ne.held_outcome(pipeline, digest(1)))  # parsed again on the next run
        self.assertEqual([ne.held_outcome(pipeline, digest(n)) for n in (2, 3)], [ne.CORRUPT, ne.CORRUPT])
        ne._hold(pipeline, digest(1), failed)  # ... and a repeat failure holds it again
        self.assertEqual(ne.held_outcome(pipeline, digest(1)), ne.CORRUPT)

    def test_a_parser_exception_is_released_only_by_its_exact_code(self):
        # An AES PDF without a crypto library holds as CORRUPT_DOCUMENT/extraction_error. Once the library is there,
        # release resolves that one alert; a document held by a second code stays held.
        project = self.root / "raised"
        processing = make_project(project, [(1, True, "extraction_error", 1),
                                            (2, True, "decoder_unavailable_or_failed,extraction_error", 1)],
                                  initialized=True)
        (processing / "runs").mkdir()
        (processing / "run.lock").touch()
        (processing / "runs" / f"extract-{RUN}.json").write_text(json.dumps({
            "schema": "records-extract-outcomes-v1", "run_id": RUN, "documents": []}))
        doc = holds.release(project, "extraction_error", apply=True, limit=2, receipt=self.receipts,
                            report=self.report, runtime_lock=self.lock, now=NOW)
        self.assertEqual((doc["released"], doc["items"]), (1, [{"sha256_prefix": digest(1)[:12], "attempts": 1}]))
        pipeline = records_run.Pipeline.__new__(records_run.Pipeline)
        pipeline.root = records_run.Root(processing)
        self.assertIsNone(ne.held_outcome(pipeline, digest(1)))
        self.assertEqual(ne.held_outcome(pipeline, digest(2)), ne.CORRUPT)

    def test_workbook_size_recheck_selects_only_the_exact_hold(self):
        bound = "workbook_row_bound"
        project = self.root / "workbook-bound"
        make_project(project, [(1, True, bound, 1), (2, True, "workbook_policy_refused", 1),
                               (3, True, bound + ",workbook_policy_refused", 1)], initialized=True)
        dry = holds.release(project, bound)
        self.assertEqual((dry["eligible"], dry["released"], dry["items"]),
                         (1, 0, [{"sha256_prefix": digest(1)[:12], "attempts": 1}]))


if __name__ == "__main__":
    unittest.main()
