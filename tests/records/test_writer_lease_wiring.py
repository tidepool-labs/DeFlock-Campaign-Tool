"""Writer lease wired into the real run paths (DF-1618): wrapper, orchestrator forward and container stage admission."""
import fcntl
import hashlib
import json
import os
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from tests import test_records_runtime as harness  # noqa: E402
from campaign_tool.records import arrival, run_orchestrator, run_report, run_stages  # noqa: E402
from campaign_tool.records import writer_lease as wl  # noqa: E402

REF = hashlib.sha256(b"lease").hexdigest()
DOCKER_ARGV = ["/usr/bin/docker", "exec", "-u", "coder", "box", "env", "PYTHONPATH=/e", "/py", "-B", "-m",
               "campaign_tool.records.run_stages", "sync"]


def hold(path, mode):
    fd = os.open(path, os.O_RDONLY)
    fcntl.flock(fd, mode | fcntl.LOCK_NB)
    return fd


class LeaseWrapper(harness.RuntimeHarness):
    def setUp(self):
        super().setUp()
        os.chmod(self.runtime, 0o700)
        self.lease = self.tmp / "writer.lease"
        self.lease.write_bytes(b"")
        self.render(WRITER_LEASE=str(self.lease), CONTAINER_WRITER_LEASE="/workspace/w/writer.lease")

    def wrapper(self, *args, timeout=120):
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "RECORDS_NOTIFY_API_BASE": self.api,
               "ARRIVAL_QUIET_SECONDS": "0"}
        if "--arrival" not in args:
            args = ("--target", "TEST", *args)
        return subprocess.run(["/bin/sh", str(self.script), *args], env=env, capture_output=True, text=True,
                              timeout=timeout)

    def reports(self):
        return sorted((self.runtime / "TEST" / "reports").glob("run_*.json"))

    def test_render_is_opt_in_and_paired(self):
        text = self.script.read_text()
        self.assertIn("WRITER-LEASE-BEGIN", text)
        self.assertIn(f"WRITER_LEASE={self.lease}\n", text)
        self.assertIn("WRITER_LEASE_CONTAINER=/workspace/w/writer.lease\n", text)
        off = self.render().joinpath("run-records.sh").read_text()
        self.assertNotIn("WRITER-LEASE", off)
        self.assertNotIn("exec 8<", off)
        for bad in ({"WRITER_LEASE": str(self.lease)}, {"CONTAINER_WRITER_LEASE": "/w/l"},
                    {"WRITER_LEASE": str(self.lease), "CONTAINER_WRITER_LEASE": "/w/../l"},
                    {"WRITER_LEASE": "rel/l", "CONTAINER_WRITER_LEASE": "/w/l"}):
            values = self.tmp / "bad-values.json"
            values.write_text(json.dumps({**self.values, **bad}))
            out = Path(tempfile.mkdtemp(dir=self.tmp))
            result = subprocess.run([sys.executable, "-B", str(harness.RUNTIME / "render.py"), "--values", str(values),
                                     "--out", str(out / "o"), "--target", f"TEST={harness.STUB_TEMPLATE}"],
                                    capture_output=True, text=True)
            self.assertEqual(result.returncode, 1, (bad, result.stderr))
            self.assertIn("render: refused", result.stderr)
            self.assertFalse((out / "o").exists())

    def test_unheld_run_is_unchanged_and_holds_the_lease_while_it_works(self):
        self.stage_spec("adoption")["sleep_seconds"] = 3
        self.write_fixture()
        proc = subprocess.Popen(["/bin/sh", str(self.script), "--target", "TEST"],
                                env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                                     "RECORDS_NOTIFY_API_BASE": self.api},
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(lambda: proc.poll() is None and proc.kill())
        seen_held = False
        for _ in range(200):
            if (self.runtime / "TEST" / "run-records.log").exists():
                try:
                    os.close(hold(self.lease, fcntl.LOCK_EX))
                except BlockingIOError:
                    seen_held = True
                    break
            time.sleep(0.05)
        self.assertTrue(seen_held, "a backup window must be refused while the run works")
        self.assertEqual(proc.wait(timeout=120), 0)
        [report] = self.reports()
        doc = json.loads(report.read_text())
        self.assertEqual([s["name"] for s in doc["stages"]], list(harness.STAGES))
        os.close(hold(self.lease, fcntl.LOCK_EX))  # released at exit

    def test_window_skips_scheduled_slot_with_receipt_and_nothing_attempted(self):
        fd = hold(self.lease, fcntl.LOCK_EX)
        self.addCleanup(os.close, fd)
        result = self.wrapper()
        self.assertEqual(result.returncode, 75, result.stderr)
        self.assertIn("writer lease", result.stderr)
        self.assertEqual(self.calls(), [])
        self.assertEqual(self.reports(), [])
        [skip] = (self.runtime / "TEST" / "alerts").glob("run-skipped-*.json")
        self.assertEqual(json.loads(skip.read_text())["kind"], "writer_lease_held")
        self.assertEqual(harness.FakeTelegram.calls, [])

    def test_window_queues_an_arrival_and_the_window_wake_drains_it_once(self):
        name = arrival.stamp(self.runtime, "inbox-watch", REF)
        fd = hold(self.lease, fcntl.LOCK_EX)
        result = self.wrapper("--arrival")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("pending marker written", result.stderr)
        self.assertEqual(self.calls(), [])
        self.assertEqual(self.reports(), [])
        self.assertTrue((self.runtime / "arrival.pending").exists())
        self.assertTrue((self.runtime / "arrival" / name).exists())  # not claimed, not scanned away
        os.close(fd)
        self.assertTrue(wl.wake(str(self.runtime)))  # the window's end-of-window wake
        done = self.wrapper("--arrival")  # what the woken path unit starts
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(len(self.reports()), 1)
        self.assertEqual(arrival.pending(self.runtime), [])
        self.assertEqual(self.wrapper("--arrival").returncode, 0)
        self.assertEqual(len(self.reports()), 1)

    def test_missing_or_symlinked_lease_refuses_before_any_work(self):
        self.lease.unlink()
        result = self.wrapper()
        self.assertEqual(result.returncode, 78, result.stderr)
        self.assertIn("WRITER_LEASE_INVALID", result.stderr)
        self.lease.symlink_to(self.tmp / "values.json")
        self.assertEqual(self.wrapper().returncode, 78)
        self.assertEqual(self.calls(), [])
        self.assertEqual(self.reports(), [])

    def test_console_steps_pass_the_container_lease_only_when_rendered(self):
        ce = {"CONTAINER_USER": "records", "CONTAINER_ENGINE_DIR": "/srv/engine", "CONTAINER_PYTHON": "/usr/bin/python3",
              "CONTAINER_PROJECT_DIR": "/srv/project"}
        journal = self.tmp / "journal"
        journal.mkdir()
        (journal / "decisions.jsonl").write_text("{}\n")
        for lease, expect in ((True, 1), (False, 0)):
            extra = {"WRITER_LEASE": str(self.lease), "CONTAINER_WRITER_LEASE": "/workspace/w/writer.lease"} if lease else {}
            self.render(CONSOLE_EXPORT_DIR=str(self.tmp / "export"), DECISIONS_DIR=str(journal), **ce, **extra)
            (self.state / "calls").unlink(missing_ok=True)
            self.wrapper()
            execs = [call for call in self.calls() if call.startswith("exec ")]
            self.assertEqual(len(execs), 2, execs)
            for call in execs:
                self.assertEqual(call.count("env RECORDS_WRITER_LEASE=/workspace/w/writer.lease PYTHONPATH=/srv/engine"),
                                 expect, call)
                self.assertEqual(call.count("RECORDS_WRITER_LEASE"), expect, call)

    def test_inherited_lease_variables_are_ignored_when_not_rendered(self):
        self.render()
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "RECORDS_NOTIFY_API_BASE": self.api,
               "RECORDS_WRITER_LEASE": "/nonexistent", "RECORDS_WRITER_LEASE_CONTAINER": "/nonexistent"}
        result = subprocess.run(["/bin/sh", str(self.script), "--target", "TEST"], env=env, capture_output=True,
                                text=True, timeout=120)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(self.reports()), 1)


