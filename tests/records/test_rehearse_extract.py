"""Stage 5 rehearsal driver: contracts C1-C7 on synthetic mail, real save and extract code, no sends."""
import builtins
import contextlib
import hashlib
import io
import json
import os
import re
import socket
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from campaign_tool.records import native_extract, rehearsal_receipt, rehearse, run, run_orchestrator, run_stages
from campaign_tool.records import rehearse_extract as driver

needs_parsers = unittest.skipIf(native_extract.missing_parsers(), "UNSUPPORTED_RUNTIME: pypdf/openpyxl not in this interpreter")


def _tmp():
    return tempfile.TemporaryDirectory(dir=Path(tempfile.gettempdir()).resolve())


@contextlib.contextmanager
def _write_spy(sandbox, violations, writes):
    """Record every Python-level write; one outside ``sandbox`` is a violation (child processes are not seen)."""
    real_open, real_os_open, real_connect = open, os.open, sqlite3.connect

    def check(path, write):
        if write and not isinstance(path, int):
            resolved = os.path.realpath(path)
            (writes if Path(resolved).is_relative_to(sandbox) or resolved == os.devnull else violations).append(resolved)

    def file_open(file, mode="r", *args, **kwargs):
        check(file, any(flag in mode for flag in "wax+"))
        return real_open(file, mode, *args, **kwargs)

    def fd_open(path, flags, *args, **kwargs):
        check(path, bool(flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND)))
        return real_os_open(path, flags, *args, **kwargs)

    def connect(database, *args, **kwargs):
        text = str(database)
        check(text.removeprefix("file:").split("?")[0], text != ":memory:" and "mode=ro" not in text)
        return real_connect(database, *args, **kwargs)

    with contextlib.ExitStack() as stack:
        for owner, name, spy in ((builtins, "open", file_open), (io, "open", file_open), (os, "open", fd_open),
                                 (sqlite3, "connect", connect)):
            stack.enter_context(mock.patch.object(owner, name, spy))
        yield


