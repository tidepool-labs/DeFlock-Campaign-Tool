"""DF2007-07: OCR pages at or above the confidence bar reach analysis flagged; a finding citing one waits for its confirmation.

Synthetic ledgers and analysis roots only. Building blocks come from the export, bridge and packet-outbox test fixtures.
"""
import contextlib
import csv
import fcntl
import io
import itertools
import json
import os
import subprocess
import sys
import unittest
from unittest import mock

from campaign_tool.records import analysis_bridge as bridge, analysis_export as ae, ocr_review
from campaign_tool.records.ledger import store
from campaign_tool.records.outcomes import textstate as ts
from tests.records import test_analysis_bridge as tb, test_analysis_export as tae, test_analysis_packet_outbox as to
from tests.records.test_outcome_textstate import finish_extract, write_extract_list

LEGACY_HEADER = "original_sha256,agency_id,request_id,pages,text_sha256,state,received_at,received_at_source"
FLAGGED_WORDS = "Text came from scanning (OCR); usable for analysis with a flag, not yet visually confirmed."


def set_pages(database, digest, **pages):
    """pages: pN=(confidence or None, needs_visual_review) for the document's page N."""
    with store.ledger(database) as con:
        for key, (confidence, needs) in pages.items():
            con.execute("UPDATE page_state SET confidence=?, needs_visual_review=? WHERE original_sha256=? AND page_no=?",
                        (confidence, needs, digest, int(key[1:])))
        con.commit()


def mark(project, digest, page, decision):
    with contextlib.redirect_stdout(io.StringIO()):
        return ocr_review.main(["mark", "--project", str(project), "--original-sha256", digest, "--page", str(page),
                                "--decision", decision, "--reviewer-label", "organizer"])


