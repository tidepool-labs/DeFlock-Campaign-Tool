"""Records runtime wrapper (plan T10 robustness + T11 orchestration).

Every test renders the real templates with render.py into a temporary
directory. The tests use a fake docker shim, the synthetic stub stage
backend and a loopback fake Telegram server only. No network, no records.
"""
import contextlib
import fcntl
import hashlib
import http.server
import importlib.util
import io
import json
import os
import re
import shlex
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
import urllib.parse
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
RUNTIME = ROOT / "deploy" / "records-runtime"
sys.path.insert(0, str(ROOT))
from campaign_tool.records import run_report  # noqa: E402

FAKE_TOKEN = "123456:SYNTHETIC-TEST-TOKEN"
FAKE_IMAGE = "sha256:" + "0" * 64
STUB_TEMPLATE = RUNTIME / "targets" / "stub.json.in"
SYNTHETIC_FIXTURE = ROOT / "examples" / "run-report" / "stub-stages.synthetic.json"
STAGES = run_report.STAGE_ORDER
EXITS = {"sync": 10, "adoption": 12, "portal": 13, "extract": 14, "outputs": 16}  # a number never moves to another stage


def as_live(stages):
    """A rendered TEST plan's stages with its synthetic sandbox values mapped back to LIVE's."""
    return json.loads(json.dumps(stages).replace("/srv/flock-test", "/srv/flock-live"))


# Phase 1 container plans, pinned at origin/main 4750f69: T6-plan (Phase 2 OCR
# plans) must not change them. Update only with an intentional, reviewed edit.
PHASE1_TEMPLATE_SHA256 = {
    # pragma comments: SHA-256 of public committed templates, not credentials.
    "live-container.json.in":  # re-pinned on purpose by AGE-8517 (no delta, no digest_gates)
        "fb8e52de0b70ab8b2142da01c4cc3bf75c84726c6303fc1799e8c670996d5a49",  # pragma: allowlist secret
    "test-container.json.in":  # re-pinned on purpose by AGE-8517
        "81d1aea4e0b803fe2c4596070390e9e3d8a4bb524a34339f679ba84aa9d7c02d",  # pragma: allowlist secret
}

FAKE_DOCKER = r"""#!/bin/sh
# Synthetic docker shim. State lives in $STATE (rendered absolute path).
STATE=@STATE@
echo "$*" >>"$STATE/calls"
hang() {
  # Simulate an unresponsive daemon: a child that outlives a naive kill.
  [ -e "$STATE/hang-$1" ] || return 0
  secs=$(cat "$STATE/hang-$1")
  sleep "${secs:-30}" & echo $! >"$STATE/hang-pid"; wait; exit 0
}
case "$1" in
  exec) hang exec; exit 2;;
  info)
    hang info
    n=$(cat "$STATE/info-count" 2>/dev/null || echo 0); n=$((n + 1)); echo "$n" >"$STATE/info-count"
    up_after=$(cat "$STATE/up-after" 2>/dev/null || echo 999999)
    [ "$n" -ge "$up_after" ] || { echo "Cannot connect to the Docker daemon" >&2; exit 1; }
    exit 0;;
  inspect)
    case "$*" in
      *State.Running*) hang inspect-running; echo true;;
      *Image*) hang inspect-image; cat "$STATE/image";;
    esac
    exit 0;;
esac
exit 2
"""


class FakeTelegram(http.server.BaseHTTPRequestHandler):
    calls = []

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length", 0))
        FakeTelegram.calls.append((self.path, self.rfile.read(length).decode()))
        good = self.path == f"/bot{FAKE_TOKEN}/sendMessage"
        body = json.dumps({"ok": good} if good else {"ok": False, "error_code": 401}).encode()
        self.send_response(200 if good else 401)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):  # noqa: A002
        pass


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


COVERAGE_FIXTURE = ROOT / "examples" / "run-report" / "coverage-projection.synthetic.json"
STUB_COVERAGE_LINE = ("Coverage: adopted 4 (+4 this run), coded-gap 0, awaiting_ocr 2, "
                      "portal-held 0 [stub]")
# Every lower-case word the notify templates may use. Anything else is free text.
MESSAGE_VOCABULARY = set("""
records run scheduled manual test completed with warnings details are in the private report
needs g item s failed at stage exit runtime attention no replies were sent
coverage adopted this coded gap awaiting_ocr portal held unknown stub
could not start because docker or container was ready work attempted refused to
configuration image check target plan invalid
sync delta adoption extract digest_gates outputs notify synthetic
disk space below configured minimum be measured
""".split())


def sent_text(call):
    """The ``text`` field of one fake Telegram sendMessage call."""
    return urllib.parse.parse_qs(call[1])["text"][0]


def report_codes(report):
    codes = {stage["error_code"] for stage in report["stages"] if stage["error_code"]}
    codes.update(item["code"] for item in report["needs_g"])
    for stage in report["stages"]:
        codes.update(item["code"] for item in stage.get("outcomes", []))
    return codes


def assert_metadata_only(case, text, report):
    """No path, URL, email or free text: only template words, counts, enums and report codes."""
    for marker in ("/", "\\", "@", "://", "http", ".json", ".eml", ".pdf", "~"):
        case.assertNotIn(marker, text)
    rest = text.replace(report["run_id"], " ")
    codes = set(re.findall(r"\b[A-Z][A-Z0-9_]{2,63}\b", rest))
    case.assertLessEqual(codes, report_codes(report), text)
    for code in codes:
        rest = re.sub(rf"\b{code}\b", " ", rest)
    words = set(re.findall(r"[a-z_]+", rest.lower()))
    case.assertLessEqual(words, MESSAGE_VOCABULARY, text)


