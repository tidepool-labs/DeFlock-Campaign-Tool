"""Stage 2 rehearsal driver: one real synthetic sync + delta run, then broken stand-in, stage and fence controls."""
import hashlib
import io
import itertools
import json
import smtplib
import tempfile
import unittest
import urllib.request
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from campaign_tool.records import e2e_proof, golive_record, rehearsal_receipt, rehearse, run_orchestrator, run_stages
from campaign_tool.records import rehearse_sync as driver

REAL_SYNC, REAL_ADAPTER = run_stages.HANDLERS["sync"], e2e_proof._adapter


def sync_returning(change):
    """A sync handler that runs the real stage, then lets ``change`` alter its result line (the believable bug)."""
    def handler(args):
        line, code = REAL_SYNC(args)
        return change(dict(line), args), code
    return handler


def fetch_with(extra):
    """The stand-in with ``extra`` run on a successful fetch."""
    return driver._FETCH.replace(b'mail = base / "project"', extra + b'\nmail = base / "project"')


class RehearseSyncTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.parent = Path(cls.enterClassContext(tempfile.TemporaryDirectory())).resolve()
        cls.count = itertools.count()
        cls.senders = [cls.enterClassContext(patch.object(module, name, side_effect=AssertionError(name)))
                       for module, name in ((run_orchestrator, "cmd_notify_fallback"), (run_orchestrator, "execute"),
                                            (smtplib, "SMTP"), (smtplib, "SMTP_SSL"), (urllib.request, "urlopen"))]
        cls.sandbox = cls.fresh()
        cls.result = driver.run(cls.sandbox)

    @classmethod
    def fresh(cls):
        path = cls.parent / ("sandbox%d" % next(cls.count))
        path.mkdir(mode=0o700)
        return path

    def failed(self, result):
        return result["codes"], result["steps"][-1]["name"]

    def test_seven_named_steps_pass_with_hashed_outputs(self):
        """Steps in order, all OK, hashes of the final bytes; bug: a step skipped or renamed, a stale hash."""
        self.assertEqual([s["name"] for s in self.result["steps"]], list(driver.STEP_NAMES))
        self.assertEqual((self.result["stages"], self.result["codes"], self.result["manual_steps"]), (["2"], [], []))
        self.assertEqual({s["code"] for s in self.result["steps"]}, {"OK"})
        outputs = [o for s in self.result["steps"] for o in s["outputs"]]
        self.assertGreaterEqual(len(outputs), 7)
        for output in outputs:
            self.assertEqual(hashlib.sha256((self.sandbox / output["path"]).read_bytes()).hexdigest(), output["sha256"])

    def test_the_fetched_export_is_the_mailbox_export_and_the_status_is_readable(self):
        mail, mailbox = self.sandbox / "project" / "mail-history", self.sandbox / "mailbox"
        names = sorted(p.name for p in (mailbox / "receipts").glob("*.json"))
        self.assertEqual(len(names), 1)
        self.assertEqual(sorted(p.name for p in (mail / "receipts").glob("*.json")), names)
        self.assertEqual((mail / "receipts" / names[0]).read_bytes(), (mailbox / "receipts" / names[0]).read_bytes())
        self.assertEqual(json.loads((mail / "SYNC-STATUS.json").read_text())["status"], "ok")  # restored after the control
        starts = [v for k, v in (json.loads(line) for line in (self.sandbox / driver.CHILD_LOG).read_text().splitlines())
                  if k == "start"]
        self.assertIn(["-B", str(self.sandbox / "sync" / "fetch.py")], starts)

    def test_a_stand_in_or_stage_bug_fails_its_named_step(self):
        """Each believable bug stops the driver at the step that should catch it, with that step's code."""
        always_ok = driver._FETCH.replace(b'if mode != "ok":\n    sys.exit(3)\n', b"")
        no_receipts = driver._FETCH.replace(b'shutil.copytree(base / "mailbox", mail, dirs_exist_ok=True)',
                                            b"mail.mkdir(parents=True, exist_ok=True)")
        offline = sync_returning(lambda line, args: dict(line, needs_g=[
            {"code": "SYNC_OFFLINE_SNAPSHOT", "severity": "info", "count": 1}]) if args.sync_script else line)
        miscount = sync_returning(lambda line, args: dict(line, counts=dict(line["counts"], output=2))
                                  if line["status"] == "ok" else line)
        hides_status = sync_returning(lambda line, args: dict(line, status="ok", error_code=None)
                                      if line.get("error_code") == "SYNC_STATUS_UNREADABLE" else line)
        empty_ok = sync_returning(lambda line, args: dict(line, status="ok", error_code=None)
                                  if line.get("error_code") == "SYNC_EXPORT_MISSING" else line)

        def blind_adoption(name, *args):
            status, code, detail = REAL_ADAPTER(name, *args)
            return (status, code, dict(detail, counts=dict(detail["counts"], output=0))) if name == "adoption" \
                else (status, code, detail)

        cases = (
            ("failed fetch reported as success", patch.object(driver, "_FETCH", always_ok),
             ["FAILED_FETCH_NOT_REFUSED"], "failed_fetch_is_not_ok"),
            ("empty export counted as a sync", patch.dict(run_stages.HANDLERS, sync=empty_ok),
             ["EMPTY_FETCH_NOT_REFUSED"], "empty_fetch_is_not_ok"),
            ("fetch writes no receipts", patch.object(driver, "_FETCH", no_receipts),
             ["SYNC_NOT_LIVE_OK"], "sync_fetches_receipts"),
            ("live fetch labelled offline", patch.dict(run_stages.HANDLERS, sync=offline),
             ["SYNC_NOT_LIVE_OK"], "sync_fetches_receipts"),
            ("receipts miscounted", patch.dict(run_stages.HANDLERS, sync=miscount),
             ["SYNC_COUNTS_UNEXPECTED"], "sync_fetches_receipts"),
            ("corrupt status hidden", patch.dict(run_stages.HANDLERS, sync=hides_status),
             ["UNREADABLE_STATUS_NOT_FLAGGED"], "unreadable_status_warns"),
            ("adoption does not save the fetched message", patch.object(e2e_proof, "_adapter", blind_adoption),
             ["ADOPTION_DID_NOT_SAVE_FETCH"], "adoption_saves_new_message"),
        )
        for label, change, codes, step in cases:
            with self.subTest(label), change:
                self.assertEqual(self.failed(driver.run(self.fresh())), (codes, step))

    def test_the_child_fence_catches_a_socket_or_an_outside_write(self):
        """The stand-in is an untrusted child: a socket use or a write outside the sandbox is never a pass."""
        outside = self.parent / "outside.txt"
        socket_use = fetch_with(b'import socket\nsocket.create_connection(("127.0.0.1", 9), timeout=1)')
        outside_write = fetch_with(b'open(%r, "w").write("x")' % str(outside).encode())
        for label, fetch, code in (("socket", socket_use, "SEND_ATTEMPTED"),
                                   ("outside write", outside_write, "CHILD_WROTE_OUTSIDE_SANDBOX")):
            with self.subTest(label), patch.object(driver, "_FETCH", fetch):
                result = driver.run(self.fresh())
            self.assertEqual(result["codes"], [code])
        self.assertFalse(outside.exists())
        self.assertEqual([m.call_count for m in self.senders], [0] * len(self.senders))

    def test_no_sends_requires_both_fetches_and_delta_to_be_audited(self):
        with patch.object(driver, "_children", return_value=[["start", ["-B", "-m", "campaign_tool.records", "adopt-mail"]]]):
            result = driver.run(self.fresh())
        self.assertEqual(self.failed(result), (["CHILD_NOT_AUDITED"], "no_sends"))

    def test_receipt_qualifies_and_the_driver_is_discovered_for_stage_2_only(self):
        self.assertEqual([d.__name__ for d in rehearse.discover() if "2" in d.STAGES], [driver.__name__])
        finished = datetime.now(timezone.utc)
        receipt = rehearsal_receipt.build("rehearse_sync", self.result, self.sandbox, finished - timedelta(seconds=9),
                                          finished, "a" * 40)
        self.assertEqual((receipt["qualified"], receipt["qualify_codes"]), (True, []))
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(rehearse.main(["--list", "--stage", "2"]), 0)
        self.assertEqual(out.getvalue().split(":")[0], "rehearse_sync 2")

    def test_partial_or_foreign_stage_2_receipt_cannot_become_passing_evidence(self):
        """Bug: a receipt missing a control or no_sends, or from another driver, is recorded as a stage-2 pass."""
        self.assertEqual(rehearsal_receipt._STAGE_REQUIRED["2"], ("rehearse_sync", driver.STEP_NAMES))  # no drift
        finished = datetime.now(timezone.utc)
        out = self.parent / ("receipts%d" % next(self.count))
        out.mkdir(mode=0o700)

        def evidence(module, result):
            receipt = rehearsal_receipt.build(module, result, self.sandbox, finished - timedelta(seconds=9), finished,
                                              "a" * 40)
            path = rehearsal_receipt.write(receipt, out)
            record = golive_record.from_rehearsal(path, "2", finished)
            path.unlink()
            return receipt, record

        receipt, record = evidence("rehearse_sync", self.result)
        self.assertEqual((receipt["qualified"], record["stage"], record["result"], record["codes"]), (True, "2", "pass", []))
        for label, module, result in (
                ("no_sends missing", "rehearse_sync", dict(self.result, steps=self.result["steps"][:-1])),
                ("a failure control missing", "rehearse_sync",
                 dict(self.result, steps=[s for s in self.result["steps"] if s["name"] != "empty_fetch_is_not_ok"])),
                ("another driver", "rehearse_adoption", self.result)):
            with self.subTest(label):
                receipt, record = evidence(module, result)
                self.assertEqual((receipt["result"], receipt["qualified"], receipt["qualify_codes"]),
                                 ("pass", False, [rehearsal_receipt.INCOMPLETE]))
                self.assertEqual((record["result"], record["codes"]), ("fail", [rehearsal_receipt.INCOMPLETE]))

    def test_main_exit_code_and_sandbox_refusal(self):
        """Exit 0 only when every step is OK; a used --sandbox is refused with exit 2."""
        for result, exit_code in ((self.result, 0), (dict(self.result, codes=["X"]), 1),
                                  (dict(self.result, manual_steps=["m"]), 1)):
            out = io.StringIO()
            with patch.object(driver, "run", return_value=result), redirect_stdout(out):
                self.assertEqual(driver.main(["--sandbox", str(self.parent / ("main%d" % next(self.count)))]), exit_code)
            self.assertEqual(json.loads(out.getvalue()), result)
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as refused:
            driver.main(["--sandbox", str(self.sandbox)])
        self.assertEqual(refused.exception.code, 2)


if __name__ == "__main__":
    unittest.main()