class PagePolicyTests(unittest.TestCase):
    """The admitted page policy decides text state and export; a flag never stands for a review."""

    def setUp(self):
        self.e = tae.AnalysisExportTests("test_ready_record_exports_text_dates_and_hashes")
        self.e.setUp()
        self.addCleanup(self.e.doCleanups)
        self.counter = itertools.count()

    def doc(self, p1, p2=(None, 0)):
        digest, _ = self.e.document(tae.PAGES, "ag1")
        finish_extract(self.e.database, digest)
        set_pages(self.e.database, digest, p1=p1, p2=p2)
        return digest

    def settle(self, run, digest):
        """The outputs stage for one run (text state, then the manifest); -> (text state, the run's exported folder)."""
        self.e.settled_run(run, [digest], digest)
        state = {r["sha256"]: r["state"] for r in json.loads(
            (self.e.project / "run-outputs" / run / "text-state.json").read_text())["records"]}[digest]
        return state, self.e.export_dir("--run", run) / run

    def test_92_confidence_exports_flagged_and_80_79_60_none_and_rejected_follow_the_admitted_policy(self):
        for confidence, decision, state, exported in ((92.0, None, "ocr_flagged", True), (80.0, None, "ocr_flagged", True),
                                                      (79.99, None, "ocr_unreviewed", False), (60.0, None, "ocr_unreviewed", False),
                                                      (None, None, "ocr_unreviewed", False), (92.0, "rejected", "could_not_be_read", False),
                                                      (60.0, "confirmed", "text_reviewed", True)):
            with self.subTest(confidence=confidence, decision=decision):
                digest = self.doc((confidence, 1))
                if decision:
                    self.assertEqual(mark(self.e.project, digest, 1, decision), 0)
                run = "run_202611%02dT000000Z_%s" % (10 + next(self.counter), "d" * 8)
                got, folder = self.settle(run, digest)
                self.assertEqual(got, state)
                row = {r["original_sha256"]: r for r in self.e.rows(folder)}[digest]
                self.assertEqual(row["state"], "exported" if exported else "TEXT_NOT_READY")
                self.assertEqual((folder / "texts" / (digest + ".txt")).exists(), exported)
                if state == "ocr_flagged":
                    self.assertEqual(row["page_flags"], '{"1":"read_with_flag"}')
                    self.assertEqual((folder / "texts" / (digest + ".txt")).read_text(),
                                     "[[PAGE 1 FLAGGED]]\nFirst page text\n[[PAGE 2]]\nSecond page text\n")
                else:
                    self.assertNotIn("page_flags", row)  # a run with nothing flagged keeps the legacy eight columns

    def test_textstate_words_and_counts_for_a_flagged_record(self):
        digest = self.doc((92.0, 1))
        self.e.settled_run(tae.R1, [digest], digest)
        report = json.loads((self.e.project / "run-outputs" / tae.R1 / "text-state.json").read_text())
        self.assertEqual([(r["state"], r["words"]) for r in report["records"]], [("ocr_flagged", FLAGGED_WORDS)])
        self.assertEqual(report["counts"]["ocr_flagged"], 1)
        self.assertEqual(sum(report["counts"].values()), 1)
        self.assertIn("| ocr_flagged | 1 |", (self.e.project / "run-outputs" / tae.R1 / "text-state.md").read_text())

    def test_policy_is_called_for_every_review_page_and_a_mixed_record_exports_no_partial_text(self):
        digest = self.doc((92.0, 1), (60.0, 1))  # page 1 flaggable, page 2 held
        with mock.patch.object(ae.ocr_review, "page_use_allowed", wraps=ocr_review.page_use_allowed) as spy:
            state, folder = self.settle(tae.R1, digest)
        self.assertEqual(state, "ocr_unreviewed")
        self.assertTrue(spy.called)
        self.assertFalse((folder / "texts").exists())
        self.assertEqual([r["state"] for r in self.e.rows(folder)], ["TEXT_NOT_READY"])
        self.assertEqual(mark(self.e.project, digest, 2, "confirmed"), 0)  # page 2 confirmed: page 1 still flagged
        state, folder = self.settle(tae.R2, digest)
        self.assertEqual(state, "ocr_flagged")
        self.assertEqual(self.e.rows(folder)[0]["page_flags"], '{"1":"read_with_flag"}')

    def test_a_stale_text_reviewed_manifest_cannot_bypass_a_rejection_or_a_changed_binding(self):
        digest = self.doc((60.0, 1))
        self.assertEqual(mark(self.e.project, digest, 1, "confirmed"), 0)
        self.e.make_run(tae.R1, [(digest, "text_reviewed", "rq1")])
        self.assertEqual(self.e.rows(self.e.export_dir("--run", tae.R1) / tae.R1)[0]["state"], "exported")
        with store.ledger(self.e.database) as con:  # the page is read again: the old confirmation no longer binds
            con.execute("UPDATE page_state SET derivative_sha256=? WHERE original_sha256=? AND page_no=1", ("e" * 64, digest))
            con.commit()
        self.e.make_run(tae.R2, [(digest, "text_reviewed", "rq1")])
        folder = self.e.export_dir("--run", tae.R2) / tae.R2
        self.assertEqual([r["state"] for r in self.e.rows(folder)], ["TEXT_NOT_READY"])
        self.assertFalse((folder / "texts").exists())
        rejected = self.doc((92.0, 1))
        self.assertEqual(mark(self.e.project, rejected, 1, "rejected"), 0)
        self.e.make_run(tae.R3, [(rejected, "text_reviewed", "rq1")])  # even a manifest that says reviewed
        self.assertEqual([r["state"] for r in self.e.rows(self.e.export_dir("--run", tae.R3) / tae.R3)], ["TEXT_NOT_READY"])

    def test_a_broken_review_chain_is_never_read_as_confirmation(self):
        digest = self.doc((92.0, 1))
        self.assertEqual(mark(self.e.project, digest, 1, "confirmed"), 0)
        reviews = self.e.project / "ocr-review-v1" / "reviews.jsonl"
        reviews.write_text(reviews.read_text().replace('"prev_line_sha256":null', '"prev_line_sha256":"%s"' % ("f" * 64)))  # the chain no longer holds
        write_extract_list(self.e.project, tae.R1, [digest])
        with self.assertRaises(OSError):
            ts.write_run_textstate(self.e.project, tae.R1)
        self.e.make_run(tae.R2, [(digest, "ocr_flagged", "rq1")])
        self.assertEqual([r["state"] for r in self.e.rows(self.e.export_dir("--run", tae.R2) / tae.R2)], ["TEXT_NOT_READY"])

    def test_legacy_runs_keep_their_exact_bytes_and_a_mixed_run_adds_the_column_only_for_itself(self):
        confirmed = self.doc((60.0, 1))
        self.assertEqual(mark(self.e.project, confirmed, 1, "confirmed"), 0)
        plain, _ = self.e.document(tae.PAGES, "ag1")
        self.e.make_run(tae.R1, [(confirmed, "text_reviewed", "rq1"), (plain, "text_reviewed", "rq1")])
        folder = self.e.export_dir("--run", tae.R1) / tae.R1
        text = (folder / "TEXTS.csv").read_text()
        self.assertEqual(text.splitlines()[0], LEGACY_HEADER)
        self.assertEqual({ln.count(",") for ln in text.splitlines()}, {7})
        self.assertTrue(all("FLAGGED" not in p.read_text() for p in (folder / "texts").iterdir()))
        flagged = self.doc((92.0, 1))
        self.e.make_run(tae.R2, [(confirmed, "text_reviewed", "rq1"), (flagged, "ocr_flagged", "rq1")])
        folder = self.e.export_dir("--run", tae.R2) / tae.R2
        rows = {r["original_sha256"]: r for r in self.e.rows(folder)}
        self.assertEqual((rows[confirmed]["page_flags"], rows[flagged]["page_flags"]), ("{}", '{"1":"read_with_flag"}'))
        self.assertEqual((folder / "TEXTS.csv").read_text().splitlines()[0], LEGACY_HEADER + ",page_flags")
        export = json.loads((folder / "EXPORT.json").read_text())  # the envelope is unchanged and covers the new bytes
        self.assertEqual(sorted(export), ["analysis_ready", "engine", "files", "run_id", "schema"])
        self.assertEqual(export["files"]["TEXTS.csv"], ae._sha((folder / "TEXTS.csv").read_bytes()))


