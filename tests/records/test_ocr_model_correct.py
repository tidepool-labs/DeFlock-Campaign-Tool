"""Model-corrected OCR pages (AGE-2758, G 12-10 card A: "Let the model correct the scanned text from the page image; a second
model double-checks; recorded as model-corrected with your OK").

Protects: only a correction a different model verified is journaled and applied; the analysis then reads the corrected text
for that page while the OCR text and reviews.jsonl stay as they were; a DOUBT after correction is never journaled; a
same-model (or same-session) verifier is refused at every step; a page outside G's pin is refused at apply.
"""
import hashlib
import json
import sqlite3
from unittest import mock

from campaign_tool.records import analysis_export as ae
from campaign_tool.records import console_cited_pages, console_journal, console_ocr, console_snapshot, ocr_model_check as omc, ocr_review
from campaign_tool.records import console_page_document as cpd, run_stages
from campaign_tool.records.extraction_routes import OCR_METHOD
from campaign_tool.records.ledger import store
from tests.records import test_ocr_model_check as base

CORRECTED_B = "Bravo scan text: retention 30 days\nPage 1 of 1"


class ModelCorrect(base.ModelCheckBase):
    def corrected(self, verdicts, corrector=("sol-6.2", "s-1"), verifier=("terra-6.1", "s-2")):
        """The AGE-2698 check (A MATCH, B DOUBT), B corrected by one model, then the other model's verdicts bound."""
        self.prepared({self.id_a: ("MATCH", "ok"), self.id_b: ("DOUBT", "line 2 missing")})
        (self.out / ("%s-p1.corrected.txt" % self.sha_b[:12])).write_text(CORRECTED_B)
        self.assertEqual(self.run_cli("correct", "--checks", str(self.out / "checks.json"), "--model", corrector[0],
                                      "--session", corrector[1])[0], 0)
        (self.tmp / "verdicts.json").write_text(json.dumps({self.id_b: {"verdict": v, "reason": r} for v, r in [verdicts]}))
        return self.run_cli("verify", "--corrections", str(self.corrections), "--verdicts", str(self.tmp / "verdicts.json"),
                            "--model", verifier[0], "--session", verifier[1])

    @property
    def corrections(self):
        return self.out / omc.CORRECTIONS

    def record_corrections(self, *extra):
        return self.run_cli("record-corrections", "--corrections", str(self.corrections), "--export-root", str(self.root),
                            "--decisions-dir", str(self.j), *extra)

    def analysis(self, sha, run):
        return self.state(sha, run)

    def test_a_verified_correction_is_journaled_applied_and_read_by_the_analysis_with_the_ocr_kept(self):
        self.assertEqual(self.analysis(self.sha_b, "run_20261110T160000Z_aaaaaaaa")[0::2], ("ocr_unreviewed", "TEXT_NOT_READY"))
        self.assertEqual(self.corrected(("MATCH", "every word and number agrees with the image"))[0], 0)
        code, out, _ = self.record_corrections()  # dry run
        self.assertEqual((code, self.lines()), (0, []))
        self.assertIn("WOULD_JOURNAL " + self.id_b, out)
        self.assertEqual(self.record_corrections("--apply")[0], 0)
        (entry,) = self.lines()
        self.assertEqual((entry["action"], entry["target_id"], entry["actor"]), ("ocr_correct", self.id_b, "model:sol-6.2/" + base.SCOPE))
        self.assertEqual(json.loads(entry["value"])["corrected_text"], CORRECTED_B)
        self.assertEqual(self.record_corrections("--apply")[0], 1)  # a second run journals nothing new
        self.assertEqual(len(self.lines()), 1)
        self.assertEqual(self.apply_journal(), ["APPLIED"])
        (row,) = ocr_review.read_corrections(self.reviews)
        self.assertEqual((row["corrected_text"], row["corrector_model"], row["verifier_model"], row["scope"]),
                         (CORRECTED_B, "sol-6.2", "terra-6.1", base.SCOPE))
        self.assertEqual(self.review_lines(), [])  # no person's review is written
        state, body, code = self.analysis(self.sha_b, "run_20261110T160001Z_bbbbbbbb")
        self.assertEqual((state, code, body), ("text_reviewed", None, "[[PAGE 1]]\n%s\n" % CORRECTED_B))
        self.make_export(base.base.RUN2)
        shown = next(r for r in self.model()["rows"] if r["id"] == self.id_b)
        self.assertEqual((shown["state"], shown["text"], shown["corrected_text"]),
                         ("corrected", "Bravo scan text: retention 30 days", CORRECTED_B))  # the original OCR is kept
        page = self.get("/ocr-review?id=" + self.id_b)
        for text in ("Corrected by computer (you allowed this on Dec 10)", "What the computer first read (kept unchanged)",
                     "Page 1 of 1", "terra-6.1", "model-corrected (G-authorized 12-10)"):
            self.assertIn(text, page)
        self.assertNotIn("<form", page)
        self.assertEqual(self.apply_journal(), ["ALREADY"])

    def test_a_doubt_after_correction_is_never_journaled_and_goes_to_g(self):
        self.assertEqual(self.corrected(("DOUBT", "weight 18 LB read as 1.8"))[0], 0)
        code, out, _ = self.record_corrections("--apply")
        self.assertEqual(code, 0)
        self.assertIn("DOUBT %s weight 18 LB read as 1.8 | image %s-p1.png" % (self.id_b, self.sha_b[:12]), out)
        self.assertEqual(self.lines(), [])

    def test_a_same_model_or_same_session_verifier_is_refused(self):
        for verifier in (("SOL-6.2", "s-2"), ("terra-6.1", "s-1")):
            code, _, err = self.corrected(("MATCH", "ok"), verifier=verifier)
            self.assertEqual((code, err.strip()), (1, "ocr_model_check_refused: verifier_not_independent"), verifier)
            self.corrections.unlink()
            (self.out / "checks.json").unlink()
            for leftover in self.out.iterdir():
                leftover.unlink()
            self.out.rmdir()
        # A hand-edited corrections file naming the same model is refused before any journal line...
        self.assertEqual(self.corrected(("MATCH", "ok"))[0], 0)
        doc = json.loads(self.corrections.read_text())
        doc["verifier"]["model"] = "sol-6.2"
        self.corrections.write_text(json.dumps(doc))
        self.assertEqual(self.record_corrections("--apply")[1:], ("", "ocr_model_check_refused: verifier_not_independent\n"))
        self.assertEqual(self.lines(), [])
        # ...and so is a journal entry that names it, at apply.
        pin = self.server.pinner.pin()
        value = console_journal._canon({"confidence": None, "derivative_sha256": self.model_row(self.id_b)["derivative_sha256"],
                                        "corrected_text": CORRECTED_B, "corrected_sha256": omc._sha(CORRECTED_B.encode()),
                                        "verifier_model": "sol-6.2"})
        console_journal.append(str(self.j), pin, "model:sol-6.2/" + base.SCOPE, omc.ROUTE, "ocr_correct", self.id_b, None, value)
        self.assertEqual(self.apply_journal(), ["REFUSED ocr_correction_same_model"])
        self.assertEqual(ocr_review.read_corrections(self.reviews), [])

    def test_a_changed_correction_file_or_a_page_outside_the_pin_is_refused(self):
        self.assertEqual(self.corrected(("MATCH", "ok"))[0], 0)
        (self.out / ("%s-p1.corrected.txt" % self.sha_b[:12])).write_text(CORRECTED_B + " 31")
        code, out, _ = self.record_corrections("--apply")
        self.assertEqual(code, 1)
        self.assertIn("REFUSED %s corrected_file_changed" % self.id_b, out)
        self.assertEqual(self.lines(), [])
        pin = self.server.pinner.pin()
        value = console_journal._canon({"confidence": None, "derivative_sha256": self.model_row(self.id_b)["derivative_sha256"],
                                        "corrected_text": CORRECTED_B, "corrected_sha256": omc._sha(CORRECTED_B.encode()),
                                        "verifier_model": "terra-6.1"})
        ocr_review.MODEL_CHECK_SCOPES[base.SCOPE] = frozenset({(self.sha_a, 1)})
        console_journal.append(str(self.j), pin, "model:sol-6.2/" + base.SCOPE, omc.ROUTE, "ocr_correct", self.id_b, None, value)
        self.assertEqual(self.apply_journal(), ["REFUSED ocr_model_unauthorized"])
        self.assertEqual(ocr_review.read_corrections(self.reviews), [])

    def test_a_check_only_scope_is_never_corrected(self):
        # protects: G's yes to a model CHECK of pages (AGE-893 "SCANS YES") never lets a model rewrite their text.
        self.prepared({self.id_a: ("MATCH", "ok"), self.id_b: ("DOUBT", "line 2 missing")})
        (self.out / ("%s-p1.corrected.txt" % self.sha_b[:12])).write_text(CORRECTED_B)
        value = console_journal._canon({"confidence": None, "derivative_sha256": self.model_row(self.id_b)["derivative_sha256"],
                                        "corrected_text": CORRECTED_B, "corrected_sha256": omc._sha(CORRECTED_B.encode()),
                                        "verifier_model": "terra-6.1"})
        with mock.patch.object(ocr_review, "CHECK_ONLY_SCOPES", frozenset({base.SCOPE})):
            code, _, err = self.run_cli("correct", "--checks", str(self.out / "checks.json"), "--model", "sol-6.2",
                                        "--session", "s-1")
            self.assertEqual((code, err.strip()), (1, "ocr_model_check_refused: scope_is_check_only"))
            self.assertFalse(self.corrections.exists())
            console_journal.append(str(self.j), self.server.pinner.pin(), "model:sol-6.2/" + base.SCOPE, omc.ROUTE,
                                   "ocr_correct", self.id_b, None, value)
            self.assertEqual(self.apply_journal(), ["REFUSED ocr_model_unauthorized"])
            self.assertEqual(ocr_review.read_corrections(self.reviews), [])

    def test_a_broken_corrections_chain_fails_closed(self):
        self.assertEqual(self.corrected(("MATCH", "ok"))[0], 0)
        self.assertEqual(self.record_corrections("--apply")[0], 0)
        self.assertEqual(self.apply_journal(), ["APPLIED"])
        path = self.reviews.parent / ocr_review.CORRECTIONS
        path.write_bytes(path.read_bytes().replace(b"Page 1 of 1", b"Page 1 of 2"))  # the text no longer hashes
        with self.assertRaises(ocr_review.ChainBroken):
            ocr_review.read_corrections(self.reviews)
        with self.assertRaises(OSError):  # the text state refuses the whole run (never read as reviewed)
            self.analysis(self.sha_b, "run_20261110T160002Z_cccccccc")
        with run_stages.ledger_ro(self.processing) as db:
            db.row_factory = sqlite3.Row
            self.assertEqual(ae._text(db, self.processing, self.sha_b, "text_reviewed"), (None, None, "TEXT_NOT_READY"))
            with self.assertRaises(ocr_review.ChainBroken):
                ocr_review.pending(db, self.reviews)
        self.assertEqual(console_ocr.model(self.live)["code"], "ocr_review_chain_broken")
        self.cite_b()  # the cited-page view refuses too, never shows the OCR text as pending
        self.assertEqual(console_cited_pages.read(self.live, base.base.RUN2),
                         {"state": "unavailable", "code": "ocr_review_chain_broken"})

    def applied(self):
        self.assertEqual(self.corrected(("MATCH", "ok"))[0], 0)
        self.assertEqual(self.record_corrections("--apply")[0], 0)
        self.assertEqual(self.apply_journal(), ["APPLIED"])

    def set_page(self, column, value):
        with store.ledger(self.database) as con:
            con.execute("UPDATE page_state SET %s=? WHERE original_sha256=?" % column, (value, self.sha_b))
            con.commit()

    def set_confidence(self, value):
        self.set_page("confidence", value)

    def cite_b(self):
        """Same-run citations of page 1 of B, on producer-shaped received items (each with its deadlines list)."""
        path = self.live / "run-outputs" / base.base.RUN2 / "outcomes" / "received-items.json"
        doc = json.loads(path.read_text())
        doc["items"] = [dict(item, deadlines=[]) for item in doc["items"]]
        path.write_text(json.dumps(doc))
        self.write_citations(base.base.RUN2, self.sha_b)

    def test_a_correction_that_no_longer_binds_never_exports_text_even_for_a_ready_manifest(self):
        # protects: a `text_reviewed` manifest made while the correction bound must not export the OCR (or the old
        # corrected) text once the page's confidence or derivative changed: the correction that no longer binds counts as a
        # decision, also when the new confidence (80 or more) would let an unreviewed page be read with a flag.
        self.applied()
        self.assertEqual(self.analysis(self.sha_b, "run_20261110T160001Z_bbbbbbbb")[0::2], ("text_reviewed", None))
        derivative = self.model_row(self.id_b)["derivative_sha256"]
        for column, value in (("confidence", 50.0), ("confidence", 80.0), ("confidence", 97.5),
                              ("derivative_sha256", "f" * 64)):
            self.set_page(column, value)
            with run_stages.ledger_ro(self.processing) as db:
                db.row_factory = sqlite3.Row
                for state in ("text_reviewed", "ocr_flagged"):
                    self.assertEqual(ae._text(db, self.processing, self.sha_b, state), (None, None, "TEXT_NOT_READY"),
                                     (column, value, state))
            self.set_page(column, derivative if column == "derivative_sha256" else None)
        with run_stages.ledger_ro(self.processing) as db:  # bound again: the corrected text is exported once more
            db.row_factory = sqlite3.Row
            self.assertEqual(ae._text(db, self.processing, self.sha_b, "text_reviewed"),
                             (("[[PAGE 1]]\n%s\n" % CORRECTED_B).encode(), 1, None))

    def test_the_cited_page_view_shows_the_corrected_text_the_analysis_reads_live_and_exported(self):
        # protects: /page shows a cited corrected page as model-corrected with the same bound text and hash the analysis
        # export uses, never the OCR unit marked pending; the live projection and the pinned export agree.
        self.cite_b()
        ocr_b = ("not_applicable", "Bravo scan text: retention 30 days")  # this fixture's page manifest names no OCR method
        (row,) = console_cited_pages.read(self.live, base.base.RUN2)["pages"]
        self.assertEqual((row["review_state"], row["text"]), ocr_b)
        self.applied()
        live = console_cited_pages.read(self.live, base.base.RUN2)
        (row,) = live["pages"]
        digest = hashlib.sha256(CORRECTED_B.encode()).hexdigest()
        self.assertEqual((row["review_state"], row["text"], row["text_sha256"], row["route"]),
                         ("model_corrected", CORRECTED_B, digest, "ocr"))
        self.assertIs(console_cited_pages.validate(live, base.base.RUN2), live)
        _, body, _ = self.analysis(self.sha_b, "run_20261110T160001Z_bbbbbbbb")
        self.assertEqual(body, "[[PAGE 1]]\n%s\n" % row["text"])  # the same text the analysis reads
        self.make_export(base.base.RUN2)
        pinned = json.loads((self.root / "current" / "console-model" / "cited-pages.json").read_text())
        self.assertEqual(pinned, live)
        page = self.get("/page?doc=%s&p=1" % self.sha_b[:12])
        for text in ("Model-corrected (G-authorized 12-10)", "Page 1 of 1"):
            self.assertIn(text, page)
        self.assertNotIn("Awaiting review", page)
        with run_stages.ledger_ro(self.processing) as db:  # the document page's OCR list names it too
            (waiting,) = [p for p in ocr_review.pages(db) if p["original_sha256"] == self.sha_b]
        source = console_snapshot.SnapshotSource(self.server.pinner.pin())
        listed, _ = cpd._ocr({"source": source}, self.sha_b, [(1, OCR_METHOD, "partial", None, 1, waiting["confidence"],
                                                              waiting["derivative_sha256"])], "ocr_flagged")
        self.assertEqual([(page, state) for page, _, state in listed], [(1, cpd.OCR_REVIEW["corrected"])])
        self.assertEqual((self.model_row(self.id_b)["state"], cpd.OCR_REVIEW["corrected"]),
                         ("corrected", "Model-corrected (G-authorized 12-10)"))
        self.set_confidence(50.0)  # no longer bound: the current OCR text again
        (row,) = console_cited_pages.read(self.live, base.base.RUN2)["pages"]
        self.assertEqual((row["review_state"], row["text"]), ocr_b)


if __name__ == "__main__":
    base.unittest.main()