class RuntimeHarness(unittest.TestCase):
    """Render the wrapper for a synthetic TEST target and run it."""

    @classmethod
    def setUpClass(cls):
        cls.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeTelegram)
        cls.api = f"http://127.0.0.1:{cls.server.server_address[1]}"
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        FakeTelegram.calls = []
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.state = self.tmp / "state"
        self.state.mkdir()
        (self.state / "image").write_text(FAKE_IMAGE + "\n")
        (self.state / "up-after").write_text("1\n")
        docker = self.tmp / "docker"
        docker.write_text(FAKE_DOCKER.replace("@STATE@", str(self.state)))
        docker.chmod(stat.S_IRWXU)
        self.runtime = self.tmp / "runtime"
        self.runtime.mkdir()
        self.fixture_path = self.tmp / "stub-fixture.json"
        self.fixture = json.loads(SYNTHETIC_FIXTURE.read_text())
        self.write_fixture()
        self.env_file = self.tmp / "telegram.env"
        self.env_file.write_text(f"TELEGRAM_BOT_TOKEN={FAKE_TOKEN}\nTELEGRAM_HOME_CHANNEL=-100\n")
        self.values = {
            "RELEASE_COMMIT": "a" * 40, "ENGINE_DIR": str(ROOT), "DOCKER": str(docker),
            "TIMEOUT": shutil.which("timeout"), "FLOCK": shutil.which("flock"),
            "CONTAINER": "synthetic-records", "EXPECTED_IMAGE": FAKE_IMAGE,
            "RUN_UID": str(os.getuid()), "RUNTIME_DIR": str(self.runtime),
            "HOST_PYTHON": sys.executable, "NOTIFY_PY": str(RUNTIME / "notify.py"),
            "NOTIFY_ENV_FILE": str(self.env_file), "NOTIFY_LABEL": "Synthetic",
            "DOCKER_WAIT_ATTEMPTS": "3", "DOCKER_WAIT_DELAY": "0",
            "DOCKER_WAIT_MAX_DELAY": "0", "DOCKER_CMD_TIMEOUT": "1",
            "DOCKER_WAIT_DEADLINE": "30", "NOTIFY_TIMEOUT": "30",
            "RUN_BUDGET_SECONDS": "600", "DEFAULT_TARGET": "TEST",
            "SCHEDULED_TARGET": "TEST", "RUN_RECORDS_SH": str(self.runtime / "run-records.sh"),
            "RECORDS_DROP_DIR": str(self.tmp / "drop"),
            "STUB_FIXTURE": str(self.fixture_path),
            # 64 MiB floor: any CI or dev host has that much free scratch space.
            "MIN_FREE_BYTES": str(64 * 1024 ** 2), "RECORDS_ROOT": str(self.tmp / "records-root"),
        }
        self.render()

    def write_fixture(self):
        self.fixture_path.write_text(json.dumps(self.fixture))

    def stage_spec(self, name):
        return self.fixture["stages"].setdefault(name, {})

    def render(self, **overrides):
        values = {**self.values, **overrides}
        values_path = self.tmp / "values.json"
        values_path.write_text(json.dumps(values))
        out = self.tmp / "rendered"
        shutil.rmtree(out, ignore_errors=True)
        result = subprocess.run(
            [sys.executable, "-B", str(RUNTIME / "render.py"), "--values", str(values_path),
             "--out", str(out), "--target", f"TEST={STUB_TEMPLATE}"],
            capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.script = out / "run-records.sh"
        (self.runtime / "targets").mkdir(exist_ok=True)
        shutil.copy(out / "targets" / "TEST.json", self.runtime / "targets" / "TEST.json")
        return out

    def fake_helper(self, body, **overrides):
        helper = self.tmp / "fake_notify.py"
        helper.write_text(body)
        self.render(NOTIFY_PY=str(helper), **overrides)

    def run_script(self, *args, api=None, timeout=90):
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"),
               "RECORDS_NOTIFY_API_BASE": api or self.api}
        if not {"--target", "--arrival"} & {a.split("=")[0] for a in args}:
            args = ("--target", "TEST", *args)
        return self.run_bare(*args, env=env, timeout=timeout)

    def run_bare(self, *args, env=None, timeout=90):
        env = env or {"PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                      "RECORDS_NOTIFY_API_BASE": self.api}
        return subprocess.run(["/bin/sh", str(self.script), *args], env=env,
                              capture_output=True, text=True, timeout=timeout)

    @property
    def target_dir(self):
        return self.runtime / "TEST"

    def report(self):
        report = json.loads((self.target_dir / "run-report.json").read_text())
        run_report.validate_run_report(report)
        [archived] = sorted((self.target_dir / "reports").glob("run_*.json"))
        self.assertEqual(json.loads(archived.read_text()), report)
        return report

    def stage(self, report, name):
        return next(stage for stage in report["stages"] if stage["name"] == name)

    def alerts(self, kind="notify-failed"):
        return sorted((self.target_dir / "alerts").glob(f"{kind}-*.json"))

    def calls(self):
        path = self.state / "calls"
        return path.read_text().splitlines() if path.exists() else []

    def log(self):
        return (self.target_dir / "run-records.log").read_text()

    def assert_hang_child_gone(self):
        pid = int((self.state / "hang-pid").read_text())
        for _ in range(30):
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            time.sleep(0.1)
        self.fail("hung docker child survived the command deadline")

    def assert_fallback_receipts(self, reason, exit_code):
        report = self.report()
        self.assertTrue(report["notify_failed"])
        notify = self.stage(report, "notify")
        self.assertEqual((notify["status"], notify["error_code"]),
                         ("fail", "NOTIFY_" + reason.upper()))
        self.assertEqual(report["overall_status"], "fail")
        [alert] = self.alerts()
        data = json.loads(alert.read_text())
        self.assertEqual((data["kind"], data["reason"], data["run_exit_code"], data["run_id"]),
                         ("notify_failed", reason, exit_code, report["run_id"]))
        self.assertIn(f"notify: FAILED reason={reason}", self.log())


class ConsoleExportStepTests(RuntimeHarness):
    CE = {"CONTAINER_USER": "records", "CONTAINER_ENGINE_DIR": "/srv/engine",
          "CONTAINER_PYTHON": "/usr/bin/python3", "CONTAINER_PROJECT_DIR": "/srv/project"}

    def test_unset_renders_script_without_the_post_step(self):
        text = self.script.read_text()
        template = (RUNTIME / "run-records.sh.in").read_text()
        self.assertNotIn("console", text.lower())
        self.assertNotIn("CONSOLE-EXPORT", text)
        self.assertEqual(len(text.splitlines()),
                         len(template.splitlines()) - len(list(self._block(template))) - self._lease_lines(template))

    @staticmethod
    def _lease_lines(template):
        """Lines of the opt-in WRITER-LEASE block (DF-1618), dropped when no writer lease is rendered."""
        marks = [n for n, line in enumerate(template.splitlines()) if line.startswith("# WRITER-LEASE-")]
        return sum(b - a + 1 for a, b in zip(marks[::2], marks[1::2]))

    @staticmethod
    def _block(template):
        inside = False
        for line in template.splitlines():
            inside = inside or line.startswith("# CONSOLE-EXPORT-BEGIN")
            if inside:
                yield line
            inside = inside and not line.startswith("# CONSOLE-EXPORT-END")

    # DFGL-16C: the journal replay runs inside the container before the export, only when DECISIONS_DIR is rendered.
    def test_decisions_apply_is_rendered_and_run_only_with_a_decisions_dir_and_a_journal(self):
        self.render(CONSOLE_EXPORT_DIR=str(self.tmp / "export"), **self.CE)
        text = self.script.read_text()
        template = (RUNTIME / "run-records.sh.in").read_text()
        self.assertNotIn("decisions", text.lower())
        marks = [n for n, line in enumerate(template.splitlines()) if line.startswith("# DECISIONS-APPLY-")]
        inside = sum(b - a + 1 for a, b in zip(marks[::2], marks[1::2]))
        self.assertEqual(len(text.splitlines()), len(template.splitlines()) - inside - self._lease_lines(template))
        base = self.run_script("--target", "TEST")
        journal = self.tmp / "journal"
        journal.mkdir()
        self.render(CONSOLE_EXPORT_DIR=str(self.tmp / "export"), DECISIONS_DIR=str(journal), **self.CE)
        (self.state / "calls").unlink(missing_ok=True)
        result = self.run_script("--target", "TEST")  # no journal file yet: nothing to replay
        self.assertEqual(result.returncode, base.returncode, result.stderr)
        self.assertFalse(any("decisions-apply" in call for call in self.calls()))
        (journal / "decisions.jsonl").write_text("{}\n")
        result = self.run_script("--target", "TEST")
        self.assertEqual(result.returncode, base.returncode, result.stderr)  # a failing apply never changes the status
        calls = [call for call in self.calls() if call.startswith("exec ")]
        order = ["decisions-apply" if "decisions-apply" in c else "console-export" for c in calls[-2:]]
        self.assertEqual(order, ["decisions-apply", "console-export"])
        self.assertIn("--from-journal -", calls[-2])
        self.assertRegex(self.log(), r"decisions apply rc=[1-9][0-9]*")

    def test_failing_post_step_is_logged_and_never_changes_the_exit_status(self):
        base = self.run_script("--target", "TEST")
        self.render(CONSOLE_EXPORT_DIR=str(self.tmp / "missing-export-dir"), **self.CE)
        self.assertIn("console_export_step", self.script.read_text())
        result = self.run_script("--target", "TEST")
        self.assertEqual(result.returncode, base.returncode, result.stderr)
        log = (self.target_dir / "run-records.log").read_text()
        self.assertIn("console export FAILED", log)
        self.assertIn("previous export kept", log)
        self.assertTrue(any(call.startswith("exec ") and "console-export" in call for call in self.calls()))

    # #2754 release review: a status file that cannot be created must not skip the export without saying so.
    def test_status_file_that_cannot_be_created_is_logged_and_keeps_the_previous_export(self):
        base = self.run_script("--target", "TEST")
        self.render(CONSOLE_EXPORT_DIR=str(self.tmp / "export"), **self.CE)
        text = self.script.read_text()
        self.assertEqual(text.count("/.export-status."), 1)
        self.script.write_text(text.replace("/.export-status.", "/absent/.export-status."))
        (self.state / "calls").unlink(missing_ok=True)
        result = self.run_script("--target", "TEST")
        self.assertEqual(result.returncode, base.returncode, result.stderr)
        log = (self.target_dir / "run-records.log").read_text()
        self.assertIn("console export FAILED cannot create the producer status file; previous export kept", log)
        self.assertFalse(any("console-export" in call for call in self.calls()))

    # Near-deadline regression (codex-reviewer RETURN t_b99b1f24): the post-step spends only time
    # inside RUN_BUDGET_SECONDS, never the notify/backstop reserve that check_budget keeps inside
    # the unchanged 47-minute unit timeout, so systemd can never kill the unit during the export.
    def test_run_that_reaches_the_deadline_skips_the_post_step(self):
        self.render(RUN_BUDGET_SECONDS="24", DOCKER_WAIT_DEADLINE="2",
                    CONSOLE_EXPORT_DIR=str(self.tmp / "export"), **self.CE)
        self.stage_spec("adoption").update(sleep_seconds=60)
        self.write_fixture()
        result = self.run_script()
        self.assertEqual(result.returncode, 12, result.stderr)
        self.assertEqual(self.stage(self.report(), "adoption")["error_code"], "RUN_DEADLINE_REACHED")
        self.assertRegex(self.log(), r"console export SKIPPED: -?[0-9]+s left before the invocation deadline; "
                                     r"previous export kept; run status unchanged")
        self.assertFalse(any("console-export" in call for call in self.calls()))

    def test_hung_post_step_ends_by_the_invocation_deadline(self):
        base = self.run_script()
        (self.state / "hang-exec").write_text("120\n")  # longer than the 90 s harness timeout
        self.render(RUN_BUDGET_SECONDS="30", DOCKER_WAIT_DEADLINE="2",
                    CONSOLE_EXPORT_DIR=str(self.tmp / "export"), **self.CE)
        started = time.monotonic()
        result = self.run_script()
        elapsed = time.monotonic() - started
        self.assertEqual(result.returncode, base.returncode, result.stderr)
        self.assertLess(elapsed, 30 + 2 + 5)  # RUN_BUDGET_SECONDS + KILL_AFTER + slack, not 300 s
        self.assertRegex(self.log(), r"console export FAILED rc=[1-9][0-9]*")
        self.assertTrue(any(call.startswith("exec ") and "console-export" in call for call in self.calls()))
        self.assert_hang_child_gone()


class OrchestratedRunTests(RuntimeHarness):
    # --- acceptance: dry-run lists every stage -----------------------------
    def test_dry_run_lists_all_stages_and_touches_nothing(self):
        result = self.run_script("--target", "TEST", "--dry-run")
        self.assertEqual(result.returncode, 0, result.stderr)
        for index, name in enumerate(STAGES, start=1):
            self.assertRegex(result.stdout, rf"stage {index}/6 {name}:")
        for index, (name, code) in enumerate(EXITS.items(), start=1):
            self.assertIn(f"stage {index}/6 {name}: exit-on-fail={code}", result.stdout)
        self.assertIn("preflight 1 lock", result.stdout)
        self.assertIn("preflight 2 disk", result.stdout)
        self.assertIn("preflight 3 docker", result.stdout)
        self.assertEqual(self.calls(), [])
        self.assertFalse(self.target_dir.exists())
        self.assertFalse((self.runtime / "run-records.lock").exists())
        self.assertEqual(FakeTelegram.calls, [])

    # --- acceptance: real TEST run writes a complete report ----------------
    def test_test_run_writes_complete_valid_report(self):
        result = self.run_script("--target", "TEST")
        self.assertEqual(result.returncode, 0, result.stderr)
        report = self.report()
        self.assertEqual([stage["name"] for stage in report["stages"]], list(STAGES))
        self.assertEqual(report["mode"], "test")
        self.assertEqual(report["overall_status"], "warn")
        self.assertFalse(report["notify_failed"])
        statuses = {stage["name"]: stage["status"] for stage in report["stages"]}
        self.assertEqual(statuses, {"sync": "ok", "adoption": "ok", "portal": "warn", "extract": "ok",
                                    "outputs": "ok", "notify": "ok"})
        for stage in report["stages"]:
            self.assertIsNotNone(stage["duration_seconds"], stage["name"])
        self.assertEqual(report["new_data"], {"documents": 4, "pages": 21,
                                              "extracted_units": 140, "portal_releases": 1,
                                              "request_status_changes": 0})
        self.assertEqual(report["review_required_count"], 2)
        needs = {(item["code"], item["stage"]): item for item in report["needs_g"]}
        # Phase 1: documents needing OCR are counted, never dropped.
        self.assertEqual(needs[("AWAITING_OCR", "extract")]["count"], 2)
        self.assertEqual(self.stage(report, "extract")["counts"]["skipped"], 2)
        # Every stub stage marks itself, so a stub run cannot pass as coverage.
        for name in STAGES[:-1]:
            self.assertEqual(needs[("STUB_STAGE_BACKEND", name)]["severity"], "info")
        self.assertEqual(len(FakeTelegram.calls), 1)
        message = FakeTelegram.calls[0][1]
        self.assertIn("completed+with+warnings", message)
        self.assertNotIn("failed", message)
        text = sent_text(FakeTelegram.calls[0])
        self.assertIn(f"records run {report['run_id']} (test) completed with warnings", text)
        self.assertTrue(text.endswith("\n" + STUB_COVERAGE_LINE), text)
        assert_metadata_only(self, text, report)
        self.assertEqual(self.alerts(), [])
        self.assertIn("docker ready after 1/3 attempts", self.log())

    def test_scheduled_flag_on_test_target_still_reports_test_mode(self):
        result = self.run_script("--scheduled")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.report()["mode"], "test")

    # --- per-stage exit codes ----------------------------------------------
    def test_failed_stage_sets_its_exit_code_and_skips_downstream(self):
        self.stage_spec("adoption").update(exit_code=4, emit="none")
        self.write_fixture()
        result = self.run_script()
        self.assertEqual(result.returncode, 12, result.stderr)
        report = self.report()
        adoption = self.stage(report, "adoption")
        self.assertEqual((adoption["status"], adoption["error_code"]), ("fail", "STAGE_EXIT_4"))
        for name in ("portal", "extract", "outputs"):
            stage = self.stage(report, name)
            self.assertEqual((stage["status"], stage["error_code"], stage["duration_seconds"]),
                             ("skipped", "UPSTREAM_FAILED", None))
        self.assertEqual(report["overall_status"], "fail")
        self.assertEqual(self.stage(report, "notify")["status"], "ok")
        self.assertIn("failed+at+stage+adoption", FakeTelegram.calls[0][1])
        self.assertIn("exit+12", FakeTelegram.calls[0][1])

    def test_continue_stage_failure_runs_downstream_and_keeps_exit_code(self):
        self.stage_spec("portal").update(
            exit_code=1, result={"status": "fail", "error_code": "PORTAL_HTTP_404",
                                 "counts": {"input": 1, "output": 0, "failed": 1, "skipped": 0}})
        self.write_fixture()
        result = self.run_script()
        self.assertEqual(result.returncode, 13, result.stderr)
        report = self.report()
        self.assertEqual(self.stage(report, "portal")["error_code"], "PORTAL_HTTP_404")
        self.assertEqual(self.stage(report, "extract")["status"], "ok")
        self.assertEqual(self.stage(report, "outputs")["status"], "ok")

    def test_each_work_stage_maps_to_its_exit_code(self):
        for text in (RUNTIME / "run-records.sh.in", RUNTIME / "README.md"):  # what the operator reads is the same table
            listed = text.read_text(encoding="utf-8").split("first failed work stage", 1)[1].split(")", 1)[0]
            self.assertEqual({name: int(code) for code, name in re.findall(r"\b(1\d) ([a-z]+)\b(?! are)", listed) if name in STAGES},
                             EXITS, text.name)
        self.assertEqual(tuple(EXITS), STAGES[:-1])
        for name, code in EXITS.items():
            with self.subTest(stage=name):
                shutil.rmtree(self.target_dir, ignore_errors=True)
                FakeTelegram.calls.clear()
                self.fixture = json.loads(SYNTHETIC_FIXTURE.read_text())
                self.stage_spec(name).update(emit="invalid")
                self.write_fixture()
                result = self.run_script()
                self.assertEqual(result.returncode, code, result.stderr)
                stage = self.stage(self.report(), name)
                self.assertEqual(stage["error_code"], "STAGE_RESULT_INVALID")
                self.assertIn(f"failed at stage {name} (STAGE_RESULT_INVALID, exit {code})", sent_text(FakeTelegram.calls[0]))

    def test_stage_timeout_is_bounded_and_reported(self):
        self.stage_spec("extract").update(sleep_seconds=30)
        self.write_fixture()
        config_path = self.runtime / "targets" / "TEST.json"
        config = json.loads(config_path.read_text())
        config["stages"][3]["timeout_seconds"] = 1
        config_path.write_text(json.dumps(config))
        started = time.monotonic()
        result = self.run_script()
        self.assertLess(time.monotonic() - started, 20)
        self.assertEqual(result.returncode, 14, result.stderr)
        self.assertEqual(self.stage(self.report(), "extract")["error_code"], "STAGE_TIMEOUT")

    def test_run_budget_deadline_stops_work(self):
        self.render(RUN_BUDGET_SECONDS="40", DOCKER_WAIT_DEADLINE="2")
        self.stage_spec("adoption").update(sleep_seconds=60)
        self.write_fixture()
        started = time.monotonic()
        result = self.run_script()
        self.assertLess(time.monotonic() - started, 60)
        self.assertEqual(result.returncode, 12, result.stderr)
        report = self.report()
        self.assertEqual(self.stage(report, "adoption")["error_code"], "RUN_DEADLINE_REACHED")
        self.assertEqual(self.stage(report, "portal")["status"], "skipped")

    # --- overlap lock --------------------------------------------------------
    def test_lock_held_skips_slot_without_any_work(self):
        with open(self.runtime / "run-records.lock", "a") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            result = self.run_script()
        self.assertEqual(result.returncode, 73, result.stderr)
        self.assertEqual(self.calls(), [])
        self.assertFalse((self.target_dir / "run-report.json").exists())
        self.assertEqual(list((self.target_dir / "reports").iterdir()), [])
        [skip] = self.alerts("run-skipped")
        data = json.loads(skip.read_text())
        self.assertEqual((data["kind"], data["target"]), ("lock_held", "TEST"))
        self.assertRegex(data["run_id"], r"^run_[0-9]{8}T[0-9]{6}Z_[0-9a-f]{8}$")
        self.assertIn("skipped: another records run holds the lock", self.log())
        self.assertEqual(FakeTelegram.calls, [])

    def test_overlapping_runs_one_skips(self):
        self.stage_spec("sync").update(sleep_seconds=3)
        self.write_fixture()
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "RECORDS_NOTIFY_API_BASE": self.api}
        first = subprocess.Popen(["/bin/sh", str(self.script), "--target", "TEST"], env=env,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            deadline = time.monotonic() + 60  # the holder is ready once its docker preflight call is recorded, which follows lock acquisition
            while "info" not in self.calls():  # calls() is empty until the file exists
                self.assertIsNone(first.poll(), "first run ended before it was observed holding the lock")
                self.assertLess(time.monotonic(), deadline, "first run never reached its lock-holding preflight")
                time.sleep(0.05)
            second = self.run_script()
        finally:
            first_rc = first.wait(timeout=60)
        self.assertEqual(second.returncode, 73)
        self.assertEqual(first_rc, 0)
        self.assertEqual(len(self.alerts("run-skipped")), 1)
        self.assertEqual(len(list((self.target_dir / "reports").glob("run_*.json"))), 1)

    # --- usage and configuration ---------------------------------------------
    def test_usage_errors_exit_64(self):
        for args in (["--bogus"], ["--target"], ["--target", "test"], ["--target", "../X"]):
            with self.subTest(args=args):
                self.assertEqual(self.run_script(*args).returncode, 64)
        self.assertEqual(self.calls(), [])

    def test_bare_invocation_refuses_target_required(self):
        for args in ([], ["--dry-run"], ["--scheduled"]):
            with self.subTest(args=args):
                result = self.run_bare(*args)
                self.assertEqual(result.returncode, 64)
                self.assertIn("TARGET_REQUIRED", result.stderr)
        self.assertEqual(self.calls(), [])

    def test_unknown_target_refuses_78_with_receipt(self):
        result = self.run_script("--target", "NOPE")
        self.assertEqual(result.returncode, 78)
        self.assertIn("TARGET_CONFIG_MISSING", (self.runtime / "preflight-refusals.log").read_text())
        self.assertEqual(self.calls(), [])

    def test_invalid_stage_plan_writes_report_and_exits_78(self):
        (self.runtime / "targets" / "TEST.json").write_text('{"target_config_version": 1}')
        result = self.run_script()
        self.assertEqual(result.returncode, 78)
        report = self.report()
        self.assertEqual(self.stage(report, "sync")["error_code"], "TARGET_CONFIG_INVALID")
        self.assertEqual(self.calls(), [])
        self.assertIn("target+stage+plan+invalid", FakeTelegram.calls[0][1])


class RobustnessTests(RuntimeHarness):
    """Plan T10 regressions (Oct 16/17), on top of the T11 report."""

    def test_docker_down_retries_then_fails_cleanly(self):
        (self.state / "up-after").write_text("999\n")
        result = self.run_script()
        self.assertEqual(result.returncode, 75)
        self.assertIn("not ready after 3/3 attempts", result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(sum(c == "info" for c in self.calls()), 3)
        report = self.report()
        sync = self.stage(report, "sync")
        self.assertEqual((sync["status"], sync["error_code"]), ("fail", "DOCKER_UNAVAILABLE"))
        self.assertTrue(all(self.stage(report, name)["status"] == "skipped"
                            for name in STAGES[1:-1]))
        self.assertEqual(report["needs_g"], [{"code": "DOCKER_UNAVAILABLE", "stage": "sync",
                                              "severity": "blocking", "count": 1}])
        self.assertIn("Docker", FakeTelegram.calls[0][1])
        text = sent_text(FakeTelegram.calls[0])
        self.assertIn(f"records run {report['run_id']} ({report['mode']}) could not start", text)
        self.assertNotIn("Coverage:", text)
        assert_metadata_only(self, text, report)
        self.assertEqual(self.log().count("retrying"), 2)

    def test_docker_comes_up_within_bound(self):
        (self.state / "up-after").write_text("3\n")
        result = self.run_script()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("docker ready after 3/3 attempts", self.log())
        self.assertEqual(self.stage(self.report(), "outputs")["status"], "ok")

    def test_docker_down_and_telegram_down_still_exit_75(self):
        (self.state / "up-after").write_text("999\n")
        result = self.run_script(api=f"http://127.0.0.1:{free_port()}")
        self.assertEqual(result.returncode, 75)
        self.assertTrue(self.report()["notify_failed"])
        self.assertEqual(len(self.alerts()), 1)

    def test_bad_telegram_token_run_completes_and_flags_notify_failed(self):
        self.env_file.write_text("TELEGRAM_BOT_TOKEN=999:WRONG\nTELEGRAM_HOME_CHANNEL=-100\n")
        result = self.run_script()
        self.assertEqual(result.returncode, 0, result.stderr)
        report = self.report()
        self.assertTrue(report["notify_failed"])
        self.assertEqual(self.stage(report, "notify")["error_code"], "NOTIFY_HTTP_401")
        self.assertEqual(self.stage(report, "outputs")["status"], "ok")
        [alert] = self.alerts()
        data = json.loads(alert.read_text())
        self.assertEqual((data["kind"], data["reason"], data["run_exit_code"]),
                         ("notify_failed", "http_401", 0))
        self.assertIn("notify: FAILED reason=http_401", self.log())
        for path in [alert, self.target_dir / "run-report.json",
                     self.target_dir / "run-records.log"]:
            self.assertNotIn("WRONG", path.read_text())
        self.assertNotIn("WRONG", result.stderr)

    def test_telegram_unreachable_is_non_fatal(self):
        result = self.run_script(api=f"http://127.0.0.1:{free_port()}")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.stage(self.report(), "notify")["error_code"],
                         "NOTIFY_NETWORK_UNREACHABLE")
        self.assertEqual(len(self.alerts()), 1)

    def test_missing_credentials_is_non_fatal(self):
        self.env_file.unlink()
        result = self.run_script()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.stage(self.report(), "notify")["error_code"],
                         "NOTIFY_MISSING_CREDENTIALS")
        self.assertEqual(FakeTelegram.calls, [])

    def test_notify_refuses_non_loopback_override(self):
        result = self.run_script(api="http://example.invalid")
        self.assertEqual(result.returncode, 0)
        self.assertEqual(self.stage(self.report(), "notify")["error_code"],
                         "NOTIFY_API_BASE_NOT_ALLOWED")
        self.assertEqual(FakeTelegram.calls, [])

    def test_notify_helper_missing_writes_fallback_receipts(self):
        self.render(NOTIFY_PY="/nonexistent/notify.py")
        result = self.run_script()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_fallback_receipts("helper_failed", 0)

    def test_notify_helper_crash_preserves_failing_stage_exit(self):
        self.stage_spec("sync").update(exit_code=3, emit="none")
        self.write_fixture()
        self.fake_helper("raise SystemExit(5)\n")
        result = self.run_script()
        self.assertEqual(result.returncode, 10, result.stderr)
        self.assert_fallback_receipts("helper_failed", 10)

    def test_notify_helper_exit_zero_without_outcome_is_detected(self):
        self.fake_helper("raise SystemExit(0)\n")
        result = self.run_script()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_fallback_receipts("helper_no_outcome", 0)

    def test_notify_helper_hang_is_bounded(self):
        self.fake_helper("import time\ntime.sleep(60)\n", NOTIFY_TIMEOUT="1")
        started = time.monotonic()
        result = self.run_script()
        self.assertLess(time.monotonic() - started, 20)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_fallback_receipts("helper_timeout", 0)

    def assert_clean_docker_unavailable(self, result, started):
        self.assertLess(time.monotonic() - started, 20)
        self.assertEqual(result.returncode, 75, result.stderr)
        self.assertEqual(self.stage(self.report(), "sync")["error_code"], "DOCKER_UNAVAILABLE")
        self.assertEqual(len(FakeTelegram.calls), 1)
        self.assert_hang_child_gone()

    def test_hung_docker_info_reaches_docker_unavailable(self):
        (self.state / "hang-info").touch()
        started = time.monotonic()
        result = self.run_script()
        self.assert_clean_docker_unavailable(result, started)
        self.assertEqual(sum(c == "info" for c in self.calls()), 3)

    def test_hung_running_inspect_reaches_docker_unavailable(self):
        (self.state / "hang-inspect-running").touch()
        started = time.monotonic()
        self.assert_clean_docker_unavailable(self.run_script(), started)

    def test_hung_image_inspect_reaches_docker_unavailable(self):
        (self.state / "hang-inspect-image").touch()
        started = time.monotonic()
        result = self.run_script()
        self.assert_clean_docker_unavailable(result, started)
        self.assertIn("timed out", result.stderr)

    def test_overall_docker_deadline_stops_retries_early(self):
        (self.state / "up-after").write_text("999\n")
        self.render(DOCKER_WAIT_ATTEMPTS="50", DOCKER_WAIT_DELAY="1",
                    DOCKER_WAIT_MAX_DELAY="1", DOCKER_WAIT_DEADLINE="3")
        started = time.monotonic()
        result = self.run_script()
        self.assertLess(time.monotonic() - started, 20)
        self.assertEqual(result.returncode, 75)
        self.assertLess(sum(c == "info" for c in self.calls()), 50)
        self.assertIn("readiness deadline 3s reached", result.stderr)

    def test_image_mismatch_refuses_with_78(self):
        (self.state / "image").write_text("sha256:" + "f" * 64 + "\n")
        result = self.run_script()
        self.assertEqual(result.returncode, 78)
        self.assertEqual(self.stage(self.report(), "sync")["error_code"], "IMAGE_MISMATCH")
        self.assertIn("refused+to+start", FakeTelegram.calls[0][1])


