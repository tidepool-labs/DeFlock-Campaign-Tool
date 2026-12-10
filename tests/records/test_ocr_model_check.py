"""Model-checked OCR pages (AGE-2698): a model's clear matches are journaled like the console's Confirm, applied with the
model label, and only on pages G pinned; doubtful pages are never journaled."""
import hashlib
import io
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from campaign_tool.records import console_journal, ocr_model_check as omc, ocr_review
from tests.records import test_console_ocr_review as base

SCOPE = "AGE-1"


class ModelCheck(base.OcrBase):
    def setUp(self):
        super().setUp()
        scopes = {**ocr_review.MODEL_CHECK_SCOPES, SCOPE: frozenset({(self.sha_a, 1), (self.sha_b, 1)})}
        patcher = mock.patch.dict(ocr_review.MODEL_CHECK_SCOPES, scopes)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.make_export()
        self.up()
        self.out = self.tmp / "checks"

    def render(self, argv, **kw):
        Path(argv[-1] + ".png").write_bytes(b"PNG " + argv[-1].encode())

    def prepared(self, verdicts):
        """prepare (pdftoppm stubbed), then fill in the model's verdicts the way the operator does."""
        originals = [self.project / "original-1", self.project / "original-3"]
        with mock.patch.object(omc.subprocess, "run", side_effect=self.render):
            self.assertEqual(self.run_cli("prepare", "--export-root", str(self.root), "--scope", SCOPE,
                                          *sum((["--pdf", str(p)] for p in originals), []), "--out", str(self.out))[0], 0)
        doc = json.loads((self.out / "checks.json").read_text())
        doc["model"] = "vision-m1"
        for check in doc["pages"]:
            check["verdict"], check["reason"] = verdicts[check["id"]]
        (self.out / "checks.json").write_text(json.dumps(doc))
        return doc

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = omc.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def record(self, *extra):
        return self.run_cli("record", "--checks", str(self.out / "checks.json"), "--export-root", str(self.root),
                            "--decisions-dir", str(self.j), *extra)

    def test_a_match_is_journaled_applied_with_the_model_label_and_a_doubt_is_left_for_g(self):
        doc = self.prepared({self.id_a: ("MATCH", "every word and number agrees"), self.id_b: ("DOUBT", "word 3 differs")})
        page_a = next(p for p in doc["pages"] if p["id"] == self.id_a)
        self.assertEqual(page_a["text_sha256"], hashlib.sha256(b"Alpha scan text: 12 cameras").hexdigest())
        self.assertEqual((self.out / ("%s-p1.txt" % self.sha_a[:12])).read_text(), "Alpha scan text: 12 cameras")
        code, out, _ = self.record()  # dry run: nothing journaled
        self.assertEqual(code, 0)
        self.assertIn("WOULD_JOURNAL " + self.id_a, out)
        self.assertIn("DOUBT %s word 3 differs" % self.id_b, out)
        self.assertEqual(self.lines(), [])
        self.assertEqual(self.record("--apply")[0], 0)
        (entry,) = self.lines()
        self.assertEqual((entry["action"], entry["target_id"], entry["actor"], entry["route"]),
                         ("ocr_confirm", self.id_a, "model:vision-m1/" + SCOPE, omc.ROUTE))
        self.assertEqual(json.loads(entry["value"]), {"confidence": 91.0, "derivative_sha256": page_a["derivative_sha256"]})
        self.assertIn("Confirm recorded; applies at the next records run", self.get("/ocr-review?id=" + self.id_a))
        code, out, _ = self.record("--apply")  # a second run journals nothing new
        self.assertEqual((code, len(self.lines())), (1, 1))
        self.assertIn("REFUSED %s not_waiting" % self.id_a, out)
        self.assertEqual(self.apply_journal(), ["APPLIED"])
        (review,) = self.review_lines()
        self.assertEqual((review["decision"], review["reviewer_label"], review["original_sha256"]),
                         ("confirmed", ocr_review.MODEL_LABEL, self.sha_a))
        self.assertNotIn("vision-m1", json.dumps(review))

    def test_a_changed_text_or_image_is_refused_before_anything_is_journaled(self):
        doc = self.prepared({self.id_a: ("MATCH", "ok"), self.id_b: ("MATCH", "ok")})
        image = self.out / next(p["image"] for p in doc["pages"] if p["id"] == self.id_b)
        image.write_bytes(b"another picture")
        doc["pages"][[p["id"] for p in doc["pages"]].index(self.id_a)]["text_sha256"] = "0" * 64
        (self.out / "checks.json").write_text(json.dumps(doc))
        code, out, _ = self.record("--apply")
        self.assertEqual(code, 1)
        self.assertIn("REFUSED %s text_changed" % self.id_a, out)
        self.assertIn("REFUSED %s image_changed" % self.id_b, out)
        self.assertEqual(self.lines(), [])

    def test_a_page_outside_the_pinned_scope_is_refused_by_the_writer_and_by_apply(self):
        self.prepared({self.id_a: ("MATCH", "ok"), self.id_b: ("MATCH", "ok")})
        ocr_review.MODEL_CHECK_SCOPES[SCOPE] = frozenset({(self.sha_a, 1)})
        code, out, _ = self.record("--apply")
        self.assertEqual(code, 1)
        self.assertIn("REFUSED %s out_of_scope" % self.id_b, out)
        self.assertEqual([e["target_id"] for e in self.lines()], [self.id_a])
        # A model entry the writer would never make (out of scope, or a reject) is refused at apply, not marked.
        pin = self.server.pinner.pin()
        for action, target in (("ocr_confirm", self.id_b), ("ocr_reject", self.id_b)):
            (self.j / console_journal.FILE).unlink()
            value = console_journal._canon({"confidence": None, "derivative_sha256": self.model_row(target)["derivative_sha256"]})
            console_journal.append(str(self.j), pin, "model:vision-m1/" + SCOPE, omc.ROUTE, action, target, None, value)
            self.assertEqual(self.apply_journal(), ["REFUSED ocr_model_unauthorized"], action)
        self.assertEqual(self.review_lines(), [])

    def test_bad_checks_are_refused_whole(self):
        doc = self.prepared({self.id_a: ("MATCH", "ok"), self.id_b: ("DOUBT", "unsure")})
        for change in ({"model": None}, {"model": "bad model"}, {"scope": "AGE-0"}, {"schema": "x"}):
            (self.out / "checks.json").write_text(json.dumps({**doc, **change}))
            self.assertEqual(self.record("--apply")[0], 1, change)
        doc["pages"][0]["verdict"] = "PROBABLY"
        (self.out / "checks.json").write_text(json.dumps(doc))
        self.assertEqual(self.record("--apply")[0], 1)
        self.assertEqual(self.lines(), [])

    def model_row(self, ident):
        return next(r for r in self.model()["rows"] if r["id"] == ident)


if __name__ == "__main__":
    unittest.main()
