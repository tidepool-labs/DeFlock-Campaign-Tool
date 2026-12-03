"""Stage 6 rehearsal driver: C1-C6 on a synthetic scan with the REAL local OCR tools, real save/extract code, no sends.

The real-run tests need tesseract + pdftoppm + pypdf (records-run CI installs them); without them they skip here, while
the driver itself never skips (C3: missing tools fail its first step).
"""
import contextlib
import hashlib
import io
import json
import re
import socket
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from campaign_tool.records import rehearsal_receipt, rehearse, run, run_orchestrator, run_stages
from campaign_tool.records import rehearse_ocr as driver
from campaign_tool.records.extract import ocr as page_ocr

needs_ocr = unittest.skipUnless(page_ocr.dependency_status().get("ready"),
                                "UNSUPPORTED_RUNTIME: tesseract/pdftoppm/pypdf not in this runtime")


def _tmp():
    return tempfile.TemporaryDirectory(dir=Path(tempfile.gettempdir()).resolve())


@needs_ocr
class RealRunTests(unittest.TestCase):
    """One real run through ``main`` with the no-network and no-notifier fences on."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = _tmp()
        cls.sandbox = Path(cls.tmp.name) / "real"
        out = io.StringIO()
        with contextlib.ExitStack() as stack, contextlib.redirect_stdout(out):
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

    def test_c1_steps_run_in_order_and_all_pass(self):
        """C1: ordered steps, exit 0, no manual step. Bug: a skipped, reordered or soft-passed step."""
        self.assertEqual((self.code, self.result["stages"], self.result["manual_steps"], self.result["codes"]),
                         (0, ["6"], [], []))
        self.assertEqual([(s["name"], s["code"]) for s in self.result["steps"]], [(n, "OK") for n in driver.STEP_NAMES])

    def test_c2_real_extract_stage_ran_ocr_and_bound_one_verified_page_receipt(self):
        """C2: the real stage ran once WITH --ocr in the sandbox and page 2 alone got a receipt whose text is the scan.
        Bug: a canned result, the stage-5 OCR wait passed off as OCR, or the native page counted as OCR."""
        calls = [call.args[0] for call in self.stage.call_args_list]
        self.assertEqual([(c[0], "--require-sandbox" in c, "--ocr" in c) for c in calls], [("extract", True, True)])
        bound = self.read("ocr-bound.json")
        self.assertEqual((bound["ocr_pages"], len(bound["receipt_ids"])), ([2], 1))
        methods = self.read("page-methods.json")
        self.assertTrue(methods["2"].startswith("local-ocr") and not methods["1"].startswith("local-ocr"))
        listing = self.read(f"project/processing-v1/runs/extract-{driver._RUN}.json")
        self.assertIn(bound["original_sha256"], [d["original_sha256"] for d in listing["documents"]
                                                 if d["outcome"] == "EXTRACTED"])

    def test_c4_builders_are_stdlib_only_and_nothing_is_sent(self):
        """C4: message and PDF come from the stdlib (plus the real pdftoppm), nothing from tests/; no send attempt."""
        imported = set(re.findall(r"^(?:from|import) (\w+)", Path(driver.__file__).read_text(encoding="utf-8"), re.M))
        self.assertEqual(imported - set(sys.stdlib_module_names), set())
        self.assertEqual(self.read("no-sends.json"), {"sent_attempts": 0})

    def test_c5_receipt_qualifies_and_is_found_by_name(self):
        """C5: driver, receipt and qualifier agree. Bug: outputs or step codes the receipt cannot verify."""
        stamp = datetime.now(timezone.utc)
        receipt = rehearsal_receipt.build("rehearse_ocr", self.result, self.sandbox, stamp, stamp, "a" * 40)
        self.assertEqual((receipt["qualified"], receipt["qualify_codes"], receipt["result"]), (True, [], "pass"))
        self.assertEqual(rehearsal_receipt.qualify(receipt, now=stamp, target_engine="a" * 40), (True, []))
        self.assertEqual([d.STAGES for d in rehearse.discover() if d is driver], [("6",)])

    def test_c6_partial_foreign_or_stage_5_receipt_does_not_qualify_as_stage_6(self):
        """C6: only this driver with all five steps is stage 6 evidence. Bug: the stage-5 receipt (scan WAITING for OCR)
        or a receipt without the CAS-bound page or native-page control is recorded as a stage-6 pass."""
        self.assertEqual(rehearsal_receipt._STAGE_REQUIRED["6"], ("rehearse_ocr", driver.STEP_NAMES))  # no drift
        stamp = datetime.now(timezone.utc)
        for label, module, missing in (("no bound page", "rehearse_ocr", "ocr_page_bound"),
                                       ("no native control", "rehearse_ocr", "native_page_not_counted_as_ocr"),
                                       ("stage 5 driver", "rehearse_extract", None),
                                       ("another driver", "rehearse_facts", None)):
            with self.subTest(label):
                result = dict(self.result, steps=[s for s in self.result["steps"] if s["name"] != missing])
                receipt = rehearsal_receipt.build(module, result, self.sandbox, stamp, stamp, "a" * 40)
                self.assertEqual((receipt["qualified"], receipt["qualify_codes"]), (False, [rehearsal_receipt.INCOMPLETE]))


class ControlTests(unittest.TestCase):
    def fresh(self, *patches):
        with _tmp() as parent, contextlib.ExitStack() as stack:
            sandbox = Path(parent) / "sandbox"
            sandbox.mkdir(mode=0o700)
            for patch in patches:
                stack.enter_context(patch)
            return driver.run(sandbox)

    def test_c3_missing_ocr_tools_fail_the_first_step_never_skip(self):
        """C3: no tools -> OCR_TOOLS_MISSING at tools_ready and nothing after it. Bug: a skip read as a pass."""
        result = self.fresh(mock.patch.object(run, "local_ocr_tools", return_value=(None, None)))
        self.assertEqual([(s["name"], s["code"], s["outputs"]) for s in result["steps"]],
                         [("tools_ready", "OCR_TOOLS_MISSING", [])])
        self.assertEqual(result["codes"], ["OCR_TOOLS_MISSING"])

    @needs_ocr
    def test_c3_unread_scan_text_fails_the_bound_step(self):
        """C3: tesseract must read the fictional words back. Bug: any receipt (even an empty one) passes."""
        result = self.fresh(mock.patch.object(driver, "SCANNED", "NOT THE RENDERED WORDS"),
                            mock.patch.object(driver, "_native_pdf", new=lambda text, size: real("REHEARSAL SCAN SIX", size)))
        self.assertEqual(result["steps"][-1]["name"], "ocr_page_bound")
        self.assertEqual(result["codes"], ["OCR_TEXT_NOT_READ"])

    def test_c3_unsafe_sandbox_is_refused(self):
        with _tmp() as parent:
            busy = Path(parent) / "busy"
            busy.mkdir(mode=0o700)
            (busy / "x").write_text("x", encoding="utf-8")
            with self.assertRaises(ValueError):
                driver.run(busy)


real = driver._native_pdf

if __name__ == "__main__":
    unittest.main()