class ReconcileInputTests(unittest.TestCase):
    """A real correction to an already exported page must not become an automatic replay exception."""

    def setUp(self):
        self.addCleanup(os.umask, os.umask(0o077))
        self.b = tb.AnalysisBridgeTests()
        self.b.setUp()
        self.addCleanup(self.b.doCleanups)
        self.b.profile(tb.AGX)
        self.root = self.b.root
        self.area = self.root / ".analysis"
        meta = FlagMetadataTests()
        self.sha = meta.SHA
        self.old = b"[[PAGE 1 FLAGGED]]\nprivate misread\n"
        self.new = b"[[PAGE 1]]\nprivate correction\n"
        for run, text, flags in ((tb.R1, self.old, '{"1":"read_with_flag"}'), (tb.R2, self.new, "{}")):
            _, files = meta.files(flags, text=text, pages="1", run=run, agency=tb.AGX)
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertTrue(bridge.receive(self.root, {run: files}))
                self.assertEqual(bridge.sync(self.root, False), int(run == tb.R2))
        self.assertEqual(self.b.outcomes(tb.R2, tb.AGX), ["TEXT_CONFLICT"])
        self.inputs = self.b.inputs(tb.AGX)
        self.target = self.inputs / "records" / (self.sha + ".txt")
        self.marker = self.inputs.parent / ".review" / "LOCK"
        self.marker.parent.mkdir(exist_ok=True)
        self.lock = self.area / "analysis.lock"
        self.lock.touch()
        self.folder = self.b.tmp / "exports" / ("20261102T010000Z-" + tb.R2)
        (self.folder / "console-model").mkdir(parents=True)
        (self.b.tmp / "current").symlink_to(self.folder)
        self.retained = self.area / "runs" / tb.R2
        self.pin = ae._sha((self.retained / "EXPORT.json").read_bytes())
        self.prepare()

    def prepare(self, *, extra=None, reverse=False, **changes):
        row = dict(id=self.sha + "-1", original_sha256=self.sha, page_no=1, state="corrected", text_code=None,
                   text_truncated=False, text="private misread", corrected_text="private correction",
                   corrector_model="author", verifier_model="checker")
        row.update(changes)
        pages = [row] if extra is None else [row, extra]
        if reverse:
            pages.reverse()
        name = "console-model/ocr-pages.json"
        data = json.dumps(dict(schema="records-console-model-v1", source_project_id="example", state="ok",
                               truncated=False, rows=pages)).encode()
        (self.folder / name).write_bytes(data)
        head = json.dumps(dict(schema="records-console-export-v1", source_project_id="example",
                               run_id=tb.R2, files={name: ae._sha(data)})).encode()
        (self.folder / "EXPORT.json").write_bytes(head)
        self.seal = ae._sha(head)

    def invoke(self, expected=1, undo=None):
        cmd = [sys.executable, "-I", "-B", tb.REPO / "deploy/records-runtime/reconcile_ocr_input.py",
               "--root", self.root, "--slug", tb.SLUG[tb.AGX], "--original", self.sha]
        cmd += ["--undo", undo] if undo else ["--console", self.folder, "--console-sha256", self.seal, "--analysis-sha256", self.pin]
        done = subprocess.run(cmd, capture_output=True, text=True)
        self.assertEqual(done.returncode, expected, done.stdout + done.stderr)
        self.assertFalse(done.stderr)
        self.assertNotIn("private", done.stdout)
        return json.loads(done.stdout) if not expected else done.stdout

    def test_verified_correction_replays_once_without_mutating_exports_or_bypassing_the_flag_hold(self):
        saved = tb.digest_tree(self.area / "runs")
        ledger = (self.area / "analysis-ledger.jsonl").read_bytes()
        old_sources = (self.inputs / "SOURCES.csv").read_bytes()
        receipt = self.invoke(0)
        self.assertEqual(receipt["state"], "REPLACED")
        self.assertEqual(self.target.read_bytes(), self.new)
        self.assertEqual((self.area / "analysis-ledger.jsonl").read_bytes(), ledger)
        self.assertEqual((self.inputs / "SOURCES.csv").read_bytes(), old_sources)
        self.assertFalse(self.marker.exists())
        self.assertEqual(self.target.stat().st_mode & 0o777, 0o600)
        self.assertIn("INPUT_DRIFT", self.invoke())
        def flags():
            return bridge._current_flags(self.root, tb.SLUG[tb.AGX], tb.AGX, {self.sha})[self.sha]

        self.assertIsNone(flags())  # the replacement alone cannot clear the citation hold
        self.assertEqual(self.b.sync()[0], 0)
        self.assertEqual(flags(), frozenset())
        self.assertEqual(self.b.sync()[0], 0)
        self.assertEqual(self.b.outcomes(tb.R2, tb.AGX), ["TEXT_CONFLICT", "SYNCED"])
        self.assertEqual((self.inputs / "SOURCES.csv").read_bytes().count(tb.R2.encode()), 1)
        self.assertEqual(self.invoke(0, receipt["receipt"])["state"], "RESTORED")
        self.assertEqual(self.target.read_bytes(), self.old)
        self.assertIsNone(flags())
        self.assertEqual(tb.digest_tree(self.area / "runs"), saved)

    def test_mismatched_correction_review_export_and_undo_drift_refuse(self):
        for bad in ({"verifier_model": "AUTHOR"}, {"state": "confirmed"}, {"text_truncated": True},
                    {"page_no": 2}, {"corrected_text": "different"}, {"text": "different"}):
            self.prepare(**bad)
            self.invoke()
        self.prepare()
        self.seal = "f" * 64
        self.assertIn("DIGEST_MISMATCH", self.invoke())
        self.prepare()
        self.assertEqual(self.target.read_bytes(), self.old)
        receipt = self.invoke(0)
        self.target.write_bytes(b"intervening edit")
        self.assertIn("DIGEST_MISMATCH", self.invoke(undo=receipt["receipt"]))
        self.assertEqual(self.target.read_bytes(), b"intervening edit")

    def test_stale_or_mismatched_proof_never_archives_an_input(self):
        saved = self.pin
        self.pin = "e" * 64
        self.assertIn("DIGEST_MISMATCH", self.invoke())
        self.pin = saved
        current = self.b.tmp / "current"
        current.unlink()
        current.symlink_to(self.b.tmp)
        self.assertIn("OLD_EXPORT", self.invoke())
        current.unlink()
        current.symlink_to(self.folder)
        self.target.write_bytes(self.old.replace(b"misread", b"different"))
        self.assertIn("INPUT_DRIFT", self.invoke())
        self.assertFalse(list(self.area.glob("ocr-backup-*")))

    def test_an_unrelated_held_page_stays_put_and_an_ambiguous_target_cannot_advance_in_either_order(self):
        other = "c" * 64
        held = self.target.with_name(other + ".txt")
        held.write_bytes(b"untouched")
        for reverse in (False, True):
            self.prepare(extra={"original_sha256": self.sha, "state": "pending"}, reverse=reverse)
            self.assertIn("REFUSED", self.invoke())
            self.assertEqual(self.target.read_bytes(), self.old)
            self.prepare(extra={"original_sha256": other, "state": "pending"}, reverse=reverse)
            receipt = self.invoke(0)
            self.assertEqual(self.target.read_bytes(), self.new)
            self.assertEqual(held.read_bytes(), b"untouched")
            self.invoke(0, receipt["receipt"])
            self.assertEqual(self.target.read_bytes(), self.old)
            self.assertEqual(held.read_bytes(), b"untouched")

    def test_live_writers_untrusted_paths_and_a_false_conflict_do_not_touch_input(self):
        with self.lock.open() as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.assertIn("BlockingIOError", self.invoke())
        self.marker.write_text("other")
        self.assertIn("FileExistsError", self.invoke())
        self.assertEqual(self.marker.read_text(), "other")
        self.marker.unlink()
        other = self.root / "separate"
        self.target.rename(other)
        self.target.symlink_to(other)
        self.assertIn("UNSAFE_PATH", self.invoke())
        self.assertTrue(self.target.is_symlink())
        self.assertEqual(other.read_bytes(), self.old)
        self.target.unlink()
        other.rename(self.target)
        bridge._log(self.root, kind="sync", run_id=tb.R2, agency_id=tb.AGX, slug=tb.SLUG[tb.AGX], outcome="SYNCED")
        self.assertIn("NO_CONFLICT", self.invoke())
        (self.root / "LAW.csv").touch()
        self.assertIn("ROOT_REFUSED", self.invoke())
        self.assertEqual(self.target.read_bytes(), self.old)


