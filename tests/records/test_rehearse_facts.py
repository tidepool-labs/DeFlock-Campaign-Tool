"""Stage 9 rehearsal driver: one real synthetic replay, then broken-file and broken-writer controls (nothing sends)."""
import copy
import hashlib
import io
import itertools
import json
import shutil
import smtplib
import stat
import tempfile
import unittest
import urllib.request
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from campaign_tool.records import e2e_proof, native_extract, rehearsal_receipt, rehearse, run_orchestrator, run_stages
from campaign_tool.records import rehearse_facts as driver
from campaign_tool.records.outcomes import factsheets

RIDGE, CREEK = "ca-ridge-pd", "ca-creek-pd"
CHECKS = ("write_factsheets", "statements_quote_source", "silent_fields_not_found")


def sheet(document, agency):
    return next(a for a in document["agencies"] if a["agency_id"] == agency)


def field(document, agency, name):
    return sheet(document, agency)["fields"][name]


def first_statement(document, agency, name):
    return field(document, agency, name)["statements"][0]


def borrow(document):  # the other agency's sentence copied in as if Creek had stated it
    values = field(document, CREEK, "retention")
    values["statements"] = [copy.deepcopy(first_statement(document, RIDGE, "retention"))]
    values["status"] = driver.STATED


def invent(document):  # a NOT FOUND field turned into a statement citing the agency's own document
    own = first_statement(document, CREEK, "camera_count")
    field(document, CREEK, "audits").update(status=driver.STATED, statements=[dict(own, quote="Audits happen yearly.")])


def swap_documents(document):
    a, b = sheet(document, RIDGE), sheet(document, CREEK)
    a["document_sha256s"], b["document_sha256s"] = b["document_sha256s"], a["document_sha256s"]


def cite(**fields):
    return lambda d: first_statement(d, RIDGE, "retention")["citation"].update(fields)


def shift_lines(by):  # the right page, the wrong (or a non-existent) line
    def edit(document):
        citation = first_statement(document, RIDGE, "retention")["citation"]
        citation.update(line_start=citation["line_start"] + by, line_end=citation["line_end"] + by)
    return edit


def duplicate(document):  # a second Creek sheet with an invented statement, placed before the valid one
    fake = copy.deepcopy(sheet(document, CREEK))
    fake["fields"]["camera_count"]["statements"][0]["quote"] = "The department operates 40 ALPR cameras."
    document["agencies"].insert(0, fake)


def other_unit(document):  # own document digest, but the text unit of the other agency's document
    other = first_statement(document, CREEK, "camera_count")["citation"]
    cite(**{k: other[k] for k in ("unit_id", "text_sha256", "payload_sha256")})(document)


FILE_BREAKS = (  # (code, the believable bug, edit of the parsed agency-factsheets.json)
    ("FACTSHEETS_INVALID", "wrong schema", lambda d: d.update(schema="x")),
    ("FACTSHEETS_INVALID", "stale run id", lambda d: d.update(run_id="run_x")),
    ("FACTSHEETS_INVALID", "marked accepted", lambda d: d.update(semantic_acceptance=True)),
    ("FACTSHEETS_INVALID", "marked publishable", lambda d: d.update(publication_ready=True)),
    ("FACTSHEETS_INVALID", "not review-required", lambda d: d.update(review_required=False)),
    ("FACTSHEET_AGENCY_MISSING", "one agency dropped", lambda d: d.update(agencies=[sheet(d, RIDGE)])),
    ("FACTSHEET_NOT_FROM_DOCUMENT", "sheets built from each other's documents", swap_documents),
    ("FACT_STATEMENT_MISSING", "a stated fact dropped", lambda d: field(d, RIDGE, "retention").update(statements=[])),
    ("FACT_STATEMENT_MISSING", "a stated fact marked NOT FOUND", lambda d: field(d, RIDGE, "retention").update(status="NOT FOUND")),
    ("FACT_QUOTE_NOT_SOURCE", "a paraphrase instead of the source sentence",
     lambda d: first_statement(d, RIDGE, "retention").update(quote="Plate reads are kept for a month.")),
    ("FACT_CITES_OTHER_DOCUMENT", "cites the other agency's document",
     lambda d: cite(document_sha256=sheet(d, CREEK)["document_sha256s"][0])(d)),
    ("FACT_PAGE_MISMATCH", "wrong page", cite(page=2)),
    ("FACT_PAGE_MISMATCH", "no line range", cite(line_start=None)),
    ("FACT_LINES_NOT_SOURCE", "right page, cited line holds another sentence", shift_lines(1)),
    ("FACT_LINES_NOT_SOURCE", "right page, cited line past the end of the page", shift_lines(50)),
    ("FACT_LINES_NOT_SOURCE", "own document digest, other document's text unit", other_unit),
    ("FACT_LINES_NOT_SOURCE", "no text unit cited", cite(unit_id=None)),
    ("FACTSHEET_DUPLICATE_AGENCY", "duplicate sheet with an invented statement before the valid one", duplicate),
    ("FACT_INVENTED", "borrowed from the other agency", borrow),
    ("FACT_INVENTED", "a field the document never mentions", invent),
)


class RehearseFactsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if native_extract.missing_parsers():
            raise unittest.SkipTest("UNSUPPORTED_RUNTIME: pypdf/openpyxl missing")
        cls.parent = Path(cls.enterClassContext(tempfile.TemporaryDirectory())).resolve()
        cls.count = itertools.count()
        cls.senders = [cls.enterClassContext(patch.object(module, name, side_effect=AssertionError(name)))
                       for module, name in ((run_orchestrator, "cmd_notify_fallback"), (run_orchestrator, "execute"),
                                            (smtplib, "SMTP"), (smtplib, "SMTP_SSL"), (urllib.request, "urlopen"))]
        cls.sandbox = cls.fresh()
        cls.result = driver.run(cls.sandbox)
        cls.report = json.loads((cls.sandbox / "proof/facts/proof-report.json").read_text())

    @classmethod
    def fresh(cls):
        path = cls.parent / ("sandbox%d" % next(cls.count))
        path.mkdir(mode=0o700)
        return path

    def verdict(self, steps, edit=None, report=None):
        """The code of the first failing step among ``steps`` on a copy of the happy sandbox (after ``edit``), else OK."""
        root = self.parent / ("copy%d" % next(self.count))
        shutil.copytree(self.sandbox, root)
        ctx = driver._context(root, report or self.report)
        if edit:
            path = ctx["directory"] / "agency-factsheets.json"
            document = json.loads(path.read_text())
            edit(document)
            path.write_text(json.dumps(document))
        for name in steps:
            try:
                dict(driver._STEPS)[name](ctx)
            except driver._Refused as refused:
                return refused.args[0]
        return "OK"

    def test_six_named_steps_pass_with_hashed_outputs(self):
        """Steps in order, all OK, hashes of the final bytes; bug: a step skipped or renamed, a stale hash."""
        self.assertEqual([s["name"] for s in self.result["steps"]], list(driver.STEP_NAMES))
        self.assertEqual((self.result["stages"], self.result["codes"], self.result["manual_steps"]), (["9"], [], []))
        self.assertEqual({s["code"] for s in self.result["steps"]}, {"OK"})
        self.assertEqual(stat.S_IMODE((self.sandbox / run_stages.SANDBOX_MARKER).stat().st_mode), 0o600)
        outputs = [o for s in self.result["steps"] for o in s["outputs"]]
        self.assertGreaterEqual(len(outputs), 7)
        for output in outputs:
            self.assertEqual(hashlib.sha256((self.sandbox / output["path"]).read_bytes()).hexdigest(), output["sha256"])

    def test_the_real_writer_quotes_sources_and_leaves_silent_fields_not_found(self):
        """What the real outputs stage wrote, read back from the file: exact quotes, own document, page 1, NOT FOUND."""
        directory = driver._context(self.sandbox, self.report)["directory"]
        document = json.loads((directory / "agency-factsheets.json").read_text())
        self.assertEqual(first_statement(document, RIDGE, "retention")["quote"],
                         "Retention: plate reads are deleted after 30 days.")
        self.assertEqual(first_statement(document, CREEK, "camera_count")["quote"], "The department operates 4 ALPR cameras.")
        self.assertEqual(field(document, CREEK, "retention"), {"status": "NOT FOUND", "statements": []})
        self.assertEqual(field(document, RIDGE, "camera_count"), {"status": "NOT FOUND", "statements": []})
        stated = {(a["agency_id"], k) for a in document["agencies"] for k, v in a["fields"].items() if v["statements"]}
        self.assertEqual(stated, {(RIDGE, "retention"), (RIDGE, "outside_sharing"), (CREEK, "camera_count")})
        self.assertEqual(set(factsheets.FIELDS), set(sheet(document, RIDGE)["fields"]))

    def test_broken_file_fails_its_named_step(self):
        """Each broken fact sheet gets its own code; bug: any of these passing as OK."""
        self.assertEqual(self.verdict(CHECKS), "OK")
        for code, bug, edit in FILE_BREAKS:
            with self.subTest(code=code, bug=bug):
                self.assertEqual(self.verdict(CHECKS, edit), code)

    def test_a_writer_that_borrows_or_drops_facts_fails_the_real_run(self):
        """Through the real replay: a collector that copies one agency's sentence into the other, or loses a statement."""
        original = factsheets.collect

        def borrowing(*args, **kwargs):
            report = original(*args, **kwargs)
            borrow(report)
            return report

        def dropping(*args, **kwargs):
            report = original(*args, **kwargs)
            field(report, RIDGE, "outside_sharing").update(status="NOT FOUND", statements=[])
            return report

        def edited(edit):
            def collect(*args, **kwargs):
                report = original(*args, **kwargs)
                edit(report)
                return report
            return collect

        for collect, code, step in ((borrowing, "FACT_INVENTED", "silent_fields_not_found"),
                                    (dropping, "FACT_STATEMENT_MISSING", "statements_quote_source"),
                                    (edited(duplicate), "FACTSHEET_DUPLICATE_AGENCY", "write_factsheets"),
                                    (edited(shift_lines(1)), "FACT_LINES_NOT_SOURCE", "statements_quote_source"),
                                    (edited(shift_lines(50)), "FACT_LINES_NOT_SOURCE", "statements_quote_source")):
            with self.subTest(code=code), patch.object(factsheets, "collect", collect):
                result = driver.run(self.fresh())
            self.assertEqual((result["codes"], result["steps"][-1]["name"]), ([code], step))

    def test_failed_replay_or_outputs_stops_with_a_named_code(self):
        """A failed replay or outputs stage is never a pass."""
        with patch.object(e2e_proof, "replay", side_effect=[e2e_proof.ProofError("ARRIVAL_NOT_SEEN")]):
            result = driver.run(self.fresh())
        self.assertEqual((result["codes"], [s["name"] for s in result["steps"]]), (["SAVE_MAIL_FAILED"], ["save_mail"]))
        stages = [dict(s, status="failed") if s["stage"] == "outputs" else s for s in self.report["stages"]]
        self.assertEqual(self.verdict(("write_factsheets",), report=dict(self.report, stages=stages)), "OUTPUTS_NOT_OK")

    def test_send_or_outbox_fails_no_sends(self):
        """No send or publish flag and no outbox file; bug: a replay that sent mail reported as a pass."""
        self.assertEqual(self.verdict(("no_sends",)), "OK")
        for label, report in (("sent", dict(self.report, sent=True)), ("published", dict(self.report, published=True))):
            with self.subTest(label):
                self.assertEqual(self.verdict(("no_sends",), report=report), "SEND_OR_PUBLISH_DETECTED")
        root = self.parent / ("copy%d" % next(self.count))
        shutil.copytree(self.sandbox, root)
        ctx = driver._context(root, self.report)
        (ctx["project"] / "outbox").mkdir(exist_ok=True)
        (ctx["project"] / "outbox" / "x.eml").write_text("x")
        with self.assertRaises(driver._Refused) as refused:
            driver._no_sends(ctx)
        self.assertEqual(refused.exception.args[0], "SEND_OR_PUBLISH_DETECTED")
        self.assertEqual([m.call_count for m in self.senders], [0] * len(self.senders))

    def test_receipt_qualifies_and_the_driver_is_discovered_for_stage_9_only(self):
        """Stage 9 resolves to this driver alone and its receipt qualifies; bug: a driver `rehearse` cannot reach."""
        self.assertEqual([d.__name__ for d in rehearse.discover() if "9" in d.STAGES], [driver.__name__])
        finished = datetime.now(timezone.utc)
        receipt = rehearsal_receipt.build("rehearse_facts", self.result, self.sandbox, finished - timedelta(seconds=9),
                                          finished, "a" * 40)
        self.assertEqual((receipt["qualified"], receipt["qualify_codes"]), (True, []))

    def test_partial_or_foreign_stage_9_receipt_does_not_qualify(self):
        """Bug: a receipt with only the replay steps, or from another module, qualifies as stage 9 evidence."""
        self.assertEqual(rehearsal_receipt._STAGE_REQUIRED["9"], ("rehearse_facts", driver.STEP_NAMES))  # no drift
        finished = datetime.now(timezone.utc)

        def build(module, result):
            return rehearsal_receipt.build(module, result, self.sandbox, finished - timedelta(seconds=9), finished, "a" * 40)

        replay_only = dict(self.result, steps=self.result["steps"][:3])
        no_not_found = dict(self.result, steps=[s for s in self.result["steps"] if s["name"] != "silent_fields_not_found"])
        for label, module, result in (("replay steps only", "rehearse_facts", replay_only),
                                      ("NOT FOUND step missing", "rehearse_facts", no_not_found),
                                      ("another module", "rehearse_comparison", self.result)):
            with self.subTest(label):
                receipt = build(module, result)
                self.assertEqual((receipt["result"], receipt["qualified"], receipt["qualify_codes"]),
                                 ("pass", False, [rehearsal_receipt.INCOMPLETE]))
                self.assertEqual(rehearsal_receipt.qualify(receipt, now=finished), (False, [rehearsal_receipt.INCOMPLETE]))

    def test_main_exit_code_and_sandbox_refusal(self):
        """Exit 0 only when every step is OK; a used --sandbox is refused with exit 2."""
        failed = dict(self.result, steps=[dict(self.result["steps"][0], code="X")])
        for result, exit_code in ((self.result, 0), (failed, 1), (dict(self.result, manual_steps=["m"]), 1)):
            out = io.StringIO()
            with patch.object(driver, "run", return_value=result), redirect_stdout(out):
                self.assertEqual(driver.main(["--sandbox", str(self.parent / ("main%d" % next(self.count)))]), exit_code)
            self.assertEqual(json.loads(out.getvalue()), result)
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as refused:
            driver.main(["--sandbox", str(self.sandbox)])
        self.assertEqual(refused.exception.code, 2)


class ListedTests(unittest.TestCase):
    def test_rehearse_list_names_stage_9(self):
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(rehearse.main(["--list", "--stage", "9"]), 0)
        self.assertEqual(out.getvalue().split(":")[0], "rehearse_facts 9")


if __name__ == "__main__":
    unittest.main()