class ForwardLease(unittest.TestCase):
    def test_forwarded_after_env_only_when_set(self):
        env = {wl.CONTAINER_ENV: "/workspace/w/writer.lease"}
        out = run_orchestrator.forward_lease(DOCKER_ARGV, env)
        self.assertEqual(out[:7], DOCKER_ARGV[:6] + ["RECORDS_WRITER_LEASE=/workspace/w/writer.lease"])
        self.assertEqual(out[7:], DOCKER_ARGV[6:])
        self.assertEqual(run_orchestrator.forward_lease(DOCKER_ARGV, {}), DOCKER_ARGV)
        self.assertEqual(run_orchestrator.forward_lease(DOCKER_ARGV, {wl.CONTAINER_ENV: ""}), DOCKER_ARGV)
        host = ["/usr/bin/python3", "-m", "campaign_tool.records.run_orchestrator", "stub-stage", "sync"]
        self.assertEqual(run_orchestrator.forward_lease(host, env), host)
        both = run_orchestrator.forward_lease(run_orchestrator.forward_trigger(DOCKER_ARGV, "arrival"), env)
        self.assertEqual(both[6:8], ["RECORDS_WRITER_LEASE=/workspace/w/writer.lease", "RECORDS_RUN_TRIGGER=arrival"])

    def test_execute_passes_the_container_path_across_docker_exec(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            shim = tmp / "docker"
            seen = tmp / "argv.json"
            shim.write_text("#!%s\nimport json, sys\njson.dump(sys.argv[1:], open(%r, 'w'))\n"
                            "print(json.dumps({'stage_result_version': 1, 'status': 'ok', 'counts': "
                            "{'input': 0, 'output': 0, 'failed': 0, 'skipped': 0}, 'error_code': None}))\n"
                            % (sys.executable, str(seen)))
            shim.chmod(stat.S_IRWXU)
            config = {"target": "TEST", "stages": [{"name": name, "argv": [str(shim), *DOCKER_ARGV[1:]],
                                                    "timeout_seconds": 30} for name in run_report.STAGE_ORDER if name != "notify"]}
            env = {"PATH": "/usr/bin:/bin", wl.CONTAINER_ENV: "/workspace/w/writer.lease"}
            run_orchestrator.execute(config, "run_20261201T000000Z_abcdef01", "test", "2026-12-01T00:00:00Z",
                                     time.time() + 60, str(tmp / "report.json"), str(tmp), env=env)
            argv = json.loads(seen.read_text())
            self.assertEqual(argv[4:6], ["env", "RECORDS_WRITER_LEASE=/workspace/w/writer.lease"])


class StageAdmission(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.lease = self.root / "writer.lease"
        self.lease.write_bytes(b"")

    def stage(self, lease):
        env = {"PATH": "/usr/bin:/bin", "PYTHONPATH": str(ROOT)}
        if lease is not None:
            env[wl.ENV] = lease
        return subprocess.run([sys.executable, "-B", "-m", "campaign_tool.records.run_stages", "sync", "--project",
                               str(self.root / "no-project"), "--timeout", "5", "--run-id", "run_x"],
                              env=env, capture_output=True, text=True, timeout=60)

    def test_held_window_refuses_the_stage_with_a_valid_result(self):
        fd = hold(self.lease, fcntl.LOCK_EX)
        self.addCleanup(os.close, fd)
        result = self.stage(str(self.lease))
        self.assertEqual(result.returncode, wl.EXIT_HELD)
        line = json.loads(result.stdout.strip().splitlines()[-1])
        self.assertEqual((line["status"], line["error_code"]), ("fail", wl.HELD))
        schema = run_orchestrator.load_stage_result_schema()
        self.assertIsNotNone(run_orchestrator.parse_stage_result(result.stdout.encode(), schema))

    def test_invalid_lease_fails_closed(self):
        result = self.stage(str(self.root / "missing.lease"))
        self.assertEqual(result.returncode, wl.EXIT_INVALID)
        self.assertEqual(json.loads(result.stdout.strip().splitlines()[-1])["error_code"], wl.INVALID)

    def test_free_lease_admits_and_unset_is_unchanged(self):
        held = self.stage(str(self.lease))
        unset = self.stage(None)
        self.assertNotIn(wl.HELD, held.stdout)
        self.assertEqual((held.returncode, json.loads(held.stdout.strip().splitlines()[-1])["error_code"]),
                         (unset.returncode, json.loads(unset.stdout.strip().splitlines()[-1])["error_code"]))

    def test_running_stage_holds_its_own_shared_lease_until_it_exits(self):
        started = self.root / "started"
        script = self.root / "slow_sync.py"
        script.write_text("import time\nopen(%r, 'w').close()\ntime.sleep(3)\n" % str(started))
        env = {"PATH": "/usr/bin:/bin", "PYTHONPATH": str(ROOT), wl.ENV: str(self.lease)}
        proc = subprocess.Popen([sys.executable, "-B", "-m", "campaign_tool.records.run_stages", "sync", "--project",
                                 str(self.root / "no-project"), "--timeout", "30", "--run-id", "run_x",
                                 "--sync-script", str(script)], env=env, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL)
        self.addCleanup(lambda: proc.poll() is None and proc.kill())
        for _ in range(400):
            if started.exists():
                break
            time.sleep(0.02)
        self.assertTrue(started.exists())
        os.close(hold(self.lease, fcntl.LOCK_SH))  # another writer shares it
        with self.assertRaises(wl.LeaseError):  # a backup window is refused while the stage works
            wl.window(str(self.lease), ["/bin/true"])
        proc.wait(timeout=60)
        self.assertEqual(wl.window(str(self.lease), ["/bin/true"])[0], 0)  # free once the stage exited
        self.assertTrue(hasattr(run_stages, "main"))


if __name__ == "__main__":
    unittest.main()
