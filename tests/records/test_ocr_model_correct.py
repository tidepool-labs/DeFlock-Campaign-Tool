"""Model-corrected OCR pages (AGE-2758, G 12-10 card A: "Let the model correct the scanned text from the page image; a second
model double-checks; recorded as model-corrected with your OK").

Protects: only a correction a different model verified is journaled and applied; the analysis then reads the corrected text
for that page while the OCR text and reviews.jsonl stay as they were; a DOUBT after correction is never journaled; a
same-model (or same-session) verifier is refused at every step; a page outside G's pin is refused at apply.
"""
import json
import sqlite3

from campaign_tool.records import analysis_export as ae
from campaign_tool.records import console_journal, console_ocr, ocr_model_check as omc, ocr_review, run_stages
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
        for text in ("Model-corrected (G-authorized 12-10)", "Original OCR text (kept unchanged)", "Page 1 of 1", "terra-6.1"):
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


if __name__ == "__main__":
    base.unittest.main()
