"""Offline mail-arrival acceptance: rendered hook, real stamps, real health CLI."""
import contextlib
import hashlib
import importlib.util
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

from campaign_tool.records import arrival, mail_arrival, run_orchestrator, run_report

ROOT = Path(__file__).resolve().parents[2]
KIT = ROOT / "deploy" / "records-runtime"
SPEC = importlib.util.spec_from_file_location("mail_runtime_render", KIT / "render.py")
assert SPEC is not None and SPEC.loader is not None
render = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(render)
RUN_ID = "run_20261113T180000Z_0123abcd"
# Only these systemd-analyze messages positively identify "no usable user runtime"; anything
# else (e.g. "Unit connection-missing.service not found.") is a real unit error and must fail.
RUNTIME_UNAVAILABLE_RE = re.compile(
    r"(?im)^(?:Failed to (?:connect to|create) (?:user (?:scope )?)?bus\b"
    r"|Failed to (?:get|determine|acquire) .*\bXDG_RUNTIME_DIR\b"
    r"|\$XDG_RUNTIME_DIR (?:is )?not set\b)")


def user_runtime_unavailable(output):
    return RUNTIME_UNAVAILABLE_RE.search(output) is not None


def systemd_user_verify(analyze, *units, cwd):
    env = dict(os.environ)
    runtime_dir = env.get("XDG_RUNTIME_DIR")
    temp_runtime_dir = None
    if not runtime_dir or not os.path.isdir(runtime_dir):
        temp_runtime_dir = tempfile.mkdtemp(prefix="sd-user-rt-")
        env["XDG_RUNTIME_DIR"] = temp_runtime_dir
    try:
        result = subprocess.run([analyze, "--user", "verify", *map(str, units)],
                                capture_output=True, text=True, timeout=30, cwd=cwd, env=env)
    finally:
        if temp_runtime_dir is not None:
            shutil.rmtree(temp_runtime_dir)
    return result, result.stdout + result.stderr


class MailArrivalTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mail-arrival-")
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.runtime = self.base / "runtime"
        self.runtime.mkdir(mode=0o700)
        self.status = self.base / "status.json"
        self.state = self.runtime / "mail-poll" / "state.json"
        self.values = {
            "RELEASE_COMMIT": "a" * 40, "ENGINE_DIR": str(ROOT),
            "DOCKER": "/usr/bin/docker", "TIMEOUT": shutil.which("timeout"),
            "FLOCK": shutil.which("flock"), "CONTAINER": "synthetic-records",
            "EXPECTED_IMAGE": "sha256:" + "0" * 64, "RUN_UID": str(os.getuid()),
            "RUNTIME_DIR": str(self.runtime), "HOST_PYTHON": sys.executable,
            "NOTIFY_PY": str(KIT / "notify.py"), "NOTIFY_ENV_FILE": str(self.base / "unused"),
            "NOTIFY_LABEL": "Synthetic", "DOCKER_WAIT_ATTEMPTS": "3", "DOCKER_WAIT_DELAY": "0",
            "DOCKER_WAIT_MAX_DELAY": "0", "DOCKER_CMD_TIMEOUT": "1", "DOCKER_WAIT_DEADLINE": "30",
            "NOTIFY_TIMEOUT": "30", "RUN_BUDGET_SECONDS": "600", "DEFAULT_TARGET": "TEST",
            "SCHEDULED_TARGET": "TEST", "RUN_RECORDS_SH": str(self.runtime / "run-records.sh"),
            "RECORDS_DROP_DIR": str(self.base / "drop"), "STUB_FIXTURE": str(self.base / "unused.json"),
            "MIN_FREE_BYTES": "67108864", "RECORDS_ROOT": str(self.base / "synthetic-records"),
        }
        self.out = self.base / "rendered"

    def render(self, **overrides):
        render.render({**self.values, **overrides}, [("TEST", KIT / "targets" / "stub.json.in")], self.out)
        return self.out / "mail-arrival-stamp.sh"

    def status_fixture(self, count=2, failures=0):
        self.status.write_text(json.dumps({"run_id": RUN_ID, "new_messages": count, "failures": failures}))

    def hook(self, script=None):
        result = subprocess.run(["/bin/sh", str(script or self.render()), str(self.status)],
                                cwd=self.base, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "")
        return result

    def arrival_graph(self, path_text=None):
        """Return (PathChanged set, service ExecStart argv) parsed from the same render."""
        text = path_text or (self.out / "records-arrival.path").read_text()
        watched = {line.split("=", 1)[1] for line in text.splitlines() if line.startswith("PathChanged=")}
        unit = next(line.split("=", 1)[1] for line in text.splitlines() if line.startswith("Unit="))
        service = (self.out / unit).read_text()
        argv = shlex.split(next(line.split("=", 1)[1] for line in service.splitlines()
                                if line.startswith("ExecStart=")))
        return watched, argv

    def test_missing_engine_reports_one_fixed_nonfatal_diagnostic(self):
        # Contract: a bad engine dir never leaks shell errors and never fails the mail poll.
        self.status_fixture()
        result = self.hook(self.render(ENGINE_DIR=str(self.base / "no-such-engine")))  # asserts exit 0, no stdout
        self.assertEqual(result.stderr, "MAIL_ARRIVAL_FAILED\n")
        self.assertFalse((self.runtime / "arrival").exists())
        self.assertFalse(self.state.exists())

    def test_rendered_arrival_unit_graph_passes_systemd_user_verify(self):
        analyze = shutil.which("systemd-analyze")
        if analyze is None:
            self.skipTest("systemd-analyze not available")
        self.render()
        # Static syntax check only; never starts a manager or arms the path unit.
        result, output = systemd_user_verify(analyze, self.out / "records-arrival.path",
                                             self.out / "records-arrival.service", cwd=self.base)
        if result.returncode and user_runtime_unavailable(output):
            self.skipTest("systemd user runtime unavailable: " + output[:120])
        self.assertEqual(result.returncode, 0, output)

    def test_verify_skip_is_only_for_positively_identified_runtime_failures(self):
        # Contract: a real unit error is never reported as "runtime unavailable" (skip).
        # Bug caught: a broad connect/permission regex matched "Unit connection-missing.service
        # not found." and turned a genuine verify failure into a skip.
        for text in ("Failed to connect to bus: No medium found\n",
                     "Failed to connect to user scope bus via local transport: No such file\n",
                     "Failed to create bus connection: No such file or directory\n",
                     "$XDG_RUNTIME_DIR is not set\n"):
            with self.subTest(text=text):
                self.assertTrue(user_runtime_unavailable(text))
        for text in ("Unit connection-missing.service not found.\n",
                     "x.service: Failed to parse permission setting\n",
                     "x.service:3: Unknown key name 'Bogus' in section 'Service'\n", ""):
            with self.subTest(text=text):
                self.assertFalse(user_runtime_unavailable(text))

    def broken_verify_unit(self):
        bad = self.base / "bad.service"
        bad.write_text("[Unit]\nRequires=connection-missing.service\n\n[Service]\nExecStart=/bin/true\n")
        return bad

    def test_real_unit_verify_error_is_not_skipped(self):
        analyze = shutil.which("systemd-analyze")
        if analyze is None:
            self.skipTest("systemd-analyze not available")
        result, output = systemd_user_verify(analyze, self.broken_verify_unit(), cwd=self.base)
        if user_runtime_unavailable(output):
            self.skipTest("systemd user runtime unavailable: " + output[:120])
        self.assertNotEqual(result.returncode, 0, output)
        self.assertIn("connection-missing.service", output)
        self.assertFalse(user_runtime_unavailable(output), output)

    def test_verify_runs_without_session_runtime_dir(self):
        # Contract: offline verify works without a login session (prebatch, CI).
        # Bug: a missing runtime dir looked like a unit failure and left an approved PR stuck.
        analyze = shutil.which("systemd-analyze")
        if analyze is None:
            self.skipTest("systemd-analyze not available")
        self.render()
        with mock.patch.dict(os.environ):
            os.environ.pop("XDG_RUNTIME_DIR", None)
            with self.subTest(graph="rendered"):
                result, output = systemd_user_verify(analyze, self.out / "records-arrival.path",
                                                     self.out / "records-arrival.service", cwd=self.base)
                self.assertEqual(result.returncode, 0, output)
            with self.subTest(graph="missing dependency"):
                result, output = systemd_user_verify(analyze, self.broken_verify_unit(), cwd=self.base)
                self.assertNotEqual(result.returncode, 0, output)
                self.assertIn("connection-missing.service", output)
                self.assertFalse(user_runtime_unavailable(output), output)

    def test_render_private_substituted_and_absent_without_drop(self):
        script = self.render()
        self.assertEqual(script.stat().st_mode & 0o777, 0o700)
        self.assertNotRegex(script.read_text(), r"@[A-Z_]+@")
        self.assertLessEqual(len((KIT / "mail-arrival-stamp.sh.in").read_text().splitlines()), 60)
        self.assertIn(str(self.runtime), script.read_text())
        self.assertIn(str(ROOT), script.read_text())
        values = dict(self.values)
        del values["RECORDS_DROP_DIR"]
        out = self.base / "no-drop"
        # Preserve the existing required-drop guard; a refused render writes nothing.
        with self.assertRaisesRegex(render.RenderError, "RECORDS_DROP_DIR"):
            render.render(values, [("TEST", KIT / "targets" / "stub.json.in")], out)
        self.assertFalse((out / "mail-arrival-stamp.sh").exists())
        with self.assertRaisesRegex(render.RenderError, "absolute path"):
            render.check_values({**self.values, "RUNTIME_DIR": "relative"})

    def test_positive_count_consumed_and_report_validates(self):
        self.status_fixture()
        self.assertEqual(self.hook().stderr, "")
        stamps = [p for p in (self.runtime / "arrival").iterdir() if p.is_file()]  # excludes done/
        self.assertEqual(len(stamps), 1)
        named = arrival.STAMP_NAME_RE.match(stamps[0].name)  # documented <utc-ts>-<source>.json
        self.assertIsNotNone(named, stamps[0].name)
        self.assertEqual(named and named.group(1), "mail")
        data = json.loads(stamps[0].read_text())
        self.assertEqual(set(data), {"source", "ref", "seen_at"})
        self.assertEqual(data["source"], "mail")
        self.assertEqual(data["ref"], hashlib.sha256(f"{RUN_ID}\0{2}".encode("ascii")).hexdigest())
        self.assertEqual(stamps[0].stat().st_mode & 0o777, 0o600)
        # Composition contract: the rendered path unit watches the drop dir and the directory
        # this hook really wrote into, and its service runs the rendered wrapper with
        # --arrival. Catches hook and watcher rendered with different runtime values.
        watched, argv = self.arrival_graph()
        self.assertEqual(watched, {str(self.base / "drop"), str(stamps[0].parent)})
        self.assertEqual(argv, ["/bin/sh", str(self.runtime / "run-records.sh"), "--arrival"])
        miswired = (self.out / "records-arrival.path").read_text().replace(
            f"PathChanged={self.runtime}/arrival", f"PathChanged={self.base}/elsewhere")
        self.assertNotEqual(self.arrival_graph(path_text=miswired)[0], watched)  # negative control
        self.assertEqual(arrival.pending(self.runtime), [data])
        self.assertTrue(arrival.has_work(self.runtime))
        self.assertEqual(arrival.claim(self.runtime, RUN_ID), [data])
        self.assertEqual(arrival.pending(self.runtime), [])
        report = run_orchestrator.abort_report(RUN_ID, "arrival", "2026-11-13T18:00:00Z",
                                              "DISK_SPACE_LOW", trigger="arrival", arrivals=[data])
        run_report.validate_run_report(report)
        report["arrivals"][0]["source"] = "unrecognized"
        with self.assertRaises(ValueError):
            run_report.validate_run_report(report)

    def test_zero_count_writes_health_state_and_rendered_health_uses_it(self):
        self.status_fixture(count=0)
        self.assertEqual(self.hook().stderr, "")
        self.assertFalse((self.runtime / "arrival").exists())
        self.assertEqual(set(json.loads(self.state.read_text())), {"updated_at"})
        self.assertEqual(self.state.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.state.parent.stat().st_mode & 0o777, 0o700)
        unit = (self.out / "records-health.service").read_text()
        command = shlex.split(next(line.removeprefix("ExecStart=") for line in unit.splitlines()
                                   if line.startswith("ExecStart=")))
        command.remove("--record-alerts")
        command.append("--json")
        result = subprocess.run(command, cwd=ROOT, capture_output=True, text=True, timeout=15)
        self.assertEqual(result.stderr, "")
        report = json.loads(result.stdout)
        poll = next(check for check in report["checks"] if check["check"] == "mail_poll")
        self.assertEqual((poll["state"], poll["reason_code"]), ("ok", "mail_poll_recent"))
        # Other health checks stay unknown in this empty synthetic runtime.
        self.assertEqual(result.returncode, report["exit_code"])

    def test_daily_poll_health_grace_boundaries_and_failed_poll_stall(self):
        self.status_fixture(count=0)
        script = self.render()
        self.hook(script)
        before = self.state.read_bytes()
        updated = datetime.fromisoformat(json.loads(before)["updated_at"])
        self.status_fixture(count=0, failures=1)
        self.assertEqual(self.hook(script).stderr, "MAIL_POLL_FAILED\n")
        self.assertEqual(self.state.read_bytes(), before)
        unit = (self.out / "records-health.service").read_text()
        command = shlex.split(next(line.removeprefix("ExecStart=") for line in unit.splitlines()
                                   if line.startswith("ExecStart=")))
        command.remove("--record-alerts")
        command.append("--json")
        # Normal daily gaps, including fall-back's 25h day; then one/two missed polls.
        for age, expected in ((timedelta(hours=7), "ok"), (timedelta(hours=23), "ok"),
                              (timedelta(hours=25), "ok"), (timedelta(hours=26), "ok"),
                              (timedelta(hours=26, seconds=1), "warn"),
                              (timedelta(hours=50), "warn"), (timedelta(hours=50, seconds=1), "stop")):
            with self.subTest(age=age):
                result = subprocess.run([*command, "--now", (updated + age).isoformat()], cwd=ROOT,
                                        capture_output=True, text=True, timeout=15)
                self.assertEqual(result.stderr, "")
                report = json.loads(result.stdout)
                poll = next(check for check in report["checks"] if check["check"] == "mail_poll")
                self.assertEqual((poll["state"], poll["reason_code"]),
                                 (expected, "mail_poll_recent" if expected == "ok" else "mail_poll_stale"))
                self.assertEqual(result.returncode, report["exit_code"])
        self.assertEqual(self.state.read_bytes(), before)  # assessments never refresh the success clock

    def test_unreadable_or_invalid_status_is_one_fixed_line_without_writes(self):
        script = self.render()
        good = {"run_id": RUN_ID, "new_messages": 2, "failures": 0}
        for raw in (None, "{", "[]", "x" * 4097, json.dumps({**good, "new_messages": True}),
                    json.dumps({**good, "new_messages": -1}), json.dumps({**good, "failures": "error"}),
                    json.dumps({**good, "subject": "synthetic-private"}),
                    json.dumps({**good, "run_id": "synthetic@example.invalid"})):
            with self.subTest(raw=raw):
                if raw is not None:
                    self.status.write_text(raw)
                self.assertEqual(self.hook(script).stderr, "MAIL_STATUS_UNREADABLE\n")
                self.assertFalse(self.state.exists())
                self.assertFalse((self.runtime / "arrival").exists())

    def test_symlink_status_is_not_followed(self):
        target = self.base / "other.json"
        target.write_text(json.dumps({"run_id": RUN_ID, "new_messages": 2, "failures": 0}))
        self.status.symlink_to(target)
        self.assertEqual(self.hook().stderr, "MAIL_STATUS_UNREADABLE\n")
        self.assertFalse(self.state.exists())

    def test_failed_poll_preserves_success_clock_but_stamps_partial_arrivals(self):
        self.status_fixture(count=0)
        script = self.render()
        self.hook(script)
        before = self.state.read_bytes()
        self.status_fixture(count=2, failures=1)
        self.assertEqual(self.hook(script).stderr, "MAIL_POLL_FAILED\n")
        self.assertEqual(self.state.read_bytes(), before)
        self.assertEqual(len(arrival.pending(self.runtime)), 1)

    def test_stamp_and_state_failures_are_nonfatal_and_independent(self):
        self.status_fixture()
        (self.runtime / "arrival").write_text("not a directory")
        self.assertEqual(self.hook().stderr, "MAIL_STAMP_FAILED\n")
        self.assertTrue(self.state.exists())
        (self.runtime / "arrival").unlink()
        self.state.unlink()
        (self.state.parent / "quiet.json").unlink()
        self.state.parent.rmdir()
        self.state.parent.symlink_to(self.base, target_is_directory=True)
        self.assertEqual(self.hook(self.out / "mail-arrival-stamp.sh").stderr, "MAIL_STATE_UNWRITABLE\n")
        self.assertEqual(len(arrival.pending(self.runtime)), 1)
        self.assertFalse((self.base / "state.json").exists())

    def test_stamp_timeout_is_fixed_code_and_nonfatal(self):
        self.status_fixture()
        stderr = io.StringIO()
        with mock.patch.object(mail_arrival.subprocess, "run", side_effect=subprocess.TimeoutExpired("stamp", 15)), \
                contextlib.redirect_stderr(stderr):
            self.assertEqual(mail_arrival.main(["--runtime-dir", str(self.runtime), str(self.status)]), 0)
        self.assertEqual(stderr.getvalue(), "MAIL_STAMP_FAILED\n")
        self.assertTrue(self.state.exists())

    def test_poll_producer_binds_counts_to_one_service_invocation(self):
        spec = importlib.util.spec_from_file_location("poll_sidecar", KIT / "poll_sidecar.py")
        assert spec and spec.loader
        producer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(producer)
        directory = self.base / "service-runtime"
        directory.mkdir(mode=0o700)
        first, second = "a" * 32, "b" * 32
        with mock.patch.dict(os.environ, RUNTIME_DIRECTORY=str(directory), INVOCATION_ID=first):
            self.assertTrue(producer.record(0, 0))
        self.status = directory / (first + ".json")
        self.assertEqual(mail_arrival.read_status(self.status), dict(run_id=first, new_messages=0, failures=0))
        self.assertEqual(self.status.stat().st_mode & 0o777, 0o600)
        script = self.render()
        self.hook(script)
        before = self.state.read_bytes()
        self.status = directory / (second + ".json")
        self.assertEqual(self.hook(script).stderr, "MAIL_STATUS_UNREADABLE\n")
        with mock.patch.dict(os.environ, RUNTIME_DIRECTORY=str(directory), INVOCATION_ID=second):
            self.assertTrue(producer.record(0, 1))
        self.assertEqual(self.hook(script).stderr, "MAIL_POLL_FAILED\n")
        self.assertEqual(self.state.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
