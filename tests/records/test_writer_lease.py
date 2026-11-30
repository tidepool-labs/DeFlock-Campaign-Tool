"""records writer-lease: worker-side shared lease, exclusive backup window and one end-of-window wake (WP-19-1 s4)."""
import io
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

from campaign_tool.records import arrival, cli
from campaign_tool.records import writer_lease as wl

ROOT = Path(__file__).resolve().parents[2]
HOLD = ("import fcntl, os, sys, time\n"
        "fd = os.open(sys.argv[1], os.O_RDONLY)\n"
        "fcntl.flock(fd, fcntl.LOCK_SH if sys.argv[2] == 'sh' else fcntl.LOCK_EX)\n"
        "open(sys.argv[3], 'w').close()\n"
        "time.sleep(30)\n")


class WriterLease(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.lease = self.root / "writer.lease"
        self.lease.write_bytes(b"")
        self.runtime = self.root / "runtime"
        (self.runtime / "arrival").mkdir(parents=True, mode=0o700)

    def holder(self, mode):
        ready = self.root / f"ready-{mode}-{time.monotonic_ns()}"
        proc = subprocess.Popen([sys.executable, "-c", HOLD, str(self.lease), mode, str(ready)])
        self.addCleanup(lambda: (proc.poll() is None and proc.kill(), proc.wait()))
        for _ in range(500):
            if ready.exists():
                return proc
            time.sleep(0.01)
        self.fail("holder did not start")

    def cli(self, *argv, env=None):
        err = io.StringIO()
        with mock.patch.object(sys, "argv", ["records", *argv]), mock.patch.dict(os.environ, env or {}), \
                redirect_stderr(err):
            try:
                code = cli.main()
            except SystemExit as stop:
                code = stop.code
        return code, err.getvalue()

    def test_unset_takes_nothing(self):
        self.assertIsNone(wl.worker_admission({}))
        self.holder("ex")
        self.assertIsNone(wl.worker_admission({}))  # opt-in: no env, no lease, no refusal

    def test_writers_share_and_window_refuses_active_writer(self):
        self.holder("sh")
        os.close(wl.hold_shared(str(self.lease)))  # two writers coexist
        marker = self.root / "ran"
        with self.assertRaises(wl.LeaseError) as caught:
            wl.window(str(self.lease), ["touch", str(marker)], str(self.runtime))
        self.assertEqual(caught.exception.code, wl.HELD)
        self.assertFalse(marker.exists())  # the backup command never ran
        with redirect_stderr(io.StringIO()):
            self.assertEqual(wl.main(["window", "--lease", str(self.lease), "--", "touch", str(marker)]),
                             wl.EXIT_HELD)
        self.assertFalse(marker.exists())

    def test_late_writer_refused_during_window_and_admitted_after(self):
        self.holder("ex")
        with self.assertRaises(wl.LeaseError) as caught:
            wl.worker_admission({wl.ENV: str(self.lease)})
        self.assertEqual(caught.exception.code, wl.HELD)
        code, err = self.cli("quiescence-audit", "--help", env={wl.ENV: str(self.lease)})
        self.assertEqual((code, err.strip()), (wl.EXIT_HELD, "records quiescence-audit: WRITER_LEASE_HELD"))

    def test_cli_admits_when_free_and_ignores_when_unset(self):
        self.assertEqual(self.cli("quiescence-audit", "--help", env={wl.ENV: str(self.lease)})[0], 0)
        os.environ.pop(wl.ENV, None)
        self.assertEqual(self.cli("quiescence-audit", "--help")[0], 0)

    def test_arrival_coordination_queues_during_window(self):
        self.holder("ex")
        env = {wl.ENV: str(self.lease)}
        code, _ = self.cli("arrival", "mark-pending", "--runtime-dir", str(self.runtime), env=env)
        self.assertEqual(code, 0)  # the one exemption: an arrival during the window is queued, not lost
        self.assertTrue(arrival.has_work(str(self.runtime)))
        out = self.root / "claimed.json"
        for argv in (("claim", "--runtime-dir", str(self.runtime), "--run-id", "run_20261130T000000Z_0000abcd",
                      "--out", str(out)), ("take-pending", "--runtime-dir", str(self.runtime)),
                     ("stamp", "--runtime-dir", str(self.runtime), "--source", "mail", "--ref", "a" * 64)):
            with self.subTest(sub=argv[0]):
                self.assertEqual(self.cli("arrival", *argv, env=env)[0], wl.EXIT_HELD)  # other arrival writes leased
        self.assertFalse(out.exists())
        self.assertTrue(arrival.has_work(str(self.runtime)))
        self.assertEqual(os.listdir(self.runtime / "arrival"), [])

    def test_wake_creates_missing_arrival_dir_and_failure_keeps_exit_code(self):
        bare = self.root / "bare"
        bare.mkdir(mode=0o700)
        arrival.mark_pending(str(bare))  # mark-pending alone does not create bare/arrival
        self.assertFalse((bare / "arrival").exists())
        code, summary = wl.window(str(self.lease), ["false"], str(bare))
        self.assertEqual((code, summary["woke"], "wake_error" in summary), (1, True, False))
        self.assertEqual(os.listdir(bare / "arrival"), [])
        os.chmod(bare / "arrival", 0o755)  # unsafe watched dir: wake fails, exit code still passes through
        code, summary = wl.window(str(self.lease), ["sh", "-c", "exit 3"], str(bare))
        self.assertEqual((code, summary["woke"], summary["wake_error"]), (3, False, wl.WAKE_FAILED))
        out = io.StringIO()
        with mock.patch("sys.stdout", out):
            self.assertEqual(wl.main(["wake", "--runtime", str(bare)]), 1)
        self.assertEqual(json.loads(out.getvalue())["code"], wl.WAKE_FAILED)
        self.assertTrue(arrival.has_work(str(bare)))  # still pending for the next run

    def test_invalid_lease_fails_closed(self):
        link = self.root / "link.lease"
        link.symlink_to(self.lease)
        for bad in ("relative.lease", str(self.root / "absent"), str(link), str(self.root), ""):
            with self.subTest(bad=bad), self.assertRaises(wl.LeaseError) as caught:
                wl.worker_admission({wl.ENV: bad})
            self.assertEqual(caught.exception.code, wl.INVALID)
        code, err = self.cli("quiescence-audit", "--help", env={wl.ENV: str(self.root / "absent")})
        self.assertEqual((code, err.strip()), (wl.EXIT_INVALID, "records quiescence-audit: WRITER_LEASE_INVALID"))
        self.assertFalse((self.root / "absent").exists())  # never created

    def test_window_child_holds_lease_without_env_and_wakes_once(self):
        arrival.mark_pending(str(self.runtime))
        probe = ("import os, sys\n"
                 "from campaign_tool.records import writer_lease as wl\n"
                 "try:\n    wl.hold_shared(sys.argv[1]); print('admitted')\n"
                 "except wl.LeaseError as e:\n    print(e.code)\n"
                 "print(os.environ.get(wl.ENV))\n")
        out = self.root / "probe.out"
        before = os.stat(self.runtime / "arrival").st_mtime_ns
        time.sleep(0.01)
        with mock.patch.dict(os.environ, {wl.ENV: str(self.lease), "PYTHONPATH": str(ROOT)}):
            code, summary = wl.window(str(self.lease), ["sh", "-c", f'"$0" -c "$1" "$2" > "$3"', sys.executable,
                                                         probe, str(self.lease), str(out)], str(self.runtime))
        self.assertEqual(code, 0)
        self.assertEqual(out.read_text().split(), [wl.HELD, "None"])  # still exclusive for the child; env removed
        self.assertEqual(summary, {"schema": wl.SCHEMA, "action": "window", "exit": 0, "woke": True, "signals": []})
        self.assertGreater(os.stat(self.runtime / "arrival").st_mtime_ns, before)  # the path unit sees one change
        self.assertEqual(os.listdir(self.runtime / "arrival"), [])  # the wake leaves nothing behind
        self.assertTrue(arrival.has_work(str(self.runtime)))  # the wake only signals; the arrival run drains
        os.close(wl.hold_shared(str(self.lease)))  # released after the window

    def test_no_wake_without_pending_work_or_runtime(self):
        before = os.stat(self.runtime / "arrival").st_mtime_ns
        code, summary = wl.window(str(self.lease), ["true"], str(self.runtime))
        self.assertEqual((code, summary["woke"]), (0, False))
        self.assertEqual(os.stat(self.runtime / "arrival").st_mtime_ns, before)
        arrival.mark_pending(str(self.runtime))
        self.assertEqual(wl.window(str(self.lease), ["false"])[1]["woke"], False)  # no --runtime: never wakes
        self.assertEqual(wl.window(str(self.lease), ["false"], str(self.runtime))[0], 1)  # exit code passes through
        self.assertFalse(wl.wake("relative/runtime"))

    def test_wake_command_after_fence_restore(self):
        out = io.StringIO()
        with mock.patch("sys.stdout", out):
            self.assertEqual(wl.main(["wake", "--runtime", str(self.runtime)]), 0)
        self.assertFalse(json.loads(out.getvalue())["woke"])
        arrival.mark_pending(str(self.runtime))
        out = io.StringIO()
        with mock.patch("sys.stdout", out):
            wl.main(["wake", "--runtime", str(self.runtime)])
        self.assertTrue(json.loads(out.getvalue())["woke"])

    def test_check_reports_state(self):
        with mock.patch("sys.stdout", io.StringIO()):
            self.assertEqual(wl.main(["check", "--lease", str(self.lease)]), 0)
            self.holder("ex")
            self.assertEqual(wl.main(["check", "--lease", str(self.lease)]), wl.EXIT_HELD)

    def test_sigterm_is_forwarded_then_released_and_woken(self):
        arrival.mark_pending(str(self.runtime))
        started = self.root / "started"
        script = ("import subprocess, sys\n"
                  "from campaign_tool.records import writer_lease as wl\n"
                  "code, s = wl.window(sys.argv[1], ['sh', '-c', 'touch \"$0\"; exec sleep 30', sys.argv[3]], "
                  "sys.argv[2])\n"
                  "print(code, s['woke'], s['signals'])\n")
        env = dict(os.environ, PYTHONPATH=str(ROOT))
        proc = subprocess.Popen([sys.executable, "-c", script, str(self.lease), str(self.runtime), str(started)],
                                env=env, stdout=subprocess.PIPE, text=True)
        for _ in range(500):
            if started.exists():
                break
            time.sleep(0.01)
        with self.assertRaises(wl.LeaseError):
            wl.hold_shared(str(self.lease))
        proc.send_signal(signal.SIGTERM)
        out, _ = proc.communicate(timeout=20)
        self.assertEqual(out.strip(), f"143 True [{int(signal.SIGTERM)}]")
        os.close(wl.hold_shared(str(self.lease)))

    def test_killed_holder_keeps_window_until_child_exits(self):
        started, gate = self.root / "started", self.root / "gate"
        script = ("import sys\n"
                  "from campaign_tool.records import writer_lease as wl\n"
                  "wl.window(sys.argv[1], ['sh', '-c', 'touch \"$0\"; while [ ! -e \"$1\" ]; do sleep 0.05; done',"
                  " sys.argv[2], sys.argv[3]])\n")
        env = dict(os.environ, PYTHONPATH=str(ROOT))
        proc = subprocess.Popen([sys.executable, "-c", script, str(self.lease), str(started), str(gate)], env=env)
        for _ in range(500):
            if started.exists():
                break
            time.sleep(0.01)
        proc.kill()
        proc.wait()
        with self.assertRaises(wl.LeaseError):  # the backup command still runs, so writers stay out
            wl.hold_shared(str(self.lease))
        gate.touch()
        for _ in range(200):
            try:
                os.close(wl.hold_shared(str(self.lease)))
                break
            except wl.LeaseError:
                time.sleep(0.05)
        else:
            self.fail("lease not released after the window command exited")


if __name__ == "__main__":
    unittest.main()
