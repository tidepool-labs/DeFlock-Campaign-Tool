"""G64 acceptance: attended controlled records run = ONE report, ZERO notify calls, arrivals left pending.

Offline only: the repo's own fake Docker, fictional PDF bytes and loopback FakeTelegram (tests/records harness).
RED on PIN baecf100 (no --attended: usage 64). GREEN on scratch/fable/g64/g64_attended.diff.
Class G64Control is the negative control: the ordinary --scheduled path keeps its documented behaviour
(f74 witness: settled drop -> 2 reports / 2 notify calls), so the harness provably sees sends and drains.
"""
import json
import os
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from tests.records.test_arrival_runtime import ArrivalRuntime, harness, REF_A, REF_B  # noqa: E402
from campaign_tool.records import arrival  # noqa: E402

INV = "00000000000000000000000000abcdef"
SUPPRESSED = "NOTIFY_SUPPRESSED_ATTENDED"


class G64Base(ArrivalRuntime):
    def attended(self, *extra, env=None):
        return self.run_wrapper("--scheduled", "--attended", *extra, env={"INVOCATION_ID": INV, **(env or {})})

    def settled_drop(self, name="fictional-g64.pdf"):
        self.drop.mkdir(exist_ok=True)
        f = self.drop / name
        f.write_bytes(b"%PDF-1.4 fictional fixture only")
        os.utime(f, (time.time() - 60,) * 2)
        return f

    def receipt(self, run_id):
        return json.loads((self.target_dir / "attended" / f"{run_id}.json").read_text())

    def assert_one_quiet_run(self, rc, result, expect_rc=0):
        self.assertEqual(result.returncode, expect_rc, result.stderr)
        reports = self.reports()
        self.assertEqual(len(reports), 1, [r["run_id"] for r in reports])
        self.assertEqual(harness.FakeTelegram.calls, [], "attended run called the notify transport")
        [report] = reports
        notify = report["stages"][-1]
        self.assertEqual((notify["name"], notify["status"], notify["error_code"]), ("notify", "skipped", SUPPRESSED))
        self.assertFalse(report["notify_failed"])
        self.assertEqual(list((self.target_dir / "alerts").glob("notify-failed-*")), [])
        rec = self.receipt(report["run_id"])
        self.assertEqual((rec["schema"], rec["run_id"], rec["invocation_id"], rec["exit"]),
                         ("records-attended-run-v1", report["run_id"], INV, expect_rc))
        self.assertEqual((rec["notify"], rec["drain"]), ("suppressed", "suppressed"))
        self.assertNotIn("starting one arrival follow-up run", self.log())
        self.assertIn("attended: drain SUPPRESSED", self.log())
        return report, rec