class FlagMetadataTests(unittest.TestCase):
    """Receipt accepts exactly the legacy header or the legacy header plus a closed, hash-bound page_flags."""
    SHA = "a" * 64
    TEXT = b"[[PAGE 1]]\nOne\n[[PAGE 2 FLAGGED]]\nTwo\n"

    def files(self, flags='{"2":"read_with_flag"}', header=None, text=None, pages="2", extra="", *, run=tb.R1, agency="ag"):
        text = self.TEXT if text is None else text
        header = header or ",".join(ae.FLAG_COLUMNS)
        row = [self.SHA, agency, "rq", pages, ae._sha(text), "exported", "", "", flags]
        sink = io.StringIO()
        writer = csv.writer(sink, lineterminator="\n")
        writer.writerow(header.split(","))
        writer.writerow(row[:len(header.split(","))] + ([extra] if extra else []))
        texts = sink.getvalue().encode()
        files = {"TEXTS.csv": texts, "analysis-ready.json": b"{}", "texts/%s.txt" % self.SHA: text}
        listed = {n: ae._sha(d) for n, d in files.items()}
        files["EXPORT.json"] = json.dumps({"schema": ae.SCHEMA, "run_id": run, "analysis_ready": "present", "files": listed}).encode()
        return run, files

    def test_a_consistent_extended_export_is_accepted_and_every_inconsistency_is_refused(self):
        self.assertTrue(bridge._verify(*self.files()))
        bad = {"unknown label": dict(flags='{"2":"confirmed"}'), "page beyond the count": dict(flags='{"3":"read_with_flag"}'),
               "marker disagrees": dict(flags='{"1":"read_with_flag"}'), "not canonical": dict(flags='{"2": "read_with_flag"}'),
               "duplicate key": dict(flags='{"2":"read_with_flag","2":"read_with_flag"}'), "not an object": dict(flags='["2"]'),
               "leading zero": dict(flags='{"02":"read_with_flag"}'), "not json": dict(flags="{"),
               "extra column": dict(extra="x"), "marker without metadata": dict(flags="{}"),
               "metadata without marker": dict(text=b"[[PAGE 1]]\nOne\n[[PAGE 2]]\nTwo\n"),
               "legacy header, marker present": dict(header=",".join(ae.COLUMNS))}
        for name, change in bad.items():
            with self.subTest(name):
                self.assertFalse(bridge._verify(*self.files(**change)))

    def test_a_legacy_export_has_no_flags(self):
        run, files = self.files(flags="", header=",".join(ae.COLUMNS), text=b"[[PAGE 1]]\nOne\n[[PAGE 2]]\nTwo\n")
        self.assertTrue(bridge._verify(run, files))
        self.assertEqual(bridge._rows(files["TEXTS.csv"])[0]["flags"], {})
        self.assertNotIn(b"page_flags", files["TEXTS.csv"])

    def test_snapshot_difference_is_only_the_flagged_token_of_whole_header_lines(self):
        old = b"[[PAGE 1]]\nOne\n[[PAGE 2 FLAGGED]]\nTwo\n"
        new = b"[[PAGE 1]]\nOne\n[[PAGE 2]]\nTwo\n"
        self.assertTrue(ae.annotation_only(old, new) and ae.annotation_only(new, old))
        for name, other in {"prose": b"[[PAGE 1]]\nOne\n[[PAGE 2]]\nTwo changed\n", "page count": b"[[PAGE 1]]\nOne\n",
                            "reordered": b"[[PAGE 2]]\nTwo\n[[PAGE 1]]\nOne\n", "other page number": b"[[PAGE 1]]\nOne\n[[PAGE 3]]\nTwo\n",
                            "prose that looks like a header": b"[[PAGE 1]]\nOne [[PAGE 2]]\n[[PAGE 2]]\nTwo\n"}.items():
            with self.subTest(name):
                self.assertFalse(ae.annotation_only(old, other))
        prose = b"[[PAGE 1]]\nsee the [[PAGE 2 FLAGGED]] note\n"
        self.assertFalse(ae.annotation_only(prose, b"[[PAGE 1]]\nsee the [[PAGE 2]] note\n"))