class OrchestratorSignalTests(unittest.TestCase):
    def test_sigterm_during_stage_kills_it_and_still_writes_report(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        fixture = tmp / "fixture.json"
        fixture.write_text(json.dumps({"stub_fixture_version": 1,
                                       "stages": {"adoption": {"sleep_seconds": 60}}}))
        template = STUB_TEMPLATE.read_text()
        config = template.replace("@TARGET_NAME@", "TEST").replace(
            "@HOST_PYTHON@", sys.executable).replace("@STUB_FIXTURE@", str(fixture))
        (tmp / "TEST.json").write_text(config)
        report_path = tmp / "report.json"
        now = time.time()
        started_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))
        run_id = "run_" + time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(now)) + "_0badc0de"
        proc = subprocess.Popen(
            [sys.executable, "-B", "-m", "campaign_tool.records.run_orchestrator", "run",
             "--target-config", str(tmp / "TEST.json"), "--run-id", run_id,
             "--started-at", started_at, "--deadline-epoch", str(int(now) + 300),
             "--report", str(report_path), "--work-dir", str(tmp)],
            env={**os.environ, "PYTHONPATH": str(ROOT)})
        time.sleep(2.5)
        proc.send_signal(signal.SIGTERM)
        self.assertEqual(proc.wait(timeout=20), 12)
        report = json.loads(report_path.read_text())
        run_report.validate_run_report(report)
        adoption = next(stage for stage in report["stages"] if stage["name"] == "adoption")
        self.assertEqual(adoption["error_code"], "RUN_INTERRUPTED")
        self.assertEqual(report["stages"][-1]["error_code"], "NOTIFY_PENDING")


# Synthetic stage: forks a same-group child that ignores SIGTERM and keeps
# appending to a marker file. The leader keeps default SIGTERM handling and
# either hangs ("hang") or exits 0 with a valid result ("exit").
TERM_IGNORING_STAGE = r"""
import json, os, signal, sys, time
mode, state = sys.argv[1], sys.argv[2]
pid = os.fork()
if pid == 0:
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    with open(os.path.join(state, "child.pid.tmp"), "w") as fh:
        fh.write(str(os.getpid()))
    os.replace(os.path.join(state, "child.pid.tmp"), os.path.join(state, "child.pid"))
    while True:
        with open(os.path.join(state, "marker"), "a") as fh:
            fh.write("x\n")
        time.sleep(0.05)
while not os.path.exists(os.path.join(state, "child.pid")):
    time.sleep(0.01)
if mode == "hang":
    time.sleep(60)
print(json.dumps({"stage_result_version": 1, "status": "ok",
                  "counts": {"input": 0, "output": 0, "failed": 0, "skipped": 0}}))
sys.stdout.flush()
"""


class StageProcessGroupTests(unittest.TestCase):
    """No stage descendant may outlive its stage (Sol review of d10c1b6)."""

    def setUp(self):
        from campaign_tool.records import run_orchestrator  # noqa: PLC0415
        self.orch = run_orchestrator
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.state = self.tmp / "state"
        self.state.mkdir()
        self.script = self.tmp / "term_ignoring_stage.py"
        self.script.write_text(TERM_IGNORING_STAGE)
        self.addCleanup(self.kill_child_if_alive)

    def child_pid(self):
        path = self.state / "child.pid"
        return int(path.read_text()) if path.exists() else None

    @staticmethod
    def pid_running(pid):
        try:
            stat = Path(f"/proc/{pid}/stat").read_text()
        except (FileNotFoundError, ProcessLookupError):
            return False
        return stat.rsplit(")", 1)[1].split()[0] != "Z"

    def kill_child_if_alive(self):
        pid = self.child_pid()
        if pid and self.pid_running(pid):
            os.kill(pid, signal.SIGKILL)

    def assert_no_survivor_and_no_late_write(self):
        pid = self.child_pid()
        self.assertIsNotNone(pid, "synthetic child never started")
        marker = self.state / "marker"
        size = marker.stat().st_size
        time.sleep(0.6)
        self.assertFalse(self.pid_running(pid), "TERM-ignoring descendant survived")
        self.assertEqual(marker.stat().st_size, size, "late write after stage returned")

    def stage_argv(self, mode):
        return [sys.executable, "-B", str(self.script), mode, str(self.state)]

    def test_timeout_kills_term_ignoring_descendant(self):
        schema = self.orch.load_stage_result_schema()
        status, counts, code, result, _ = self.orch.run_stage(
            self.stage_argv("hang"), 0.5, schema, self.tmp, dict(os.environ))
        self.assertEqual((status, code, result), ("fail", "STAGE_TIMEOUT", None))
        self.assertEqual(counts, self.orch.zero_counts())
        self.assert_no_survivor_and_no_late_write()

    def test_descendant_left_after_normal_exit_is_killed_and_fails_stage(self):
        schema = self.orch.load_stage_result_schema()
        status, _, code, result, _ = self.orch.run_stage(
            self.stage_argv("exit"), 30, schema, self.tmp, dict(os.environ))
        self.assertEqual((status, code, result), ("fail", "STAGE_LEFT_PROCESSES", None))
        self.assert_no_survivor_and_no_late_write()

    def test_sigterm_kills_term_ignoring_descendant_and_still_writes_report(self):
        config = json.loads(STUB_TEMPLATE.read_text().replace("@TARGET_NAME@", "TEST")
                            .replace("@HOST_PYTHON@", sys.executable)
                            .replace("@STUB_FIXTURE@", str(SYNTHETIC_FIXTURE)))
        config["stages"][1]["argv"] = self.stage_argv("hang")
        (self.tmp / "TEST.json").write_text(json.dumps(config))
        report_path = self.tmp / "report.json"
        now = time.time()
        started_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))
        run_id = "run_" + time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(now)) + "_0badc0de"
        proc = subprocess.Popen(
            [sys.executable, "-B", "-m", "campaign_tool.records.run_orchestrator", "run",
             "--target-config", str(self.tmp / "TEST.json"), "--run-id", run_id,
             "--started-at", started_at, "--deadline-epoch", str(int(now) + 300),
             "--report", str(report_path), "--work-dir", str(self.tmp)],
            env={**os.environ, "PYTHONPATH": str(ROOT)})
        self.addCleanup(lambda: proc.poll() is None and proc.kill())
        deadline = time.monotonic() + 20
        while self.child_pid() is None and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertIsNotNone(self.child_pid(), "adoption stage never started")
        proc.send_signal(signal.SIGTERM)
        self.assertEqual(proc.wait(timeout=20), 12)
        self.assert_no_survivor_and_no_late_write()
        report = json.loads(report_path.read_text())
        run_report.validate_run_report(report)
        adoption = next(stage for stage in report["stages"] if stage["name"] == "adoption")
        self.assertEqual(adoption["error_code"], "RUN_INTERRUPTED")
        self.assertEqual(report["stages"][-1]["error_code"], "NOTIFY_PENDING")


