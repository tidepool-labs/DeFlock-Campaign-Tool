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
        # Stopping at Docker readiness can miss the orchestrator's interrupted-report path.
        # Wait for the actual fictional sync process, then signal wrapper and backstop.
        import signal
        active = self.tmp / "sync-active"
        stage = self.tmp / "active-sync.py"
        stage.write_text("import os, sys, time\nfrom pathlib import Path\n"
                         "p = Path(sys.argv[1])\nq = p.with_suffix('.tmp')\n"
                         "q.write_text(str(os.getppid()))\nq.replace(p)\ntime.sleep(20)\n")
        config_path = self.runtime / "targets" / "TEST.json"
        config = json.loads(config_path.read_text())
        config["stages"][0]["argv"] = [sys.executable, str(stage), str(active)]
        config_path.write_text(json.dumps(config))
        self.stamp("inbox-watch", REF_A)
        arrival.mark_pending(self.runtime)
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "RECORDS_NOTIFY_API_BASE": self.api,
               "ARRIVAL_QUIET_SECONDS": "0", "INVOCATION_ID": INV}
        proc = subprocess.Popen(["/bin/sh", str(self.script), "--target", "TEST", "--scheduled", "--attended"],
                                env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        try:
            self.assertTrue(self.wait_for(lambda: active.exists() or proc.poll() is not None),
                            "attended run never started fictional sync")
            self.assertTrue(active.exists(), self.log())
            backstop_group = os.getpgid(int(active.read_text()))
            os.killpg(proc.pid, signal.SIGTERM)
            os.killpg(backstop_group, signal.SIGTERM)
            self.assertNotEqual(proc.wait(timeout=30), 0)
            self.assertTrue(self.wait_for(lambda: not self.group_alive(backstop_group)),
                            "orchestrator still running after stop")
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=30)
        self.assert_no_attended_receipt_or_side_effects()
        self.assertEqual([self.stage(r, "sync")["error_code"] for r in self.reports()], [])
        self.assertFalse((self.target_dir / "run-report.json").exists())
        self.assertEqual([s["ref"] for s in arrival.pending(self.runtime)], [REF_A])
        self.assertTrue((self.runtime / "arrival.pending").exists())

    @staticmethod
    def group_alive(pgid):
        # The orphaned timeout can remain a zombie under CI's PID 1. Only a
        # running member can still publish; ps gives the whole group's states.
        states = subprocess.run(["ps", "-e", "-o", "pgid=,stat="], check=True,
                                capture_output=True, text=True).stdout.splitlines()
        return any(group == str(pgid) and not state.startswith("Z")
                   for group, state in (line.split() for line in states))

    def assert_no_attended_receipt_or_side_effects(self):
        self.assertEqual(harness.FakeTelegram.calls, [])
        self.assertEqual(list((self.target_dir / "attended").glob("*.json*")), [])
        self.assertNotIn("starting one arrival follow-up run", self.log())

    def test_h_blocked_receipt_destination_is_not_success(self):
        # A non-directory at the receipt destination breaks the write even as root.
        self.target_dir.mkdir(parents=True)
        blocked = self.target_dir / "attended"
        blocked.write_text("fictional obstruction")
        result = self.attended()
        self.assertEqual(result.returncode, 74, self.log())
        self.assertIn("attended: could not write receipt", self.log())
        self.assertEqual(blocked.read_text(), "fictional obstruction")
        self.assert_no_attended_receipt_or_side_effects()
        self.assert_no_published_report()

    def test_i_unreadable_arrival_state_is_not_empty_or_success(self):
        # A regular file where the arrival directory belongs makes has-work exit 2, not 1.
        state = self.runtime / "arrival"
        state.write_text("fictional invalid state")
        result = self.attended()
        self.assertEqual(result.returncode, 74, self.log())
        self.assertIn("attended: could not read arrival state", self.log())
        self.assertEqual(state.read_text(), "fictional invalid state")
        self.assert_no_attended_receipt_or_side_effects()
        self.assert_no_published_report()

    def assert_no_published_report(self):
        self.assertEqual(self.reports(), [])
        self.assertFalse((self.target_dir / "run-report.json").exists())

    def test_j_stop_during_finish_publishes_nothing(self):
        # Publishing before notify suppression leaves an unpaired report if finish is stopped.
        import signal
        active = self.tmp / "finish-active"
        shim = self.tmp / "host-python"
        shim.write_text('#!/bin/sh\n'
                        '[ "${4:-}" != notify-suppressed ] || {\n'
                        '  : > "$FINISH_ACTIVE"\n'
                        '  exec sleep 60\n'
                        '}\n'
                        'exec "$REAL_PYTHON" "$@"\n')
        shim.chmod(0o700)
        self.render(HOST_PYTHON=str(shim))
        self.stamp("inbox-watch", REF_A)
        arrival.mark_pending(self.runtime)
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "RECORDS_NOTIFY_API_BASE": self.api,
               "ARRIVAL_QUIET_SECONDS": "0", "INVOCATION_ID": INV,
               "FINISH_ACTIVE": str(active), "REAL_PYTHON": sys.executable}
        # Orchestrator and its stages have already exited at this cut. The
        # blocking shim execs sleep in the wrapper group: stop all live descendants.
        proc = subprocess.Popen(["/bin/sh", str(self.script), "--target", "TEST", "--scheduled", "--attended"],
                                env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        try:
            self.assertTrue(self.wait_for(lambda: active.exists() or proc.poll() is not None))
            self.assertTrue(active.exists(), self.log())
        finally:
            if self.group_alive(proc.pid):
                os.killpg(proc.pid, signal.SIGTERM)
            self.assertNotEqual(proc.wait(timeout=30), 0)
            self.assertTrue(self.wait_for(lambda: not self.group_alive(proc.pid)))
        self.assert_no_published_report()
        self.assert_no_attended_receipt_or_side_effects()
        self.assertEqual(len(list((self.target_dir / "work").glob("attended-run_*.json"))), 1)
        self.assertEqual([s["ref"] for s in arrival.pending(self.runtime)], [REF_A])
        self.assertTrue((self.runtime / "arrival.pending").exists())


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