class FlaggedLifecycleTests(unittest.TestCase):
    """Export, receive, sync and tick on a synthetic root: the finding waits, and confirmation stages it on the next tick."""

    def setUp(self):
        original = tb.AnalysisBridgeTests.document

        def flagged(case, pages, agency, **kw):
            result = original(case, pages, agency, **kw)
            set_pages(case.database, result[0], p1=(None, 0), p2=(92.0, 1))  # the cited page 2 is the 92-confidence one
            return result

        self.o = to.PacketOutboxTests("test_empty_received_at_holds_the_finding_as_date_unavailable")
        self.addCleanup(self.o.doCleanups)
        with mock.patch.object(tb.AnalysisBridgeTests, "document", flagged):
            self.o.start()
        self.b, self.root = self.o.t.b, self.o.root
        self.input = self.root / "agencies" / to.tt.SLUG / "review" / "inputs" / "records" / (self.o.digest + ".txt")

    def new_run(self, run):
        self.b.record(run, tb.AGY, "rq1", "2026-11-02T18:00:00Z", digest=self.o.digest)
        done = self.b.cli("--project", str(self.b.project), "--after", tb.R1, "--max-runs", "10", "--stdout", command="analysis-export")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.b.sync("--receive", "--tar", "-", stdin=done.stdout)[0], 0)
        code, out, err = self.b.sync()
        self.assertEqual(code, 0, out + err)
        return out

    def runs(self):
        return self.o.t.verbs.count("run")

    def test_92_confidence_exports_flagged_and_its_finding_is_held_then_confirming_stages_it_on_the_next_tick(self):
        retained = (self.root / ".analysis" / "runs" / tb.R1 / "TEXTS.csv").read_text()
        self.assertEqual(retained.splitlines()[0], LEGACY_HEADER + ",page_flags")
        flagged_text = self.input.read_bytes()
        self.assertEqual(flagged_text, b"[[PAGE 1]]\nFirst page text\n[[PAGE 2 FLAGGED]]\nSecond page text\n")
        self.o.review("N1")  # checked fact plus a valid signed finding approval (DF2007-05): the page is the only hold
        self.o.tick("PACKET_ALL_HELD n=0 held=4 EVIDENCE_FACT_UNREVIEWED=3 EVIDENCE_PAGE_UNCONFIRMED=1")
        self.assertEqual(self.o.outbox(), [])
        self.assertEqual(self.o.ledger()[-1]["outcome"], "PACKET_ALL_HELD")
        ran = self.runs()
        self.assertEqual(mark(self.b.project, self.o.digest, 2, "confirmed"), 0)
        out = self.new_run(tb.R2)
        self.assertIn("SYNC %s %s SYNCED new_texts=0" % (tb.R2, tb.AGY), out)
        retained2 = (self.root / ".analysis" / "runs" / tb.R2 / "TEXTS.csv").read_text()
        self.assertEqual(retained2.splitlines()[0], LEGACY_HEADER)
        self.assertEqual(self.input.read_bytes(), flagged_text)  # the analysis snapshot keeps its export-time marker
        self.assertIn(b"FLAGGED", (self.root / ".analysis" / "runs" / tb.R1 / "texts" / (self.o.digest + ".txt")).read_bytes())
        line = self.o.tick("PACKET_STAGED")
        self.assertTrue(line.endswith(" n=1 held=3 EVIDENCE_FACT_UNREVIEWED=3"), line)
        self.assertEqual(self.runs(), ran)  # the finished review DAG was not rerun and no model was asked
        (path,) = self.o.outbox()
        self.assertEqual(len(json.loads(path.read_text())["packets"]), 1)
        self.o.tick("PACKET_UNCHANGED")
        self.assertEqual(self.o.outbox(), [path])

    def test_a_flagged_page_holds_before_the_finding_review_and_a_page_elsewhere_does_not(self):
        self.o.review("N1", approve=False)  # checked but never approved: FINDING_UNREVIEWED would hold it...
        self.o.tick("PACKET_ALL_HELD n=0 held=4 EVIDENCE_FACT_UNREVIEWED=3 EVIDENCE_PAGE_UNCONFIRMED=1")  # ...but the page comes first
        sources = self.o.out / "inputs" / "SOURCES.csv"
        self.assertTrue(sources.is_file())
        with store.ledger(self.b.database) as con:  # the page flagged in the next run is page 1, not the cited page 2
            con.execute("UPDATE page_state SET confidence=92.0, needs_visual_review=1 WHERE page_no=1")
            con.execute("UPDATE page_state SET confidence=NULL, needs_visual_review=0 WHERE page_no=2")
            con.commit()
        self.new_run(tb.R2)
        self.o.approve_finding("N1")
        line = self.o.tick("PACKET_STAGED")  # page 2 is unflagged now; page 1 is flagged but uncited
        self.assertTrue(line.endswith(" n=1 held=3 EVIDENCE_FACT_UNREVIEWED=3"), line)

    def test_malformed_or_conflicting_latest_evidence_holds_and_never_clears_an_older_flag(self):
        self.o.review("N1")
        root, slug, agency, sha = self.root, to.tt.SLUG, tb.AGY, self.o.digest
        self.assertEqual(bridge._current_flags(root, slug, agency, {sha}), {sha: frozenset({2})})
        self.assertEqual(bridge._current_flags(root, slug, "someone-else", {sha}), {})  # another agency cannot clear or set it
        self.assertEqual(mark(self.b.project, sha, 2, "confirmed"), 0)
        self.new_run(tb.R2)
        with mock.patch.object(bridge, "_load", wraps=bridge._load) as load:  # AGE-8259: older runs are not read again
            self.assertEqual(bridge._current_flags(root, slug, agency, {sha}), {sha: frozenset()})
        self.assertEqual([c.args[0].name for c in load.call_args_list], [tb.R2])
        with mock.patch.object(bridge, "_load", wraps=bridge._load) as load:  # a record no run holds: older runs are read,
            self.assertEqual(bridge._current_flags(root, slug, agency, {sha, "f" * 64}), {sha: frozenset()})  # and override nothing
        self.assertEqual([c.args[0].name for c in load.call_args_list], [tb.R2, tb.R1])
        newest = root / ".analysis" / "runs" / tb.R2 / "texts" / (sha + ".txt")
        newest.write_bytes(newest.read_bytes() + b"extra\n")  # evidence that no longer matches the analysis input
        self.assertEqual(bridge._current_flags(root, slug, agency, {sha}), {sha: None})
        self.o.tick("PACKET_ALL_HELD n=0 held=4 EVIDENCE_FACT_UNREVIEWED=3 EVIDENCE_PAGE_UNCONFIRMED=1")
        self.assertEqual(self.o.outbox(), [])
        (newest.parent.parent / "TEXTS.csv").write_text("not,this\n")  # an unreadable newest run: held, nothing older clears it
        self.assertEqual(bridge._current_flags(root, slug, agency, {sha}), {sha: None})


if __name__ == "__main__":
    unittest.main()