class ComposeTests(unittest.TestCase):
    """notify.compose(): mode after the run id, coverage line on non-preflight messages."""

    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location("records_runtime_notify",
                                                      RUNTIME / "notify.py")
        cls.notify = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.notify)
        cls.cases = {case["name"]: case
                     for case in json.loads(COVERAGE_FIXTURE.read_text(encoding="utf-8"))}

    def compose(self, name, exit_code=0):
        case = self.cases[name]
        report = case["report"]
        run_report.validate_run_report(report)
        text = self.notify.compose(report, "Synthetic", exit_code)
        assert_metadata_only(self, text, report)
        return report, text, case["expected"]["line"]

    def test_completed_message_has_mode_and_coverage_line(self):
        report, text, line = self.compose("b_adoption_skipped_not_configured")
        self.assertEqual(report["overall_status"], "ok")
        self.assertEqual(text, f"Synthetic: records run {report['run_id']} (manual) completed. "
                               f"Details are in the private run report. Needs G: 2 item(s).\n"
                               f"{line}")

    def test_warned_message_has_mode_and_coverage_line(self):
        report, text, line = self.compose("a_live_shaped_scheduled_run")
        self.assertEqual(report["overall_status"], "warn")
        self.assertTrue(text.startswith(f"Synthetic: records run {report['run_id']} (scheduled) "
                                        f"completed with warnings (portal PORTAL_HTTP_404)."), text)
        self.assertTrue(text.endswith("\n" + line), text)
        self.assertEqual(text.count("Coverage:"), 1)

    def test_failed_message_has_mode_and_coverage_line(self):
        report, text, line = self.compose("c_portal_and_extract_fail", exit_code=13)
        self.assertEqual(report["overall_status"], "fail")
        self.assertTrue(text.startswith(f"Synthetic: records run {report['run_id']} (scheduled) "
                                        f"failed at stage portal (PORTAL_INTAKE_FAILED, exit 13)."),
                        text)
        self.assertTrue(text.endswith("\n" + line), text)

    def test_stub_message_marks_stub(self):
        _, text, line = self.compose("d_stub_run")
        self.assertEqual(line, STUB_COVERAGE_LINE)
        self.assertTrue(text.endswith("\n" + STUB_COVERAGE_LINE), text)

    def test_preflight_refusals_carry_mode_but_no_coverage_line(self):
        base = self.cases["a_live_shaped_scheduled_run"]["report"]
        for code in self.notify.PREFLIGHT_MESSAGES:
            for mode in ("scheduled", "manual", "test"):
                with self.subTest(code=code, mode=mode):
                    report = json.loads(json.dumps(base))
                    report["mode"] = mode
                    report["overall_status"] = "fail"
                    for stage in report["stages"][:-1]:
                        stage.update(status="skipped", counts={"input": 0, "output": 0,
                                                               "failed": 0, "skipped": 0},
                                     duration_seconds=None, error_code="UPSTREAM_FAILED")
                        stage.pop("outcomes", None)
                    report["stages"][0].update(status="fail", duration_seconds=1.0,
                                               error_code=code,
                                               counts={"input": 0, "output": 0, "failed": 1,
                                                       "skipped": 0})
                    report["needs_g"] = [{"code": code, "stage": "sync",
                                          "severity": "blocking", "count": 1}]
                    run_report.validate_run_report(report)
                    text = self.notify.compose(report, "Synthetic", 75)
                    self.assertIn(f"records run {report['run_id']} ({mode}) ", text)
                    self.assertNotIn("Coverage:", text)
                    self.assertNotIn("\n", text)
                    assert_metadata_only(self, text, report)


class RendererTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        spec = importlib.util.spec_from_file_location("records_runtime_render",
                                                      RUNTIME / "render.py")
        self.render = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.render)
        self.values = {
            "RELEASE_COMMIT": "b" * 40, "ENGINE_DIR": "/srv/engine", "DOCKER": "/usr/bin/docker",
            "TIMEOUT": "/usr/bin/timeout", "FLOCK": "/usr/bin/flock", "CONTAINER": "records",
            "EXPECTED_IMAGE": FAKE_IMAGE, "RUN_UID": "1000", "RUNTIME_DIR": "/srv/runtime",
            "HOST_PYTHON": "/usr/bin/python3", "NOTIFY_PY": "/srv/engine/notify.py",
            "NOTIFY_ENV_FILE": "/srv/notify.env", "NOTIFY_LABEL": "Records",
            "DOCKER_WAIT_ATTEMPTS": "12", "DOCKER_WAIT_DELAY": "5",
            "DOCKER_WAIT_MAX_DELAY": "60", "DOCKER_CMD_TIMEOUT": "20",
            "DOCKER_WAIT_DEADLINE": "600", "NOTIFY_TIMEOUT": "60",
            "RUN_BUDGET_SECONDS": "2640", "DEFAULT_TARGET": "TEST",
            "SCHEDULED_TARGET": "TEST", "RUN_RECORDS_SH": "/srv/runtime/run-records.sh",
            "RECORDS_DROP_DIR": "/srv/records-drop",
            "STUB_FIXTURE": "/srv/fixture.json", "MIN_FREE_BYTES": "2147483648",
            "RECORDS_ROOT": "/srv/records-root",
        }
        self.targets = [("TEST", str(STUB_TEMPLATE))]

    def do_render(self, values=None, targets=None, out=None):
        return self.render.render(values or self.values, targets or self.targets,
                                  out or self.tmp / "out")

    def test_suggested_values_render_weekday_twice_daily_pacific_slots(self):
        written = self.do_render()
        self.assertEqual(sorted(written), ["mail-arrival-stamp.sh", "records-arrival.path", "records-arrival.service",
                                           "records-health.service", "records-health.timer",
                                           "records-run.service", "records-run.timer",
                                           "run-records.sh", "targets/TEST.json"])
        out = self.tmp / "out"
        timer = (out / "records-run.timer").read_text()
        self.assertEqual([line for line in timer.splitlines() if line.startswith("OnCalendar=")],
                         ["OnCalendar=Mon..Fri *-*-* 07:00:00 America/Los_Angeles",
                          "OnCalendar=Mon..Fri *-*-* 15:00:00 America/Los_Angeles"])
        self.assertIn("\nPersistent=true\n", timer)
        service = (out / "records-run.service").read_text()
        self.assertIn("ExecStart=/bin/sh /srv/runtime/run-records.sh --target TEST --scheduled",
                      service)
        self.assertEqual(stat.S_IMODE((out / "run-records.sh").stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE((out / "targets" / "TEST.json").stat().st_mode), 0o600)
        for path in out.rglob("*"):
            if path.is_file():
                self.assertIsNone(re.search(r"@[A-Z_]+@", path.read_text()), path.name)

    @property
    def backup_values(self):
        return {**self.values, "RECORDS_ROOT": "/srv/project/processing-v1", "CONTAINER_PROJECT_DIR": "/c/project",
                "CONTAINER_USER": "records", "CONTAINER_ENGINE_DIR": "/srv/engine", "CONTAINER_PYTHON": "/usr/bin/python3",
                "ANALYSIS_ROOT": "/srv/analysis", "DECISIONS_DIR": "/srv/decisions", "CONSOLE_EXPORT_DIR": "/srv/export",
                "BACKUP_DIR": "/c/backups", "BACKUP_HOST_DIR": "/srv/backups"}

    def test_backup_check_units_render_only_with_backup_dir(self):
        panel = {**self.backup_values, "console_port": "8790", "console_export_root": "/srv/export"}
        self.values = {key: value for key, value in panel.items() if not key.startswith("BACKUP_")}
        self.do_render(out=self.tmp / "plain")
        written = self.do_render(values=panel, out=self.tmp / "with")
        plain, with_dir = self.tmp / "plain", self.tmp / "with"
        self.assertFalse(list(plain.glob("records-backup-check.*")))
        self.assertEqual({"records-backup-check.service", "records-backup-check.timer"},
                         set(written) - {p.relative_to(plain).as_posix() for p in plain.rglob("*") if p.is_file()})
        for path in plain.rglob("*"):
            if path.is_file():
                more = b" --backup-alerts-dir /srv/runtime/backup\n" if path.name == "records-console.service" else b"\n"
                self.assertEqual(path.read_bytes().replace(b"--actor G\n", b"--actor G" + more),
                                 (with_dir / path.relative_to(plain)).read_bytes(), path.name)
        timer = (with_dir / "records-backup-check.timer").read_text().splitlines()
        self.assertIn("OnCalendar=*-*-* 06:10", timer)
        self.assertIn("Persistent=true", timer)
        for path in with_dir.glob("records-backup-check.*"):
            self.assertIsNone(re.search(r"@[A-Z_]+@", path.read_text()), path.name)

    def test_a_backup_value_that_is_missing_or_does_not_fit_is_refused_by_name(self):
        """The line itself runs in tests/records/test_daily_backup.py."""
        self.do_render(values={**self.backup_values, "BACKUP_ROOTS": "/srv/r1:/c/r1,/srv/r2:/c/r2"}, out=self.tmp / "good")
        cases = [(key, None) for key in ("ANALYSIS_ROOT", "BACKUP_HOST_DIR", "CONTAINER_PROJECT_DIR", "CONTAINER_PYTHON", "CONTAINER_USER",
                                         "DECISIONS_DIR", "DOCKER", "ENGINE_DIR", "EXPECTED_IMAGE", "MIN_FREE_BYTES", "RECORDS_ROOT")]
        cases += [(key, bad) for key in self.render.BACKUP_PATHS for bad in ("relative", "/", "/a,b", "/a:b", "/a/../b", "/a/")]
        cases += [("BACKUP_ROOTS", bad) for bad in ("/srv/r1", "/srv/r1:/c/r1:/x", "/srv/r1:c", "/srv/r1:/c/r1,", ":")]
        cases += [("RECORDS_ROOT", "/srv/project/records"), ("RECORDS_ROOT", "/processing-v1"), ("BACKUP_HOST_DIR", "/srv/project/backups"),
                  ("BACKUP_HOST_DIR", "/srv"), ("BACKUP_DIR", "/c/project/backups"), ("DECISIONS_DIR", "/c/project/decisions"),
                  ("DECISIONS_DIR", "/srv/analysis/.analysis"), ("ANALYSIS_ROOT", "/c/project"), ("BACKUP_ROOTS", "/srv/r1:/c/project/r1"),
                  ("BACKUP_ROOTS", "/srv/r1:/c"), ("BACKUP_FLOOR", "1"), ("BACKUP_PROJECT", "/srv"), ("BACKUP_ROOT_MOUNTS", "/srv")]
        for index, (key, bad) in enumerate(cases):
            with self.subTest(key=key, value=bad):
                values = {**self.backup_values, key: bad}
                if bad is None:
                    del values[key]
                with self.assertRaisesRegex(self.render.RenderError, r"\b(%s|BACKUP_HOST_DIR)\b" % key if bad == "/processing-v1" else r"\b%s\b" % key):
                    self.do_render(values=values, out=self.tmp / str(index))
                self.assertFalse((self.tmp / str(index)).exists())
        for key in ("BACKUP_HOST_DIR", "BACKUP_ROOTS"):  # without BACKUP_DIR they mean nothing
            with self.assertRaisesRegex(self.render.RenderError, key):
                self.do_render(values={**self.values, key: "/srv/backups"}, out=self.tmp / key)

    def test_the_sender_renders_only_with_its_switch_and_changes_no_other_file(self):
        values = {key: value for key, value in self.backup_values.items() if not key.startswith("BACKUP_")}
        values.update(WRITER_LEASE="/srv/shared/writer.lease", CONTAINER_WRITER_LEASE="/c/shared/writer.lease")
        self.do_render(values=values, out=self.tmp / "plain")
        written = self.do_render(values={**values, "SEND_SWITCH": "/srv/decisions/SEND-ON"}, out=self.tmp / "with")
        plain, with_dir = self.tmp / "plain", self.tmp / "with"
        old = {p.relative_to(plain).as_posix(): p.read_bytes() for p in plain.rglob("*") if p.is_file()}
        self.assertEqual(set(written) - set(old), {"records-letter-send.service", "records-letter-send.timer"})
        self.assertEqual(old, {name: (with_dir / name).read_bytes() for name in old})
        unit = (with_dir / "records-letter-send.service").read_text()
        self.assertIn("\nConditionPathExists=/srv/decisions/SEND-ON\n", unit)
        words = unit.partition("\nExecStart=")[2].partition("\n#")[0].replace("\\\n", " ").split()
        self.assertEqual(words[words.index("campaign_tool.records.letter_send") + 1:words.index("--")], ["--decisions-dir", "/srv/decisions"])
        self.assertEqual(words[-4:], ["campaign_tool.records", "mail-send", "--project", "/c/project"])
        self.assertIn("RECORDS_WRITER_LEASE=/c/shared/writer.lease", words)
        for key, bad in (("SEND_SWITCH", "/srv/other/SEND-ON"), ("SEND_SWITCH", "/srv/decisions/SEND-ON/"), ("DECISIONS_DIR", None),
                         ("CONTAINER_WRITER_LEASE", None), ("CONTAINER_USER", None)):
            wrong = {**values, "SEND_SWITCH": "/srv/decisions/SEND-ON", key: bad}
            with self.subTest(key=key, value=bad), self.assertRaises(self.render.RenderError):
                self.do_render(values={k: v for k, v in wrong.items() if v is not None}, out=self.tmp / "bad")
            self.assertFalse((self.tmp / "bad").exists())

    def test_analysis_kit_renders_only_with_analysis_root_and_leaves_the_rest_byte_identical(self):
        self.do_render(out=self.tmp / "plain")
        extra = {"ANALYSIS_ROOT": "/srv/analysis", "CONTAINER_USER": "records", "CONTAINER_ENGINE_DIR": "/srv/engine",
                 "CONTAINER_PYTHON": "/usr/bin/python3", "CONTAINER_PROJECT_DIR": "/srv/project"}
        written = self.do_render(values={**self.values, **extra}, out=self.tmp / "with")
        plain, with_dir = self.tmp / "plain", self.tmp / "with"
        self.assertFalse(list(plain.glob("*analysis*")))
        self.assertEqual({"run-analysis.sh", "records-analysis.service", "records-analysis.timer"},
                         set(written) - {p.relative_to(plain).as_posix() for p in plain.rglob("*") if p.is_file()})
        for path in plain.rglob("*"):
            if path.is_file() and path.name != "records-health.service":
                self.assertEqual(path.read_bytes(), (with_dir / path.relative_to(plain)).read_bytes(), path.name)
        # ANALYSIS-HEALTH-1: the health unit is the one other file that changes; it gains only --analysis-root.
        self.assertEqual((with_dir / "records-health.service").read_text(), (plain / "records-health.service").read_text()
                         .replace("--record-alerts\n", "--record-alerts --analysis-root /srv/analysis\n"))
        timer = (with_dir / "records-analysis.timer").read_text().splitlines()
        for line in ("OnBootSec=10min", "OnUnitActiveSec=15min", "Persistent=false"):
            self.assertIn(line, timer)
        self.assertIn("ExecStart=/bin/sh /srv/runtime/run-analysis.sh",
                      (with_dir / "records-analysis.service").read_text().splitlines())
        self.assertEqual(stat.S_IMODE((with_dir / "run-analysis.sh").stat().st_mode), 0o700)
        for path in with_dir.glob("*analysis*"):
            self.assertIsNone(re.search(r"@[A-Z_]+@", path.read_text()), path.name)
        with self.assertRaises(self.render.RenderError):  # the container values are required with the kit
            self.do_render(values={**self.values, "ANALYSIS_ROOT": "/srv/analysis"}, out=self.tmp / "partial")

    def test_findings_only_cli_requires_analysis_root_and_changes_only_the_cycle(self):
        values = {**self.values, "CONTAINER_USER": "records", "CONTAINER_ENGINE_DIR": "/srv/engine",
                  "CONTAINER_PYTHON": "/usr/bin/python3", "CONTAINER_PROJECT_DIR": "/srv/project"}
        values_path = self.tmp / "values.json"
        values_path.write_text(json.dumps(values))
        out = self.tmp / "findings-only"
        argv = [sys.executable, "-B", str(RUNTIME / "render.py"), "--values", str(values_path),
                "--out", str(out), "--target", f"TEST={STUB_TEMPLATE}", "--analysis-findings-only"]
        refused = subprocess.run(argv, capture_output=True, text=True, check=False)
        self.assertEqual(refused.returncode, 1)
        self.assertIn("requires an analysis root", refused.stderr)
        self.assertFalse(out.exists())

        subprocess.run([*argv, "--analysis-root", "/srv/analysis"], capture_output=True, check=True)
        standard = self.tmp / "standard"
        written = self.do_render(values={**values, "ANALYSIS_ROOT": "/srv/analysis"}, out=standard)
        self.assertEqual({p.relative_to(out).as_posix() for p in out.rglob("*") if p.is_file()}, set(written))
        self.assertEqual([name for name in written if (out / name).read_bytes() != (standard / name).read_bytes()],
                         ["run-analysis.sh"])
        self.assertIn("analysis-packets-import", (standard / "run-analysis.sh").read_text())
        self.assertNotIn("analysis-packets-import", (out / "run-analysis.sh").read_text())

    def test_render_test_and_live_container_targets(self):
        targets = [("TEST", str(RUNTIME / "targets" / "test-container.json.in")),
                   ("LIVE", str(RUNTIME / "targets" / "live-container.json.in"))]
        written = self.do_render(values=self.ocr_container_values(), targets=targets)
        self.assertIn("targets/TEST.json", written)
        self.assertIn("targets/LIVE.json", written)
        out = self.tmp / "out"
        test = json.loads((out / "targets" / "TEST.json").read_text())
        live = json.loads((out / "targets" / "LIVE.json").read_text())
        self.assertEqual((test["target"], test["mode"]), ("TEST", "test"))
        self.assertEqual((live["target"], live["mode"]), ("LIVE", "live"))
        # AUD-DF1: the plans differ only in the TEST sandbox values; the projects never match.
        self.assertEqual({str(p) for p in self.render.plan_projects(test)}, {"/srv/flock-test"})
        self.assertEqual({str(p) for p in self.render.plan_projects(live)}, {"/srv/flock-live"})
        self.assertNotEqual(test["stages"], live["stages"])
        self.assertEqual(self.as_live_ocr(test["stages"]), live["stages"])
        for name in ("TEST", "LIVE"):
            self.assertIsNone(re.search(r"@[A-Z_]+@",
                                        (out / "targets" / f"{name}.json").read_text()), name)

    def test_render_refuses_test_project_overlapping_live(self):
        targets = [("TEST", str(RUNTIME / "targets" / "test-container.json.in")),
                   ("LIVE", str(RUNTIME / "targets" / "live-container.json.in"))]
        cases = {"equal": ("/srv/flock-live", "/srv/flock-live"),
                 "test-inside-live": ("/srv/flock-live/sandbox", "/srv/flock-live"),
                 "live-inside-test": ("/srv/flock-test", "/srv/flock-test/live"),
                 "dot-segment": ("/srv/flock-live/./sandbox", "/srv/flock-live"),
                 "dotdot-wording": ("/srv/flock-test/../flock-live", "/srv/flock-live"),
                 "root": ("/", "/srv/flock-live")}
        for label, (test_dir, live_dir) in cases.items():
            with self.subTest(label):
                out = self.tmp / label
                values = self.ocr_container_values(CONTAINER_PROJECT_DIR_TEST=test_dir,
                                                   CONTAINER_PROJECT_DIR=live_dir)
                with self.assertRaises(self.render.RenderError) as caught:
                    self.do_render(values, targets, out)
                message = str(caught.exception)
                self.assertIn("target TEST", message)
                self.assertIn("live target LIVE", message)
                self.assertNotIn("/srv", message)
                self.assertNotIn("flock", message)
                self.assertFalse(out.exists() and any(out.iterdir()))
        # Component-wise: a sibling sharing a name prefix is not an overlap.
        values = self.ocr_container_values(CONTAINER_PROJECT_DIR_TEST="/srv/flock-live2")
        self.do_render(values, targets, self.tmp / "sibling")

    def test_render_old_values_without_test_keys_fail_closed(self):
        targets = [("TEST", str(RUNTIME / "targets" / "test-container.json.in")),
                   ("LIVE", str(RUNTIME / "targets" / "live-container.json.in"))]
        values = {k: v for k, v in self.ocr_container_values().items() if not k.endswith("_TEST")}
        with self.assertRaisesRegex(self.render.RenderError, r"target TEST: no value for \[") as caught:
            self.do_render(values, targets, self.tmp / "old")
        for key in ("CONTAINER_PROJECT_DIR_TEST", "ADOPTION_CONFIG_TEST", "CONTAINER_APPROVAL_FILE_TEST"):
            self.assertIn(key, str(caught.exception))
        self.assertFalse((self.tmp / "old").exists())

    def test_stage_argv_requires_sandbox_only_for_test_plans(self):
        from campaign_tool.records import run_orchestrator  # noqa: PLC0415
        targets = [("TEST", str(RUNTIME / "targets" / "test-container.json.in")),
                   ("LIVE", str(RUNTIME / "targets" / "live-container.json.in")),
                   ("OCR", str(RUNTIME / "targets" / "live-ocr-vision-container.json.in")),
                   ("MAIL", str(RUNTIME / "targets" / "live-mail-container.json.in"))]
        values = self.ocr_container_values(CONTAINER_OCR_VISION_CONFIG="/srv/vision.json",
                                           CONTAINER_SYNC_SCRIPT="/srv/mail/sync.py")
        self.do_render(values, targets)
        plans = {name: json.loads((self.tmp / "out" / "targets" / f"{name}.json").read_text())
                 for name, _ in targets}
        self.do_render(out=self.tmp / "stub")  # stub.json.in: mode test, stub backend argv
        stub = json.loads((self.tmp / "stub" / "targets" / "TEST.json").read_text())
        for name, plan in (*plans.items(), ("STUB", stub)):
            for entry in plan["stages"]:
                with self.subTest(name, stage=entry["name"]):
                    argv = run_orchestrator.stage_argv(plan, entry)
                    expected = entry["argv"] + (["--require-sandbox"] if name == "TEST" else [])
                    self.assertEqual(argv, expected)
                    self.assertEqual(argv.count("--require-sandbox"), int(name == "TEST"))
        entry = dict(plans["TEST"]["stages"][0])
        entry["argv"] = [*entry["argv"], "--require-sandbox"]
        self.assertEqual(run_orchestrator.stage_argv(plans["TEST"], entry), entry["argv"])
        run_orchestrator.validate_target_config(plans["TEST"])

    def test_live_mail_render_requires_safe_script_and_leaves_test_offline(self):
        template = RUNTIME / "targets" / "live-mail-container.json.in"
        targets = [("TEST", str(RUNTIME / "targets" / "test-container.json.in")),
                   ("LIVE", str(template))]
        for label, script in (("missing", None), ("relative", "sync.py"),
                              ("unsafe", "/srv/sync.py;false")):
            with self.subTest(label):
                values = self.ocr_container_values()
                if script is not None:
                    values["CONTAINER_SYNC_SCRIPT"] = script
                with self.assertRaises(self.render.RenderError):
                    self.do_render(values, targets, self.tmp / label)
        out = self.tmp / "mail"
        values = self.ocr_container_values(CONTAINER_SYNC_SCRIPT="/srv/mail/sync.py")
        self.do_render(values, targets, out)
        test = json.loads((out / "targets/TEST.json").read_text())
        live = json.loads((out / "targets/LIVE.json").read_text())
        self.assertNotIn("--sync-script", test["stages"][0]["argv"])
        self.assertEqual(live["stages"][0]["argv"][-2:],
                         ["--sync-script", "/srv/mail/sync.py"])
        self.assertEqual(self.as_live_ocr(test["stages"])[1:], live["stages"][1:])
        self.assertEqual(live["stages"][0]["on_fail"], "stop")

    def as_live_ocr(self, test_stages):
        """DOC-1: a rendered TEST plan mapped to LIVE, with exactly the tesseract OCR extract tail."""
        stages = as_live(test_stages)
        extract = stages[3]
        head = extract["argv"][:extract["argv"].index("--timeout")]
        self.assertEqual(head[-3:], ["extract", "--project", "/srv/flock-live"])
        self.assertEqual(extract, {"name": "extract", "timeout_seconds": 600, "on_fail": "stop", "argv": head + [
            "--timeout", "590", "--run-id", "{run_id}", "--max-documents", "200", "--document-timeout", "120"]})
        stages[3] = {"name": "extract", "timeout_seconds": 1500, "on_fail": "stop", "argv": head + [
            "--timeout", "1490", "--run-id", "{run_id}", "--max-documents", "20", "--document-timeout", "1200",
            "--ocr-page-timeout", "180", "--ocr"]}
        return stages

    # ---- Phase 2 (T6-plan) OCR-enabled LIVE stage plans ----

    def ocr_container_values(self, **extra):
        """Synthetic container values (placeholder paths only) for TEST + an OCR LIVE plan."""
        return {**{k: v for k, v in self.values.items() if k != "STUB_FIXTURE"},
                "CONTAINER_USER": "0", "CONTAINER_ENGINE_DIR": "/opt/flock-engine",
                "CONTAINER_PYTHON": "/opt/campaign-tool/venv/bin/python",
                "CONTAINER_PROJECT_DIR": "/srv/flock-live",
                "CONTAINER_APPROVAL_FILE": "/srv/flock-live/approval.json",
                "ADOPTION_CONFIG": "/srv/flock-live/adoption.json",
                "CONTAINER_PROJECT_DIR_TEST": "/srv/flock-test",
                "CONTAINER_APPROVAL_FILE_TEST": "/srv/flock-test/approval.json",
                "ADOPTION_CONFIG_TEST": "/srv/flock-test/adoption.json",
                "SCHEDULED_TARGET": "LIVE", **extra}

    def render_ocr_plan(self, template, values, out=None):
        out = out or self.tmp / "out"
        targets = [("TEST", str(RUNTIME / "targets" / "test-container.json.in")),
                   ("LIVE", str(RUNTIME / "targets" / template))]
        written = self.do_render(values=values, targets=targets, out=out)
        self.assertIn("targets/LIVE.json", written)
        text = (out / "targets" / "LIVE.json").read_text()
        self.assertIsNone(re.search(r"@[A-Z_]+@", text))
        self.assertEqual(stat.S_IMODE((out / "targets" / "LIVE.json").stat().st_mode), 0o600)
        return json.loads(text)

    def run_rendered_extract(self, argv, tools):
        """Run the rendered extract argv's adapter arguments through run_stages.main."""
        from unittest import mock  # noqa: PLC0415
        from campaign_tool.records import run_stages  # noqa: PLC0415
        adapter = argv[argv.index("campaign_tool.records.run_stages") + 1:]
        project = self.tmp / "project"
        project.mkdir(exist_ok=True)
        adapter[adapter.index("--project") + 1] = str(project)
        out = io.StringIO()
        with mock.patch("campaign_tool.records.run.local_ocr_tools", return_value=tools), \
                contextlib.redirect_stdout(out):
            code = run_stages.main(adapter)
        return code, json.loads(out.getvalue())

    def test_phase1_container_templates_are_unchanged(self):
        # T6-plan must leave the Phase 1 plans byte-identical (sha256 at origin/main 4750f69).
        for name, digest in PHASE1_TEMPLATE_SHA256.items():
            data = (RUNTIME / "targets" / name).read_bytes()
            self.assertEqual(hashlib.sha256(data).hexdigest(), digest, name)

    def test_render_live_ocr_targets_with_exact_extract_limits(self):
        # The Phase 1 LIVE plan rendered with the same values: every non-extract stage matches it.
        phase1 = {stage["name"]: stage for stage in self.render_ocr_plan(
            "live-container.json.in", self.ocr_container_values(), out=self.tmp / "out-phase1")["stages"]}
        # T6-timeout B: document budget 1200 s, page children 180 s, vision children 300 s.
        cases = (("live-ocr-container.json.in", {}, ["--ocr"]),
                 ("live-ocr-vision-container.json.in",
                  {"CONTAINER_OCR_VISION_CONFIG": "/srv/flock-live/vision.json"},
                  ["--ocr-vision-timeout", "300", "--ocr", "--ocr-vision-config", "/srv/flock-live/vision.json"]))
        for index, (template, extra, ocr_flags) in enumerate(cases):
            with self.subTest(template):
                plan = self.render_ocr_plan(template, self.ocr_container_values(**extra),
                                            out=self.tmp / f"out-{index}")
                self.assertEqual((plan["target"], plan["mode"]), ("LIVE", "live"))
                self.assertEqual(self.render.run_orchestrator.report_mode(plan, False), "manual")
                self.assertEqual(self.render.run_orchestrator.report_mode(plan, True), "scheduled")
                stages = {stage["name"]: stage for stage in plan["stages"]}
                self.assertEqual(list(stages), list(phase1))
                extract = stages.pop("extract")
                self.assertEqual(extract["argv"], phase1["extract"]["argv"][:11] + [
                    "extract", "--project", "/srv/flock-live", "--timeout", "1490",
                    "--run-id", "{run_id}", "--max-documents", "20",
                    "--document-timeout", "1200", "--ocr-page-timeout", "180", *ocr_flags])
                self.assertEqual((extract["timeout_seconds"], extract["on_fail"]), (1500, "stop"))
                for name, stage in stages.items():
                    self.assertEqual(stage, phase1[name], name)

    def test_rendered_ocr_extract_argv_is_accepted_by_run_stages(self):
        # Tesseract-only: no vision file is a valid OCR plan (it reaches the OCR tools check,
        # then the records root), never STAGE_CONFIG_INVALID.
        plan = self.render_ocr_plan("live-ocr-container.json.in", self.ocr_container_values(),
                                    out=self.tmp / "out-ocr")
        argv = next(s["argv"] for s in plan["stages"] if s["name"] == "extract")
        code, line = self.run_rendered_extract(argv, (None, None))
        self.assertEqual((code, line["error_code"]), (1, "EXTRACT_OCR_UNAVAILABLE"))
        code, line = self.run_rendered_extract(argv, ({"tesseract": "/x"}, "sig"))
        self.assertEqual((code, line["error_code"]), (1, "EXTRACT_ROOT_NOT_INITIALIZED"))
        # Vision: the rendered config path reaches the vision loader (absent here: synthetic).
        plan = self.render_ocr_plan("live-ocr-vision-container.json.in",
                                    self.ocr_container_values(
                                        CONTAINER_OCR_VISION_CONFIG="/srv/flock-live/vision.json"),
                                    out=self.tmp / "out-vision")
        argv = next(s["argv"] for s in plan["stages"] if s["name"] == "extract")
        # T6-timeout B: the rendered limits pass run_stages' argument validation as pinned.
        from campaign_tool.records import run_stages  # noqa: PLC0415
        args = run_stages.parser().parse_args(argv[argv.index("campaign_tool.records.run_stages") + 1:])
        self.assertFalse(run_stages.config_invalid(args))
        self.assertEqual((args.timeout, args.document_timeout, args.ocr_page_timeout, args.ocr_vision_timeout,
                          args.ocr, args.ocr_vision_config),
                         (1490, 1200, 180, 300, True, "/srv/flock-live/vision.json"))
        code, line = self.run_rendered_extract(argv, ({"tesseract": "/x"}, "sig"))
        self.assertEqual((code, line["error_code"]), (1, "EXTRACT_OCR_VISION_CONFIG_INVALID"))
        # The vision flag without --ocr stays a stage configuration error.
        without_ocr = [arg for arg in argv if arg != "--ocr"]
        code, line = self.run_rendered_extract(without_ocr, ({"tesseract": "/x"}, "sig"))
        self.assertEqual((code, line["error_code"]), (1, "STAGE_CONFIG_INVALID"))

    def test_live_ocr_vision_requires_a_safe_absolute_vision_config(self):
        template = str(RUNTIME / "targets" / "live-ocr-vision-container.json.in")
        targets = [("TEST", str(RUNTIME / "targets" / "test-container.json.in")), ("LIVE", template)]
        self.assert_refused("no value for ['CONTAINER_OCR_VISION_CONFIG']",
                            values=self.ocr_container_values(), targets=targets)
        for bad, fragment in (("vision.json", "absolute path"), ("/srv/a b.json", "shell-safe"),
                              ("/srv/x;rm", "shell-safe"), ("/srv/$(id)", "shell-safe")):
            with self.subTest(bad):
                self.assert_refused(fragment, targets=targets,
                                    values=self.ocr_container_values(CONTAINER_OCR_VISION_CONFIG=bad))
        # Only the vision plan uses the key: the other plans refuse it as unknown.
        for other in ("live-ocr-container.json.in", "live-container.json.in"):
            with self.subTest(other):
                self.assert_refused("unknown placeholder", targets=[
                    ("TEST", str(RUNTIME / "targets" / "test-container.json.in")),
                    ("LIVE", str(RUNTIME / "targets" / other))],
                    values=self.ocr_container_values(
                        CONTAINER_OCR_VISION_CONFIG="/srv/flock-live/vision.json"))

    PORTAL = {"PORTAL_EGRESS_FILE": "/srv/flock-live/portal-egress.json", "PORTAL_MAX_ITEMS": "5",
              "PORTAL_MAX_BYTES": "5242880", "PORTAL_TOTAL_BYTES": "31457280",
              "PORTAL_REQUEST_TIMEOUT": "25"}

    def portal_targets(self, template="live-portal-container.json.in"):
        return [("TEST", str(RUNTIME / "targets" / "test-container.json.in")),
                ("LIVE", str(RUNTIME / "targets" / template))]

    def test_live_portal_plan_adds_only_the_portal_download_argv(self):
        # PORTAL-ARGV-1: the renderer and stage must both accept the maximum body,
        # without changing any other stage or adding flags to the plain LIVE plan.
        cap = 256 * 1024**2
        values = dict(self.PORTAL, PORTAL_MAX_BYTES=str(cap), PORTAL_TOTAL_BYTES=str(cap))
        phase1 = {s["name"]: s for s in self.render_ocr_plan(
            "live-container.json.in", self.ocr_container_values(), out=self.tmp / "out-p1")["stages"]}
        plan = self.render_ocr_plan("live-portal-container.json.in",
                                    self.ocr_container_values(**values), out=self.tmp / "out-p2")
        stages = {s["name"]: s for s in plan["stages"]}
        self.assertEqual(list(stages), list(phase1))
        portal = stages.pop("portal")
        self.assertEqual(portal["argv"], phase1["portal"]["argv"] + [
            "--portal-egress-file", "/srv/flock-live/portal-egress.json",
            "--portal-max-bytes", str(cap), "--portal-request-timeout", "25"])
        self.assertEqual(plan["portal"], {"fetch": {"apply": True, "max_items": 5,
                                                   "max_bytes_total": cap}})
        self.assertEqual({k: portal[k] for k in ("timeout_seconds", "on_fail")},
                         {k: phase1["portal"][k] for k in ("timeout_seconds", "on_fail")})
        for name, stage in stages.items():
            self.assertEqual(stage, phase1[name], name)
        # The engine turns the plan into its own download argv and accepts the rendered stage.
        from campaign_tool.records import run_stages  # noqa: PLC0415
        argv = self.render.run_orchestrator.stage_argv(plan, portal)
        self.assertEqual(argv[-5:], ["--portal-download", "--portal-max-items", "5",
                                     "--portal-total-bytes", str(cap)])
        args = run_stages.parser().parse_args(argv[argv.index("campaign_tool.records.run_stages") + 1:])
        self.assertFalse(run_stages.config_invalid(args))
        self.assertEqual((args.portal_download, args.portal_max_items, args.portal_max_bytes,
                          args.portal_request_timeout, args.portal_egress_file),
                         (True, 5, cap, 25, "/srv/flock-live/portal-egress.json"))
        # The plain LIVE plan has no portal block: the engine adds no download flag.
        plain = self.render_ocr_plan("live-container.json.in", self.ocr_container_values(),
                                     out=self.tmp / "out-p3")
        self.assertNotIn("portal", plain)
        self.assertNotIn("--portal-download", self.render.run_orchestrator.stage_argv(
            plain, next(s for s in plain["stages"] if s["name"] == "portal")))

    def test_live_portal_plan_is_fail_closed_without_every_value(self):
        # No egress file or no cap: refused, never a plan that downloads with engine defaults.
        values = self.ocr_container_values(**self.PORTAL)
        self.assert_refused("no value for", values=self.ocr_container_values(),
                            targets=self.portal_targets())
        for key in self.PORTAL:
            with self.subTest(key):
                partial = {k: v for k, v in values.items() if k != key}
                self.assert_refused(f"missing {[key]}", values=partial, targets=self.portal_targets())
        # The values belong to the portal plan only; the plain LIVE plan stays as it was.
        for other in ("live-container.json.in", "live-ocr-container.json.in"):
            with self.subTest(other):
                self.assert_refused("unknown placeholder", values=values,
                                    targets=self.portal_targets(other))

    def test_live_portal_values_are_bounded_and_safe(self):
        for key, bad, fragment in (("PORTAL_EGRESS_FILE", "egress.json", "absolute path"),
                                   ("PORTAL_EGRESS_FILE", "/srv/x;rm", "shell-safe"),
                                   ("PORTAL_MAX_ITEMS", "0", "positive decimal integer"),
                                   ("PORTAL_MAX_ITEMS", "1001", "expected 1 to 1000"),
                                   ("PORTAL_MAX_ITEMS", "five", "non-negative integer"),
                                   ("PORTAL_MAX_ITEMS", "05", "leading zeros"),
                                   ("PORTAL_MAX_BYTES", "268435457", "expected 1 to 268435456"),
                                   ("PORTAL_TOTAL_BYTES", "1073741825", "expected 26214400 to"),
                                   ("PORTAL_TOTAL_BYTES", "26214399", "expected 26214400 to"),
                                   ("PORTAL_REQUEST_TIMEOUT", "121", "expected 1 to 120"),
                                   ("PORTAL_MAX_BYTES", "31457281", "at least PORTAL_MAX_BYTES")):
            with self.subTest(key, bad=bad):
                self.assert_refused(fragment, targets=self.portal_targets(),
                                    values=self.ocr_container_values(**{**self.PORTAL, key: bad}))

    def assert_refused(self, fragment, **kwargs):
        with self.assertRaises(ValueError) as caught:
            self.do_render(**kwargs)
        self.assertIn(fragment, str(caught.exception))

    def test_refuses_missing_unknown_and_unsafe_values(self):
        values = dict(self.values)
        del values["FLOCK"]
        self.assert_refused("no value for ['FLOCK']", values=values)
        self.assert_refused("unknown placeholder", values={**self.values, "EXTRA": "x"})
        self.assert_refused("shell-safe", values={**self.values, "NOTIFY_LABEL": "a b"})
        self.assert_refused("shell-safe", values={**self.values, "CONTAINER": "x;rm"})
        self.assert_refused("absolute path", values={**self.values, "DOCKER": "docker"})
        self.assert_refused("reserved", values={**self.values, "TARGET_NAME": "LIVE"})
        self.assert_refused("needs CONSOLE_EXPORT_DIR", values={**self.values, "DECISIONS_DIR": "/srv/journal"})  # DFGL-16C

    def test_refuses_budget_beyond_unit_timeout(self):
        self.assert_refused("exceeds", values={**self.values, "RUN_BUDGET_SECONDS": "2760"})
        self.assert_refused("readiness", values={**self.values, "RUN_BUDGET_SECONDS": "650"})

    def test_refuses_output_inside_git_checkout_or_non_empty(self):
        self.assert_refused("Git checkout", out=ROOT / "rendered-should-not-exist")
        self.assertFalse((ROOT / "rendered-should-not-exist").exists())
        (self.tmp / "busy").mkdir()
        (self.tmp / "busy" / "x").write_text("x")
        self.assert_refused("not empty", out=self.tmp / "busy")

    def test_refuses_unrendered_scheduled_target_and_stub_in_live(self):
        self.assert_refused("no rendered stage plan",
                            values={**self.values, "SCHEDULED_TARGET": "LIVE"})
        live = self.tmp / "live.json.in"
        live.write_text(STUB_TEMPLATE.read_text().replace('"mode": "test"', '"mode": "live"'))
        self.assert_refused("refused in a live target",
                            targets=[("TEST", str(STUB_TEMPLATE)), ("LIVE", str(live))],
                            values={**self.values, "SCHEDULED_TARGET": "LIVE"})

    def test_timer_check_rejects_other_slots(self):
        with self.assertRaises(ValueError):
            self.render.check_timer("OnCalendar=*-*-* 00:00:00 America/Los_Angeles\nPersistent=true\n")
        with self.assertRaises(ValueError):  # the old three-a-day, every-day calendar is no longer the default
            self.render.check_timer("OnCalendar=*-*-* 07:00:00 America/Los_Angeles\n"
                                    "OnCalendar=*-*-* 13:00:00 America/Los_Angeles\n"
                                    "OnCalendar=*-*-* 20:30:00 America/Los_Angeles\nPersistent=true\n")

    def timer_text(self, **overrides):
        self.do_render(values={**self.values, **overrides})
        return (self.tmp / "out" / "records-run.timer").read_text()

    def test_custom_timer_calendar_and_timezone_per_deployment(self):
        timer = self.timer_text(TIMER_DAYS="Mon,Wed,Fri", TIMER_TIMES="09:30,16:00", TIMER_TIMEZONE="America/New_York")
        self.assertEqual([line for line in timer.splitlines() if line.startswith("OnCalendar=")],
                         ["OnCalendar=Mon,Wed,Fri *-*-* 09:30:00 America/New_York",
                          "OnCalendar=Mon,Wed,Fri *-*-* 16:00:00 America/New_York"])
        self.assertIn("\nPersistent=true\n", timer)
        self.assertNotIn("Los_Angeles", timer)

    def test_daily_calendar_has_no_weekday_prefix(self):
        timer = self.timer_text(TIMER_DAYS="daily", TIMER_TIMES="06:00,13:00,20:30", TIMER_TIMEZONE="Europe/London")
        self.assertIn("OnCalendar=*-*-* 06:00:00 Europe/London\n", timer)
        self.assertIn("OnCalendar=*-*-* 20:30:00 Europe/London\n", timer)

    def test_refuses_invalid_or_unsafe_timer_calendar(self):
        bad = ({"TIMER_DAYS": "Fri..Mon"}, {"TIMER_DAYS": "Mon..Fri,"}, {"TIMER_DAYS": "Someday"},
               {"TIMER_TIMES": "7:00"}, {"TIMER_TIMES": "25:00"}, {"TIMER_TIMES": "15:00,07:00"},
               {"TIMER_TIMES": "07:00,07:30"}, {"TIMER_TIMES": "07:00,07:00"}, {"TIMER_TIMES": "07:00:30"},
               {"TIMER_TIMEZONE": "Mars/Olympus"}, {"TIMER_TIMEZONE": "../../etc/passwd"}, {"TIMER_TIMEZONE": "UTC+"},
               {"TIMER_TIMES": "07:00 15:00"}, {"TIMER_DAYS": "Mon;reboot"}, {"TIMER_TIMES": "07:00\nExecStart=x"},
               {"TIMER_TIMES": ""})
        for index, override in enumerate(bad):
            with self.subTest(override=override):
                self.assert_refused("", values={**self.values, **override}, out=self.tmp / f"bad{index}")
                self.assertFalse((self.tmp / f"bad{index}" / "records-run.timer").exists())

    def test_check_timer_requires_persistent_and_the_exact_schedule(self):
        good = ("OnCalendar=Mon..Fri *-*-* 07:00:00 America/Los_Angeles\n"
                "OnCalendar=Mon..Fri *-*-* 15:00:00 America/Los_Angeles\n")
        self.render.check_timer(good + "Persistent=true\n")
        with self.assertRaisesRegex(ValueError, "Persistent"):
            self.render.check_timer(good + "Persistent=false\n")
        with self.assertRaisesRegex(ValueError, "Persistent"):
            self.render.check_timer(good)
        with self.assertRaises(ValueError):  # a hand-edited extra line is not the validated schedule
            self.render.check_timer(good + "OnCalendar=*-*-* 03:00:00 America/Los_Angeles\nPersistent=true\n")
        with self.assertRaisesRegex(ValueError, "unsafe"):
            spec = types.SimpleNamespace(on_calendar=lambda: ["Mon..Fri *-*-* 07:00:00 UTC;x"])
            self.render.check_timer("OnCalendar=Mon..Fri *-*-* 07:00:00 UTC;x\nPersistent=true\n", spec)

    def test_health_units_render_hourly_with_the_pipeline_health_argv(self):
        self.do_render()
        out = self.tmp / "out"
        timer = (out / "records-health.timer").read_text().splitlines()
        self.assertEqual([line for line in timer if line.startswith("OnCalendar=")], ["OnCalendar=hourly"])
        self.assertIn("Persistent=true", timer)
        self.assertIn("RandomizedDelaySec=120", timer)
        self.assertIn("Unit=records-health.service", timer)
        service = (out / "records-health.service").read_text().splitlines()
        self.assertIn("Type=oneshot", service)
        self.assertIn("UMask=0077", service)
        starts = [line for line in service if line.startswith("ExecStart=")]
        self.assertEqual(len(starts), 1)
        self.assertEqual(shlex.split(starts[0][len("ExecStart="):]), [
            "/usr/bin/python3", "-B", "-m", "campaign_tool.records", "pipeline-health",
            "--runtime-dir", "/srv/runtime", "--target", "TEST", "--root", "/srv/records-root",
            "--schedule-snapshot", "/srv/runtime/TEST/schedule-snapshot-v2.json",
            "--mail-store", "/srv/runtime", "--mail-poll-warn-hours", "26", "--mail-poll-stop-hours", "50",
            "--days", "Mon..Fri", "--times", "07:00,15:00", "--timezone", "America/Los_Angeles",
            "--record-alerts"])
        self.assertIn("Environment=PYTHONPATH=/srv/engine", service)
        for name in ("records-health.service", "records-health.timer"):
            self.assertEqual(stat.S_IMODE((out / name).stat().st_mode), 0o600)

    def test_health_check_follows_a_custom_timer_calendar(self):
        self.do_render({**self.values, "TIMER_DAYS": "daily", "TIMER_TIMES": "06:30",
                        "TIMER_TIMEZONE": "America/Chicago"})
        service = (self.tmp / "out" / "records-health.service").read_text()
        self.assertIn("--days daily --times 06:30 --timezone America/Chicago --record-alerts", service)

    def test_console_unit_carries_the_timer_calendar(self):
        # The console reads its calendar from the environment; without these lines it judges the weekday default.
        self.do_render({**self.values, **self.CONSOLE, "console_port": 8782, "TIMER_DAYS": "daily",
                        "TIMER_TIMES": "07:00,13:00,20:30", "TIMER_TIMEZONE": "America/Chicago"})
        lines = (self.tmp / "out" / "records-console.service").read_text().splitlines()
        calendar = dict(line.split("=", 2)[1:] for line in lines if line.startswith("Environment=RECORDS_SCHEDULE_"))
        self.assertEqual(calendar, {"RECORDS_SCHEDULE_DAYS": "daily", "RECORDS_SCHEDULE_TIMES": "07:00,13:00,20:30",
                                    "RECORDS_SCHEDULE_TIMEZONE": "America/Chicago"})

    def test_health_unit_gains_the_console_export_root(self):  # ANALYSIS-HEALTH-1
        self.do_render({**self.values, "CONSOLE_EXPORT_DIR": "/srv/export", "CONTAINER_USER": "records",
                        "CONTAINER_ENGINE_DIR": "/srv/engine", "CONTAINER_PYTHON": "/usr/bin/python3",
                        "CONTAINER_PROJECT_DIR": "/srv/project"})
        service = (self.tmp / "out" / "records-health.service").read_text().splitlines()
        start = next(line for line in service if line.startswith("ExecStart="))
        self.assertTrue(start.endswith(" --record-alerts --console-export-root /srv/export"), start)

    def test_health_units_refuse_a_missing_or_unsafe_records_root(self):
        values = dict(self.values)
        del values["RECORDS_ROOT"]
        with self.assertRaisesRegex(self.render.RenderError, r"no value for \['RECORDS_ROOT'\]"):
            self.do_render(values)
        for bad in ("relative/root", "/srv/root with space"):
            with self.assertRaises(self.render.RenderError, msg=bad):
                self.do_render({**self.values, "RECORDS_ROOT": bad}, out=self.tmp / ("o" + str(len(bad))))

    def test_health_timer_check_refuses_other_calendars_or_no_catch_up(self):
        good = "[Timer]\nOnCalendar=hourly\nPersistent=true\n"
        self.render.check_health_timer(good)
        for bad in (good.replace("hourly", "daily"), good + "OnCalendar=hourly\n",
                    good.replace("Persistent=true\n", "")):
            with self.assertRaises(self.render.RenderError, msg=bad):
                self.render.check_health_timer(bad)

    def test_existing_units_render_byte_identical_to_before_health_units(self):
        self.do_render()
        out = self.tmp / "out"
        pins = {"records-run.service": "d66c4f624528a4d3a4932a88f66f0e666b1383012204e5d7a40c9aad940ffa4d",  # pragma: allowlist secret -- SHA-256 of a rendered unit, not a credential
                "records-run.timer": "acef242a6eadb3dc9ab23e80bc97b545b8acce40a3e909cfa00c1ed5056f9997",  # pragma: allowlist secret -- SHA-256 of a rendered unit, not a credential
                "records-arrival.path": "444a5ba6e1ae389f69a6e7bd13f20d056376a761a45ee127e85c9e04daad2421",  # pragma: allowlist secret -- SHA-256 of a rendered unit, not a credential
                "records-arrival.service": "69c0addd29e02ce3dd42b9aa6ab46caefa5b691e7ccd5366d3771035ebab1ad7"}  # pragma: allowlist secret -- SHA-256 of a rendered unit, not a credential
        for name, digest in pins.items():
            self.assertEqual(hashlib.sha256((out / name).read_bytes()).hexdigest(), digest, name)

    def test_rendered_health_units_pass_systemd_analyze_verify(self):
        analyzer = shutil.which("systemd-analyze")
        if not analyzer:
            self.skipTest("systemd-analyze not installed")
        self.do_render({**self.values, "HOST_PYTHON": sys.executable})
        out = self.tmp / "out"
        result = subprocess.run([analyzer, "verify", str(out / "records-health.timer"),
                                 str(out / "records-health.service")],
                                capture_output=True, text=True, timeout=30)
        if "records-health" not in result.stderr:
            return
        # Only host-specific complaints (paths absent on this machine) may remain.
        problems = [line for line in result.stderr.splitlines()
                    if "records-health" in line and "Executable" not in line and "not found" not in line]
        self.assertEqual(problems, [], result.stderr)

    def test_unknown_timer_value_names_still_refused(self):
        self.assert_refused("unknown placeholder", values={**self.values, "TIMER_DAY": "Mon"})

    # DFCON17-15. The staged C3 kit's panel ExecStart (paths replaced by PATH): the contract the rendered unit must keep.
    C3_PANEL_ARGV = ["PY", "-B", "-m", "campaign_tool.records", "panel", "--export-root", "PATH", "--run-id", "auto",
                     "--run-report", "PATH", "--port", "8782", "--actor", "G"]
    CONSOLE = {"console_port": "8782", "console_export_root": "/srv/console-export"}
    CONSOLE_OUTPUTS = {"records-console.service", "records-console-check.service", "records-console-check.timer"}

    def exec_argv(self, name, out="out"):
        line = next(l for l in (self.tmp / out / name).read_text().splitlines() if l.startswith("ExecStart="))
        tokens = shlex.split(line.split("=", 1)[1])
        tokens[0] = "PY"
        return [("PATH" if prev in ("--export-root", "--run-report") else token)
                for prev, token in zip([None] + tokens, tokens)]

    def test_console_units_opt_in_matches_staged_contract(self):
        # Owner: opt-in group. Catches rendering a console unconditionally, passing the wrong report/config, or a
        # send/bind flag, and any change to bytes of the existing units.
        self.do_render(out=self.tmp / "plain")
        written = self.do_render({**self.values, **self.CONSOLE, "console_port": 8782}, out=self.tmp / "out")
        plain, out = self.tmp / "plain", self.tmp / "out"
        self.assertFalse(list(plain.glob("records-console*")))
        self.assertEqual(self.CONSOLE_OUTPUTS, set(written) - {p.relative_to(plain).as_posix()
                                                               for p in plain.rglob("*") if p.is_file()})
        for path in plain.rglob("*"):
            if path.is_file():
                self.assertEqual(path.read_bytes(), (out / path.relative_to(plain)).read_bytes(), path.name)
        self.assertEqual(self.exec_argv("records-console.service"), self.C3_PANEL_ARGV)
        service = (out / "records-console.service").read_text()
        self.assertIn("--export-root /srv/console-export ", service)
        self.assertIn("--run-report /srv/runtime/TEST/run-report.json ", service)
        start = next(l for l in service.splitlines() if l.startswith("ExecStart="))
        self.assertNotIn("send-config", start)
        self.assertNotIn("--decisions-dir", start)
        self.assertEqual(self.exec_argv("records-console-check.service"),
                         ["PY", "-B", "-m", "campaign_tool.records", "console-check", "--port", "8782",
                          "--export-root", "PATH", "--max-age-hours", "36"])
        timer = (out / "records-console-check.timer").read_text().splitlines()
        self.assertIn("OnCalendar=hourly", timer)
        self.assertIn("Persistent=true", timer)
        self.assertIn("Unit=records-console-check.service", timer)
        for name in self.CONSOLE_OUTPUTS:
            self.assertEqual(stat.S_IMODE((out / name).stat().st_mode), 0o600, name)
            self.assertIsNone(re.search(r"@[A-Z_]+@", (out / name).read_text()), name)
        self.do_render({**self.values, **self.CONSOLE, "console_decisions_dir": "/srv/decisions"},
                       out=self.tmp / "dec")
        self.assertEqual(self.exec_argv("records-console.service", "dec"),
                         self.C3_PANEL_ARGV + ["--decisions-dir", "/srv/decisions"])

    CHECK_ONLY = {"console_check_port": "8781", "console_export_root": "/srv/console-export"}
    CHECK_OUTPUTS = {"records-console-check.service", "records-console-check.timer"}

    def test_console_check_only_renders_just_the_check_pair_for_the_installed_8781_console(self):
        # Owner: GA-68. The console is already installed on 8781 by another step; only its hourly check may be
        # rendered. Catches rendering a second panel, refusing 8781 for a probe, a pair that differs from the group's
        # pair, and any change to bytes of the existing units.
        self.do_render(out=self.tmp / "plain")
        self.do_render({**self.values, **self.CONSOLE}, out=self.tmp / "group")
        plain, group = self.tmp / "plain", self.tmp / "group"
        for label, extra in (("chk8781", self.CHECK_ONLY), ("chk8782", {**self.CHECK_ONLY, "console_check_port": 8782})):
            with self.subTest(label):
                written = self.do_render({**self.values, **extra}, out=self.tmp / label)
                out = self.tmp / label
                self.assertEqual(self.CHECK_OUTPUTS, set(written) - {p.relative_to(plain).as_posix()
                                                                     for p in plain.rglob("*") if p.is_file()})
                self.assertFalse((out / "records-console.service").exists())
                for path in plain.rglob("*"):
                    if path.is_file():
                        self.assertEqual(path.read_bytes(), (out / path.relative_to(plain)).read_bytes(), path.name)
                for name in self.CHECK_OUTPUTS:
                    self.assertEqual(stat.S_IMODE((out / name).stat().st_mode), 0o600, name)
                    self.assertIsNone(re.search(r"@[A-Z_]+@", (out / name).read_text()), name)
                self.assertEqual(self.exec_argv("records-console-check.service", label),
                                 ["PY", "-B", "-m", "campaign_tool.records", "console-check", "--port", label[3:],
                                  "--export-root", "PATH", "--max-age-hours", "36"])
        for name in self.CHECK_OUTPUTS:  # same port -> the very bytes the full console group renders
            self.assertEqual((self.tmp / "chk8782" / name).read_bytes(), (group / name).read_bytes(), name)

    def test_console_check_only_refuses_panel_keys_and_bad_ports_before_writes(self):
        cases = {
            "with console_port": ({**self.CHECK_ONLY, "console_port": "8782"}, "not with console_port"),
            "with decisions dir": ({**self.CHECK_ONLY, "console_decisions_dir": "/srv/d"}, "not with console_port"),
            "port only": ({"console_check_port": "8781"}, "console_check_port and console_export_root"),
            "port bool": ({**self.CHECK_ONLY, "console_check_port": True}, "console_check_port: expected a decimal"),
            "port token": ({**self.CHECK_ONLY, "console_check_port": "8781 --send-config"}, "decimal integer"),
            "port too low": ({**self.CHECK_ONLY, "console_check_port": "1023"}, "console_check_port: expected 1024"),
            "root injected": ({**self.CHECK_ONLY, "console_export_root": "/srv/x --y"}, "absolute"),
        }
        for label, (extra, fragment) in cases.items():
            with self.subTest(label):
                out = self.tmp / ("chk-" + label.replace(" ", "-"))
                self.assert_refused(fragment, values={**self.values, **extra}, out=out)
                self.assertFalse(out.exists() and any(out.iterdir()), "partial output")
        # The panel itself still may not take the reserved port.
        self.assert_refused("console_port: expected 1024 to 65535, not [8781]",
                            values={**self.values, **self.CONSOLE, "console_port": "8781"}, out=self.tmp / "panel")

    def test_console_render_refuses_configuration_before_writes(self):
        # Owner: fail-closed console values. Catches partial output and flag/bind/send injection.
        good = {"console_port": "8782", "console_export_root": "/srv/console-export"}
        cases = {
            "half pair, port only": ({"console_port": "8782"}, "required together"),
            "half pair, root only": ({"console_export_root": "/srv/x"}, "required together"),
            "decisions alone": ({"console_decisions_dir": "/srv/d"}, "needs console_port"),
            "port bool": ({**good, "console_port": True}, "decimal integer"),
            "port token": ({**good, "console_port": "8782 --send-config"}, "decimal integer"),
            "port leading zero": ({**good, "console_port": "08782"}, "decimal integer"),
            "port too low": ({**good, "console_port": "1023"}, "console_port"),
            "port too high": ({**good, "console_port": "65536"}, "console_port"),
            "port reserved": ({**good, "console_port": "8781"}, "console_port"),
            "root relative": ({**good, "console_export_root": "export"}, "absolute"),
            "root injected": ({**good, "console_export_root": "/srv/x --send-config /y"}, "absolute"),
            "root not normal": ({**good, "console_export_root": "/srv/../x"}, "normalised"),
            "decisions injected": ({**good, "console_decisions_dir": "/d;rm"}, "absolute"),
            "send config key": ({**good, "console_send_config": "/srv/s"}, "refused"),
            "SEND_CONFIG key": ({**good, "SEND_CONFIG": "/srv/s"}, "refused"),
            "bind key": ({**good, "console_bind": "0.0.0.0"}, "refused"),
            "listen key": ({**good, "CONSOLE_LISTEN": "0.0.0.0"}, "refused"),
        }
        for label, (extra, fragment) in cases.items():
            with self.subTest(label):
                out = self.tmp / ("out-" + str(len(label)) + label[:3])
                self.assert_refused(fragment, values={**self.values, **extra}, out=out)
                self.assertFalse(out.exists() and any(out.iterdir()), "partial output")

    def test_console_journal_dir_must_equal_wrapper_decisions_dir(self):
        # Owner: D49 finding. Catches a render where the panel journals approvals to one directory while the
        # wrapper's apply step replays another: the approval would be recorded and silently never applied.
        base = {**self.values, **self.CONSOLE, "CONSOLE_EXPORT_DIR": "/srv/console-export",
                "CONTAINER_USER": "records", "CONTAINER_ENGINE_DIR": "/srv/engine",
                "CONTAINER_PYTHON": "/usr/bin/python3", "CONTAINER_PROJECT_DIR": "/srv/project"}
        for label, panel, wrapper in (("different", "/srv/decisions-panel", "/srv/decisions"),
                                      ("sibling prefix", "/srv/decisions", "/srv/decisions2"),
                                      ("nested", "/srv/decisions/sub", "/srv/decisions"),
                                      # Review t_d3f15cb2: lexically equal is not enough; `..` after a symlinked
                                      # component can address another directory, so only the identical path passes.
                                      ("dotdot via other dir", "/srv/decisions", "/srv/link/../decisions"),
                                      ("trailing slash", "/srv/decisions", "/srv/decisions/"),
                                      ("double slash", "/srv/decisions", "/srv//decisions")):
            with self.subTest(label):
                out = self.tmp / ("mismatch-" + label.replace(" ", "-"))
                self.assert_refused("differs from DECISIONS_DIR",
                                    values={**base, "console_decisions_dir": panel, "DECISIONS_DIR": wrapper},
                                    out=out)
                self.assertFalse(out.exists() and any(out.iterdir()), "partial output")
        self.do_render({**base, "console_decisions_dir": "/srv/decisions", "DECISIONS_DIR": "/srv/decisions"},
                       out=self.tmp / "match")
        start = next(l for l in (self.tmp / "match" / "records-console.service").read_text().splitlines()
                     if l.startswith("ExecStart="))
        self.assertTrue(start.endswith(" --decisions-dir /srv/decisions"), start)
        wrapper = (self.tmp / "match" / "run-records.sh").read_text()
        self.assertEqual(re.findall(r"^DECISIONS_DIR=(\S+)$", wrapper, re.M), ["/srv/decisions"])
        self.assertIn('[ -f "$DECISIONS_DIR/decisions.jsonl" ]', wrapper)
        # Either side alone stays as before (staged roll-out: journal first, apply later, or the reverse).
        self.do_render({**base, "console_decisions_dir": "/srv/decisions"}, out=self.tmp / "panel-only")
        self.do_render({**base, "DECISIONS_DIR": "/srv/decisions"}, out=self.tmp / "wrapper-only")

    def test_console_port_equal_to_another_rendered_listener_is_refused(self):
        # Owner: listener-clash validator, exercised on a synthetic plan (no current template listens).
        other = [("other.service", "[Service]\nExecStart=/bin/x serve --port 8782\n", 0o600),
                 ("other.socket", "[Socket]\nListenStream=127.0.0.1:8790\n", 0o600)]
        for port in ("8782", "8790"):
            with self.assertRaisesRegex(self.render.RenderError, "already listened"):
                self.render.check_console_listener(port, other)
        self.render.check_console_listener("8783", other)

    def test_rendered_console_units_pass_systemd_analyze_user_verify(self):
        self._verify_console_units()

    def test_console_units_verify_without_session_runtime_dir(self):
        # Services such as prebatch and CI must verify without a login session.
        # A missing runtime dir can look like a unit failure and leave an approved PR stuck.
        with mock.patch.dict(os.environ):
            os.environ.pop("XDG_RUNTIME_DIR", None)
            self._verify_console_units(require_manager=True)

    def _verify_console_units(self, *, require_manager=False):
        analyzer = shutil.which("systemd-analyze")
        if not analyzer:
            self.skipTest("systemd-analyze not installed")
        self.do_render({**self.values, **self.CONSOLE, "HOST_PYTHON": sys.executable})
        out = self.tmp / "out"
        env = dict(os.environ)
        if not os.path.isdir(env.get("XDG_RUNTIME_DIR", "")):
            env["XDG_RUNTIME_DIR"] = tempfile.mkdtemp(prefix="sd-user-rt-", dir=self.tmp)
        try:
            result = subprocess.run([analyzer, "--user", "verify", str(out / "records-console-check.timer"),
                                     str(out / "records-console-check.service"),
                                     str(out / "records-console.service")],
                                    capture_output=True, text=True, timeout=30, env=env)
        except subprocess.TimeoutExpired:
            if require_manager:
                raise
            self.skipTest("systemd-analyze --user verify timed out (no user manager)")
        if re.search(r"Failed to connect|No such file or directory.*bus|user manager|Operation not permitted",
                     result.stderr) and "records-console" not in result.stderr:
            if require_manager:
                self.fail(result.stderr)
            self.skipTest("systemd-analyze --user unavailable: " + result.stderr.strip()[:200])
        # Only host-specific complaints (paths absent on this machine) may remain.
        problems = [line for line in result.stderr.splitlines()
                    if "records-console" in line and "Executable" not in line and "not found" not in line]
        self.assertEqual(problems, [], result.stderr)
        if result.returncode and "records-console" not in result.stderr:
            self.fail("systemd-analyze failed without naming a unit: " + result.stderr)


class StageContractTests(unittest.TestCase):
    def setUp(self):
        from campaign_tool.records import run_orchestrator  # noqa: PLC0415
        self.orch = run_orchestrator
        self.config = json.loads(STUB_TEMPLATE.read_text().replace("@TARGET_NAME@", "TEST")
                                 .replace("@HOST_PYTHON@", "/usr/bin/python3")
                                 .replace("@STUB_FIXTURE@", "/x/fixture.json"))

    def assert_invalid(self, mutate, fragment):
        config = json.loads(json.dumps(self.config))
        mutate(config)
        with self.assertRaises(self.orch.TargetConfigError) as caught:
            self.orch.validate_target_config(config)
        self.assertIn(fragment, str(caught.exception))

    def test_stub_plan_is_valid(self):
        self.orch.validate_target_config(self.config)

    def test_target_config_rejections(self):
        self.assert_invalid(lambda c: c["stages"].reverse(), "in order")
        self.assert_invalid(lambda c: c["stages"].pop(), "in order")
        # The plan that an engine before AGE-8517 takes: refused by name before a stage runs.
        self.assert_invalid(lambda c: c["stages"].insert(1, dict(c["stages"][0], name="delta")), "got ['sync', 'delta', 'adoption',")
        self.assert_invalid(lambda c: c["stages"][0].update(argv=["python3"]), "absolute")
        self.assert_invalid(lambda c: c["stages"][0].update(timeout_seconds=0), "timeout")
        self.assert_invalid(lambda c: c["stages"][0].update(timeout_seconds=True), "timeout")
        self.assert_invalid(lambda c: c["stages"][0].update(on_fail="retry"), "on_fail")
        self.assert_invalid(lambda c: c["stages"][0].update(shell=True), "unexpected")
        self.assert_invalid(lambda c: c.update(mode="live"), "refused in a live target")
        self.assert_invalid(lambda c: c.update(target="test"), "upper-case")
        self.assert_invalid(lambda c: c.update(extra=1), "exactly fields")

    def test_report_mode_maps_test_and_live_plans(self):
        def load(template, target):
            text = template.read_text(encoding="utf-8")
            return json.loads(text.replace("@TARGET_NAME@", target)
                                  .replace("@DOCKER@", "/usr/bin/docker"))
        live = load(RUNTIME / "targets" / "live-container.json.in", "LIVE")
        test = load(RUNTIME / "targets" / "test-container.json.in", "TEST")
        self.orch.validate_target_config(live)
        self.orch.validate_target_config(test)
        self.assertEqual((test["mode"], live["mode"]), ("test", "live"))
        # A TEST plan always reports test, scheduled or not.
        self.assertEqual(self.orch.report_mode(test, False), "test")
        self.assertEqual(self.orch.report_mode(test, True), "test")
        # A LIVE plan reports manual for a manual run and scheduled for --scheduled.
        self.assertEqual(self.orch.report_mode(live, False), "manual")
        self.assertEqual(self.orch.report_mode(live, True), "scheduled")

    def test_disabled_stage_needs_no_argv(self):
        config = json.loads(json.dumps(self.config))
        config["stages"][2] = {"name": "portal", "enabled": False}
        self.orch.validate_target_config(config)

    def test_stage_result_parsing(self):
        schema = self.orch.load_stage_result_schema()
        ok = {"stage_result_version": 1, "status": "ok",
              "counts": {"input": 1, "output": 1, "failed": 0, "skipped": 0}}
        parse = self.orch.parse_stage_result
        self.assertEqual(parse(b"noise\n" + json.dumps(ok).encode() + b"\n\n", schema)["status"],
                         "ok")
        for bad in ({**ok, "status": "warn"}, {**ok, "error_code": "X_Y_Z"},
                    {**ok, "path": "/x"}, {**ok, "counts": {"input": -1}},
                    {**ok, "needs_g": [{"code": "ABC", "severity": "info", "count": 1}] * 2}):
            self.assertIsNone(parse(json.dumps(bad).encode(), schema), bad)
        self.assertIsNone(parse(b"", schema))
        self.assertIsNone(parse(b"[1]", schema))

    def test_notify_reason_codes_are_schema_codes(self):
        for reason in ("http_401", "network_unreachable", "URLError", "helper_timeout", "?"):
            self.assertRegex(self.orch.notify_reason_code(reason), r"^[A-Z][A-Z0-9_]{2,63}$")


class TemplateHygieneTests(unittest.TestCase):
    def test_templates_hold_no_host_specific_values(self):
        # Split literals so this test itself stays clean for the public scan.
        host_paths = re.compile("/home/" + r"user\b|/home/" + "coder")
        tracked = [p for p in RUNTIME.rglob("*") if p.is_file()
                   and "__pycache__" not in p.parts and p.suffix in (".in", ".py", ".md")]
        self.assertGreaterEqual(len(tracked), 7)
        for path in sorted(tracked):
            text = path.read_text(encoding="utf-8")
            self.assertNotRegex(text, r"sha256:[0-9a-f]{64}", path.name)
            self.assertNotRegex(text, host_paths, path.name)
            self.assertNotRegex(text, re.compile(r"bot\d{6,}:"), path.name)

    def test_health_templates_hold_only_placeholders_for_host_values(self):
        for name in ("records-health.service.in", "records-health.timer.in"):
            lines = [line for line in (RUNTIME / name).read_text().splitlines()
                     if line and not line.startswith("#")]
            for line in lines:
                self.assertNotRegex(re.sub(r"@[A-Z_]+@", "", line), r"(^|[= ])/[A-Za-z]", f"{name}: {line}")

    def test_wrapper_is_posix_sh_syntax(self):
        result = subprocess.run(["/bin/sh", "-n", str(RUNTIME / "run-records.sh.in")],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)


class ReadmeT17ContractTests(unittest.TestCase):
    """AUDINV-FIX-145: README prose contract; host commands stay inert text."""

    @classmethod
    def setUpClass(cls):
        cls.text = (RUNTIME / "README.md").read_text(encoding="utf-8")
        start = cls.text.index("## T17 attended cutover and rollback")
        nxt = cls.text.find("\n## ", start + 5)
        cls.section = cls.text[start:nxt if nxt > 0 else len(cls.text)]

    def test_backup_not_described_as_planned(self):
        self.assertNotRegex(self.text, r"(?is)backup[^.]{0,80}lands\s*\(planned T17\)")
        self.assertNotIn("planned T17", self.text)
        for token in ("ADOPT_BACKUP_FAILED", "ADOPT_BACKUP_SKIPPED",
                      "processing-v1/backups/<run_id>/", "manifest.json"):
            self.assertIn(token, self.text)
        plain = " ".join(self.text.split())
        self.assertIn("Only when nothing will be written is there no backup", plain)
        self.assertIn("is cut off, the stage fails with `ADOPT_BACKUP_FAILED` and nothing is written", plain)

    def test_runbook_subsections_in_order(self):
        heads = ["### Render", "### Install and enable (operator only)",
                 "### Rollback (operator only)"]
        positions = [self.section.index(h) for h in heads]
        self.assertEqual(positions, sorted(positions))
        self.assertIn("attended operator only", self.section)
        self.assertIn("Separate approval", self.section)

    def test_render_inert_and_activation_gated(self):
        self.assertIn("Rendering is inert", self.section)
        self.assertIn("TARGET_REQUIRED", self.section)
        self.assertIn("Enabling alone does not start the timer", self.section)
        self.assertIn("After separate approval for activation", self.section)
        self.assertIn("Activating the timer can immediately run a missed", self.section)
        self.assertIn("activation is operational authority", self.section)
        self.assertNotIn("enabling it can immediately run", self.section)
        self.assertLess(self.section.index("daemon-reload"),
                        self.section.index("systemctl --user enable records-run.timer"))
        self.assertLess(self.section.index("systemctl --user enable records-run.timer"),
                        self.section.index("systemctl --user start records-run.timer"))
        self.assertIn("Do not start\n   `records-run.service`", self.section)

    def test_rollback_preserves_evidence_and_holds_when_unknown(self):
        rollback = self.section[self.section.index("### Rollback"):]
        stop = rollback.index("systemctl --user stop records-run.timer")
        disable = rollback.index("systemctl --user disable records-run.timer")
        reconcile = rollback.index("reconcile any triggered `records-run.service`")
        restore = rollback.index("restore the previously recorded compatible wrapper")
        self.assertLess(stop, disable)
        self.assertLess(disable, reconcile)
        self.assertLess(reconcile, restore)
        self.assertIn("Disabling alone does not stop an active timer", rollback)
        self.assertIn("stopping the timer does not stop a service it already triggered", rollback)
        for phrase in ("never guess a legacy unit name", "never run two writers",
                       "never deletes\nreceipts, stamps or backups",
                       "not a data rollback", "leave the\nhost blocked"):
            self.assertIn(phrase, rollback)


if __name__ == "__main__":
    unittest.main()