@needs_parsers
class RealRunTests(unittest.TestCase):
    """One real run through ``main`` with the write spy and the no-network, no-notifier fences on."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = _tmp()
        cls.sandbox = Path(cls.tmp.name) / "real"
        cls.violations, cls.writes, out = [], [], io.StringIO()
        with contextlib.ExitStack() as stack, contextlib.redirect_stdout(out):
            stack.enter_context(_write_spy(cls.sandbox, cls.violations, cls.writes))
            for owner, name in ((socket, "socket"), (run_orchestrator, "cmd_notify_fallback")):
                stack.enter_context(mock.patch.object(owner, name, side_effect=AssertionError(name + " forbidden")))
            cls.stage = stack.enter_context(mock.patch.object(run_stages, "main", wraps=run_stages.main))
            cls.code = driver.main(["--sandbox", str(cls.sandbox)])
        cls.result = json.loads(out.getvalue())

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def read(self, relative):
        return json.loads((self.sandbox / relative).read_bytes())

    def outputs(self, step):
        return [o["path"] for s in self.result["steps"] if s["name"] == step for o in s["outputs"]]

    def test_c1_steps_run_in_order_and_all_pass(self):
        """C1: ordered steps, exit 0, no manual step. Bug: a skipped, reordered or soft-passed step."""
        self.assertEqual((self.code, self.result["stages"], self.result["manual_steps"], self.result["codes"]), (0, ["5"], [], []))
        self.assertEqual([(s["name"], s["code"]) for s in self.result["steps"]], [(n, "OK") for n in driver.STEP_NAMES])

    def test_c2_real_extract_stage_read_the_pdf_text_layer(self):
        """C2: the real stage ran twice without OCR and the PDF yielded a unit and text. Bug: a canned result."""
        calls = [call.args[0] for call in self.stage.call_args_list]
        self.assertEqual([(c[0], "--require-sandbox" in c, "--ocr" in c) for c in calls], [("extract", True, False)] * 2)
        text, = [p for p in self.outputs("extract_text") if p.endswith("derived/text.txt")]
        self.assertIn(driver.PHRASE, (self.sandbox / text).read_text(encoding="utf-8"))
        first = self.read("stage-result-1.json")
        self.assertEqual(([row["code"] for row in first["outcomes"]], first["new_data"]["extracted_units"] >= 1), (["EXTRACTED"], True))

    def test_c3_png_waits_for_ocr_and_is_never_counted_extracted(self):
        """C3: the image stays AWAITING_OCR and OCR never runs. Bug: the scan counted extracted or OCR started."""
        second, png = self.read("stage-result-2.json"), hashlib.sha256(driver._png()).hexdigest()
        self.assertEqual((second["outcomes"], second["counts"]["output"]),
                         ([{"code": "EXTRACTED", "count": 1}, {"code": "AWAITING_OCR", "count": 1}], 1))  # cover note only
        held, = [p for p in self.outputs("ocr_wait_is_explicit") if "extract-failures-" in p]
        self.assertEqual([(d["original_sha256"], d["outcome"]) for d in self.read(held)["documents"]], [(png, "AWAITING_OCR")])
        records = (self.sandbox / "project/processing-v1/extract").glob("*/extraction.json")
        self.assertNotIn(png, [json.loads(r.read_bytes()).get("original_sha256") for r in records])

    def test_c4_builders_are_stdlib_only(self):
        """C4: message, PDF and PNG come from the stdlib, nothing from tests/. Bug: importing a test fixture."""
        imported = set(re.findall(r"^(?:from|import) (\w+)", Path(driver.__file__).read_text(encoding="utf-8"), re.M))
        self.assertEqual(imported - set(sys.stdlib_module_names), set())  # relative imports stay inside campaign_tool

    def test_c5_outputs_name_the_original_the_text_and_the_stage_result(self):
        """C5: saved original, text and stage result are listed with their SHA-256. Bug: an original or text not listed."""
        saved = [o["sha256"] for s in self.result["steps"][:1] for o in s["outputs"] if o["path"].endswith("-response.pdf")]
        self.assertEqual(saved, [hashlib.sha256(driver._pdf()).hexdigest()])
        self.assertEqual([p.rsplit("/", 1)[-1] for p in self.outputs("extract_text")],
                         ["stage-result-1.json", "extract-run_20260302T100000Z_aaaaaaaa.json", "text.txt"])

    def test_c6_writes_stay_in_the_sandbox_and_nothing_is_sent(self):
        """C6: no write outside the sandbox; no connect, mail or notifier (the fences raise). Bug: a stray cache or send."""
        self.assertEqual((self.violations, self.read("no-sends.json")), ([], {"ocr_attempts": 0, "sent_attempts": 0}))
        self.assertGreater(len(self.writes), 20)
        probe, outside = [], self.sandbox.parent / "outside.txt"  # the spy is alive: an outside write is recorded
        with _write_spy(self.sandbox, probe, []):
            outside.write_text("x", encoding="utf-8")
        self.assertEqual(probe, [str(outside)])

    def test_c7_receipt_qualifies_for_the_real_run(self):
        """C7: driver, receipt and qualifier agree. Bug: outputs or step codes the receipt cannot verify."""
        stamp = datetime.now(timezone.utc)
        receipt = rehearsal_receipt.build("rehearse_extract", self.result, self.sandbox, stamp, stamp, "a" * 40)
        self.assertEqual((receipt["qualified"], receipt["qualify_codes"], receipt["result"]), (True, [], "pass"))
        self.assertEqual(rehearsal_receipt.qualify(receipt, now=stamp, target_engine="a" * 40), (True, []))
        self.assertEqual([d.STAGES for d in rehearse.discover() if d is driver], [("5",)])  # found by name

    def test_c8_partial_or_foreign_stage_5_receipt_does_not_qualify(self):
        """C8: only this driver with all four steps is stage 5 evidence. Bug: the fact-sheet driver (which also saves mail
        and extracts text) or a receipt without the OCR-wait / no-send controls is recorded as a stage-5 pass."""
        self.assertEqual(rehearsal_receipt._STAGE_REQUIRED["5"], ("rehearse_extract", driver.STEP_NAMES))  # no drift
        stamp = datetime.now(timezone.utc)
        no_ocr_wait = dict(self.result, steps=[s for s in self.result["steps"] if s["name"] != "ocr_wait_is_explicit"])
        no_sends = dict(self.result, steps=[s for s in self.result["steps"] if s["name"] != "no_sends"])
        for label, module, result in (("OCR-wait step missing", "rehearse_extract", no_ocr_wait),
                                      ("no_sends step missing", "rehearse_extract", no_sends),
                                      ("another driver", "rehearse_facts", self.result)):
            with self.subTest(label):
                receipt = rehearsal_receipt.build(module, result, self.sandbox, stamp, stamp, "a" * 40)
                self.assertEqual((receipt["result"], receipt["qualified"], receipt["qualify_codes"]),
                                 ("pass", False, [rehearsal_receipt.INCOMPLETE]))
                self.assertEqual(rehearsal_receipt.qualify(receipt, now=stamp), (False, [rehearsal_receipt.INCOMPLETE]))


class ControlTests(unittest.TestCase):
    """Each control breaks one precondition; the real code runs and a named code fails that step."""

    def fresh(self, *patches):
        with _tmp() as parent, contextlib.ExitStack() as stack:
            sandbox = Path(parent) / "sandbox"
            sandbox.mkdir(mode=0o700)
            for patch in patches:
                stack.enter_context(patch)
            return driver.run(sandbox)

    def assertStopsAt(self, result, failed, code):
        """The failing step is last with the named code and no outputs; every earlier step is OK."""
        names = driver.STEP_NAMES[:driver.STEP_NAMES.index(failed)]
        self.assertEqual([(s["name"], s["code"]) for s in result["steps"]], [(n, "OK") for n in names] + [(failed, code)])
        self.assertEqual((result["steps"][-1]["outputs"], result["codes"], result["manual_steps"]), ([], [code], []))

    def test_c2_missing_parser_is_a_failed_step_not_a_skip(self):
        """C2: a missing parser fails extract_text as PARSER_MISSING. Bug: the stage runs anyway, or the step is skipped."""
        with mock.patch.object(run_stages, "main", side_effect=AssertionError("stage must not run")) as stage:
            actual = self.fresh(mock.patch.object(native_extract, "missing_parsers", return_value=["pypdf"]))
        stage.assert_not_called()
        self.assertStopsAt(actual, "extract_text", "PARSER_MISSING")

    @needs_parsers
    def test_c1_to_c6_each_broken_precondition_fails_its_named_step(self):
        """C1-C3, C6: SAVE_MAIL_FAILED (attachment lost), PDF_NOT_EXTRACTED (unreadable PDF), EXTRACT_UNFINISHED (a wait in
        the text step), OCR_WAIT_NOT_EXPLICIT (scan extracted), OCR_ATTEMPTED, SEND_ATTEMPTED. Bug: a step that passes anyway."""
        ingest, stage = run.Pipeline.ingest_inbox, run_stages.main

        def lose_attachment(pipeline, inbox):
            report = ingest(pipeline, inbox)
            for saved in Path(pipeline.root.path).glob("mail/*/*-response.pdf"):
                saved.write_bytes(b"truncated")
            return report

        def second_run_does(action):
            calls = []

            def staged(argv):
                calls.append(argv)
                if len(calls) == 2:
                    with contextlib.suppress(OSError):
                        action()
                return stage(argv)
            return mock.patch.object(run_stages, "main", staged)
        connect = lambda: socket.create_connection(("192.0.2.1", 9), timeout=0.1)  # noqa: E731
        tool = lambda name: lambda: subprocess.run(["/nonexistent/" + name], check=False)  # noqa: E731
        for failed, code, patches in (
                ("save_mail", "SAVE_MAIL_FAILED", [mock.patch.object(run.Pipeline, "ingest_inbox", lose_attachment)]),
                ("extract_text", "PDF_NOT_EXTRACTED", [mock.patch.object(driver, "_pdf", return_value=b"%PDF-1.4\nnot a pdf\n")]),
                ("extract_text", "EXTRACT_UNFINISHED", [mock.patch.object(driver, "_pdf", driver._png),
                                                        mock.patch.object(driver, "PDF_NAME", "response.png")]),
                ("ocr_wait_is_explicit", "OCR_WAIT_NOT_EXPLICIT", [mock.patch.object(driver, "_png", driver._pdf)]),
                ("ocr_wait_is_explicit", "OCR_ATTEMPTED", [second_run_does(tool("tesseract"))]),
                ("no_sends", "SEND_ATTEMPTED", [second_run_does(connect)]),
                ("no_sends", "SEND_ATTEMPTED", [second_run_does(tool("sendmail"))])):
            with self.subTest(code=code):
                self.assertStopsAt(self.fresh(*patches), failed, code)

    def test_c1_run_and_main_refuse_an_unsafe_sandbox_and_exit_by_step_codes(self):
        """C1: a used or non-private sandbox exits 2 untouched; exit 0 only with every step OK. Bug: exit 0 on failure."""
        with _tmp() as parent:
            used = Path(parent) / "used"
            used.mkdir(mode=0o755)
            (used / "keep.txt").write_text("keep")
            for argv in (["--sandbox", str(used)], []):
                with self.subTest(argv), contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as caught:
                    driver.main(argv)
                self.assertEqual(caught.exception.code, 2)
            self.assertEqual([p.name for p in used.iterdir()], ["keep.txt"])
            for outcome in ({"steps": [{"code": "PARSER_MISSING"}], "manual_steps": []}, {"steps": [{"code": "OK"}], "manual_steps": ["x"]}):
                with self.subTest(outcome), contextlib.redirect_stdout(io.StringIO()), mock.patch.object(driver, "run", return_value=outcome):
                    self.assertEqual(driver.main(["--sandbox", str(Path(parent) / "new")]), 1)