class G64Attended(G64Base):
    def test_a_empty_arrivals_one_report_zero_notify(self):
        report, rec = self.assert_one_quiet_run(0, self.attended())
        self.assertFalse(rec["stamps_pending"])
        latest = json.loads((self.target_dir / "run-report.json").read_text())
        self.assertEqual(latest["run_id"], report["run_id"])
        print(f"G64 A reports=1 notify_calls=0 notify={SUPPRESSED} receipt_bound=yes")

    def test_b_settled_drop_is_not_scanned_and_survives_for_next_ordinary_run(self):
        f = self.settled_drop()
        report, rec = self.assert_one_quiet_run(0, self.attended())
        self.assertEqual(report["arrivals"], [])
        self.assertTrue(f.exists())
        self.assertEqual(arrival.pending(self.runtime), [])  # never stamped: the drop folder was not read
        self.assertFalse((self.runtime / "arrival").exists())
        # Restore proof: the next ORDINARY run (after the session) still picks the file up.
        after = self.run_wrapper("--scheduled")
        self.assertEqual(after.returncode, 0, after.stderr)
        arrivals = [r for r in self.reports() if r.get("trigger") == "arrival"]
        self.assertEqual([[a["source"] for a in r["arrivals"]] for r in arrivals], [["drop-folder"]])
        print("G64 B attended reports=1 notify_calls=0 drop_unscanned=yes; next ordinary run drained it")

    def test_c_pending_stamp_and_marker_are_left_pending(self):
        self.stamp("inbox-watch", REF_A)
        arrival.mark_pending(self.runtime)
        report, rec = self.assert_one_quiet_run(0, self.attended())
        self.assertEqual(report["arrivals"], [])
        self.assertEqual([s["ref"] for s in arrival.pending(self.runtime)], [REF_A])
        self.assertTrue((self.runtime / "arrival.pending").exists())
        self.assertEqual((rec["stamps_pending"], rec["pending_marker"]), (True, True))
        print("G64 C stamp+marker left pending; receipt stamps_pending=true pending_marker=true")

    def test_d_cut_point_arrival_and_missed_timer_slot_during_the_run(self):
        self.stage_spec("sync").update(sleep_seconds=3)
        self.write_fixture()
        out = {}
        t = threading.Thread(target=lambda: out.setdefault("r", self.attended()))
        t.start()
        try:
            self.assertTrue(self.wait_for(lambda: (self.target_dir / "run-records.log").exists()
                                          and "docker ready" in self.log()), "attended run never reached its stages")
            self.stamp("drop-folder", REF_B)
            self.assertEqual(self.run_wrapper("--arrival").returncode, 0)  # lock busy: queued, not run
            slot = self.run_wrapper("--scheduled")  # a timer slot firing mid-session is skipped
            self.assertEqual(slot.returncode, 73, slot.stderr)
        finally:
            t.join(180)
        report, rec = self.assert_one_quiet_run(0, out["r"])
        self.assertEqual([s["ref"] for s in arrival.pending(self.runtime)], [REF_B])
        self.assertTrue((self.runtime / "arrival.pending").exists())
        self.assertEqual((rec["stamps_pending"], rec["pending_marker"]), (True, True))
        self.assertEqual(len(list((self.target_dir / "alerts").glob("run-skipped-*.json"))), 1)
        print("G64 D mid-run arrival queued+left pending, timer slot exit 73, reports=1 notify_calls=0")

    def test_e_stage_failure_and_preflight_abort_stay_silent(self):
        self.stage_spec("extract").update(result={"status": "fail", "error_code": "EXTRACT_ERROR",
                                                  "counts": {"input": 1, "output": 0, "failed": 1, "skipped": 0}})
        self.write_fixture()
        self.assert_one_quiet_run(14, self.attended(), expect_rc=14)
        print("G64 E1 stage failure rc=14 notify_calls=0")

    def test_e2_preflight_abort_stays_silent(self):
        self.render(MIN_FREE_BYTES=str(1024 ** 5))
        self.assert_one_quiet_run(78, self.attended(), expect_rc=78)
        print("G64 E2 preflight abort rc=78 notify_calls=0")

    def test_f_refusals_touch_nothing(self):
        before = sorted(os.listdir(self.runtime))
        cases = [
            (("--attended",), {"INVOCATION_ID": INV}),                       # no --scheduled
            (("--scheduled", "--attended"), {}),                              # not under systemd
            (("--scheduled", "--attended"), {"INVOCATION_ID": "xyz"}),        # malformed id
            (("--scheduled", "--attended"), {"INVOCATION_ID": INV + "0"}),    # wrong length
            (("--scheduled", "--attended"), {"INVOCATION_ID": INV, "RECORDS_ARRIVAL_FOLLOWUP": "1"}),
        ]
        for args, env in cases:
            with self.subTest(args=args, env=sorted(env)):
                self.assertEqual(self.run_wrapper(*args, env=env).returncode, 64)
        bare = subprocess.run(["/bin/sh", str(self.script), "--arrival", "--attended"],
                              env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "INVOCATION_ID": INV},
                              capture_output=True, text=True, timeout=60)
        self.assertEqual(bare.returncode, 64)
        self.assertEqual(sorted(os.listdir(self.runtime)), before)
        self.assertEqual((self.reports(), harness.FakeTelegram.calls), ([], []))
        dry = self.run_wrapper("--scheduled", "--attended", "--dry-run")
        self.assertEqual(dry.returncode, 0, dry.stderr)
        self.assertIn("attended: notify helper never called", dry.stdout)
        self.assertEqual(sorted(os.listdir(self.runtime)), before)
        print("G64 F refusals=6 exit 64, dry-run writes nothing")

    def test_g_stop_mid_run_sends_nothing_and_never_drains(self):
        # `systemctl --user stop <unit>` = SIGTERM to the whole cgroup (KillMode=control-group); emulate with killpg.
        import signal
        self.stage_spec("sync").update(sleep_seconds=20)
        self.write_fixture()
        self.stamp("inbox-watch", REF_A)
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "RECORDS_NOTIFY_API_BASE": self.api,
               "ARRIVAL_QUIET_SECONDS": "0", "INVOCATION_ID": INV}
        proc = subprocess.Popen(["/bin/sh", str(self.script), "--target", "TEST", "--scheduled", "--attended"],
                                env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        self.addCleanup(lambda: proc.poll() is None and proc.kill())
        self.assertTrue(self.wait_for(lambda: (self.target_dir / "run-records.log").exists()
                                      and "docker ready" in self.log()), "attended run never reached its stages")
        os.killpg(proc.pid, signal.SIGTERM)
        proc.wait(timeout=60)
        time.sleep(1)
        self.assertEqual(harness.FakeTelegram.calls, [], "stop path called the notify transport")
        self.assertNotIn("starting one arrival follow-up run", self.log())
        self.assertEqual([s["ref"] for s in arrival.pending(self.runtime)], [REF_A])
        for report in self.reports():
            self.assertNotEqual(report["stages"][-1]["status"], "ok")
        print(f"G64 G stop mid-run: notify_calls=0 reports={len(self.reports())} stamp left pending")


class G64Control(G64Base):
    """Negative control: the ordinary scheduled path is unchanged (f74 witness numbers)."""

    def test_ordinary_scheduled_still_notifies_and_drains(self):
        self.settled_drop()
        result = self.run_wrapper("--scheduled")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((len(self.reports()), len(harness.FakeTelegram.calls)), (2, 2))
        self.assertIn("starting one arrival follow-up run", self.log())
        self.assertFalse((self.target_dir / "attended").exists())
        print("G64 CONTROL ordinary scheduled reports=2 notify_calls=2 (unchanged)")


if __name__ == "__main__":
    unittest.main(verbosity=2)
