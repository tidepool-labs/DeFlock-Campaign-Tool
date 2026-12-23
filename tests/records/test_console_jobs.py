"""Jobs screen: fake systemctl runner and fake GitHub fetcher only; no real systemd and no network."""
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from campaign_tool.records import console_jobs as cj
from tests.records import test_console_manual_events as http_fixture
from tests.records.export_console import serve_export
from tests.records.test_admin_panel import Base
from tests.records.test_console_copy import banned_words, visible_text

UNITS = ["deflock-backup.timer", "deflock-deadlines.timer", "deflock-reconcile.timer",
         "deflock-run-report-review.timer", "deflock-site-build.timer", "deflock-stale-check.timer",
         "records-analysis.timer", "records-arrival.path", "records-backup-check.timer",
         "records-console-check.timer", "records-health.timer", "records-run.timer"]


def fake(units):
    """units: name -> property dict, or absent for not-found. Records every call."""
    calls = []

    def runner(args):
        calls.append(list(args))
        assert args[0] == "show", args
        name = args[1]
        props = units.get(name)
        if props is None:
            return 0, "LoadState=not-found\n"
        return 0, "".join("%s=%s\n" % kv for kv in props.items())
    runner.calls = calls
    return runner


def timer(**kw):
    return dict({"LoadState": "loaded", "UnitFileState": "enabled", "ActiveState": "active",
                 "LastTriggerUSec": "Sat 2026-11-07 03:00:12 PST", "NextElapseUSecRealtime": "Sun 2026-11-08 03:00:00 PST"}, **kw)


def service(**kw):
    return dict({"LoadState": "loaded", "ActiveState": "inactive", "Result": "success", "ExecMainStatus": "0",
                 "ExecMainExitTimestamp": "Sat 2026-11-07 03:00:15 PST"}, **kw)


class JobsUnit(unittest.TestCase):
    def test_discovers_every_shipped_unit_from_deploy(self):
        self.assertEqual(cj.discover(), UNITS)

    def test_discover_is_generic(self):
        with tempfile.TemporaryDirectory() as d:
            Path(d, "x.timer.in").write_text("")
            Path(d, "y.service").write_text("")
            self.assertEqual(cj.discover(d, extra=("z.timer", "bad name.timer")), ["x.timer", "z.timer"])
        self.assertEqual(cj.discover("/nonexistent-deploy-root"), [])

    def test_healthy(self):
        row = cj.inspect("deflock-backup.timer", fake({"deflock-backup.timer": timer(Unit="deflock-backup.service"),
                                                      "deflock-backup.service": service()}))
        self.assertEqual(row["state"], "ok")
        self.assertIn("03:00:12", row["last_trigger"])
        self.assertIn("Next", "Next " + row["next_run"])
        self.assertIn("2026-11-08", row["next_run"])

    def test_failed_exit(self):
        row = cj.inspect("a.timer", fake({"a.timer": timer(), "a.service": service(Result="exit-code", ExecMainStatus="3")}))
        self.assertEqual(row["state"], "failed")

    def test_monotonic_timer_next_run_is_not_never(self):
        row = cj.inspect("a.timer", fake({"a.timer": timer(NextElapseUSecRealtime="",
                                                          NextElapseUSecMonotonic="2w 9h 8min"),
                                          "a.service": service()}))
        self.assertEqual(row["next_run"], "monotonic deadline since boot: 2w 9h 8min")
        self.assertEqual(cj._next_run(timer(NextElapseUSecRealtime="")), "unknown (no next trigger reported)")

    def test_lock_skip_is_not_a_pass(self):
        row = cj.inspect("a.timer", fake({"a.timer": timer(), "a.service": service(Result="exit-code", ExecMainStatus="73")}))
        self.assertEqual(row["state"], "skipped")

    def test_not_installed(self):
        self.assertEqual(cj.inspect("a.timer", fake({}))["state"], "not_installed")

    def test_disabled_never_and_path_unit(self):
        self.assertEqual(cj.inspect("a.timer", fake({"a.timer": timer(UnitFileState="disabled"), "a.service": service()}))["state"], "disabled")
        self.assertEqual(cj.inspect("a.timer", fake({"a.timer": timer(LastTriggerUSec="n/a"), "a.service": service()}))["state"], "never")
        path = {"LoadState": "loaded", "UnitFileState": "enabled", "ActiveState": "active", "Unit": "p.service"}
        row = cj.inspect("p.path", fake({"p.path": path, "p.service": service()}))
        self.assertEqual((row["state"], row["next_run"]), ("unknown", "n/a (event driven)"))

    def test_never_executed_service_is_not_ok(self):
        # systemd defaults Result=success, ExecMainStatus=0 for a service that never ran
        for stamp in ("", "n/a", "0"):
            row = cj.inspect("a.timer", fake({"a.timer": timer(), "a.service": service(ExecMainExitTimestamp=stamp)}))
            self.assertEqual(row["state"], "never", stamp)
        bare = service()
        del bare["ExecMainExitTimestamp"]
        self.assertEqual(cj.inspect("a.timer", fake({"a.timer": timer(), "a.service": bare}))["state"], "unknown")

    # AGE-3184 live 12-17 14:24: a job whose run is still going had no finish time, so it read "Has not run yet".
    # Fails if a running job reads as never run or as passed, or if a failed job hides behind a new start.
    def test_running_job_reads_running_now(self):
        row = cj.inspect("a.timer", fake({"a.timer": timer(),
                                          "a.service": service(ActiveState="activating", ExecMainExitTimestamp="")}))
        self.assertEqual(row["state"], "running")
        self.assertIn("Running now", cj.job_line(row))
        self.assertNotIn("Has not run yet", cj.job_line(row))
        self.assertNotIn(">ok<", cj.render(["a.timer"], fake({"a.timer": timer(), "a.service": service(
            ActiveState="activating", ExecMainExitTimestamp="")})))
        failed = service(ActiveState="activating", Result="exit-code", ExecMainStatus="1")
        self.assertEqual(cj.inspect("a.timer", fake({"a.timer": timer(), "a.service": failed}))["state"], "failed")

    # RETURN at 28ca1f67 (finding 1): Jobs counted a running job as a thing to look at. Fails if a running job under an
    # active timer is counted or listed first, or if one whose timer is stopped stops counting.
    def test_running_job_is_not_a_thing_to_look_at_unless_its_timer_is_stopped(self):
        going = service(ActiveState="activating", ExecMainExitTimestamp="")
        shown = visible_text(cj.render(["a.timer", "b.timer"], fake({"a.timer": timer(), "a.service": going,
                                                                     "b.timer": timer(), "b.service": service()})))
        self.assertIn("Nothing needs you. One job is running now. A · Running now", shown.replace("\xa0", " "))
        self.assertNotIn("worked", shown)
        self.assertNotIn("need a look", shown)
        self.assertNotIn("needs a look", shown)
        # RETURN at 3acd3f6d: the only job is running with no finished run on record; it is never said to have worked.
        only = visible_text(cj.render(["a.timer"], fake({"a.timer": timer(LastTriggerUSec=""), "a.service": service(
            ActiveState="activating", ExecMainExitTimestamp="", Result="", ExecMainStatus="")})))
        self.assertEqual(cj.inspect("a.timer", fake({"a.timer": timer(LastTriggerUSec=""), "a.service": service(
            ActiveState="activating", ExecMainExitTimestamp="", Result="", ExecMainStatus="")}))["state"], "running")
        self.assertIn("Nothing needs you. One job is running now.", only)
        self.assertNotIn("worked", only)
        self.assertNotIn("Passed", only)
        two = visible_text(cj.render(["a.timer", "b.timer"], fake({"a.timer": timer(), "a.service": going,
                                                                   "b.timer": timer(), "b.service": going})))
        self.assertIn("Nothing needs you. 2 jobs are running now.", two)
        self.assertNotIn("worked", two)
        stopped = cj.inspect("a.timer", fake({"a.timer": timer(ActiveState="inactive"), "a.service": going}))
        self.assertEqual(stopped["state"], "unknown")
        self.assertIn("timer is not active", stopped["detail"])
        shown = visible_text(cj.render(["a.timer"], fake({"a.timer": timer(ActiveState="inactive"), "a.service": going})))
        self.assertIn("1 thing needs a look", shown)
        self.assertIn("A · Not confirmed", shown)

    def test_held_arrival_exit_zero_is_not_ok(self):
        # run-records.sh --arrival exits 0 when the lock is held (arrival queued), so a path unit is never ok
        path = {"LoadState": "loaded", "UnitFileState": "enabled", "ActiveState": "active", "Unit": "p.service"}
        row = cj.inspect("p.path", fake({"p.path": path, "p.service": service()}))
        self.assertEqual(row["state"], "unknown")
        self.assertIn("queues", row["detail"])
        self.assertNotIn(">ok<", cj.render(["p.path"], fake({"p.path": path, "p.service": service()})))

    def test_systemctl_missing_and_garbage_are_unknown(self):
        def missing(args):
            raise FileNotFoundError("systemctl")
        self.assertEqual(cj.inspect("a.timer", missing)["state"], "unknown")
        for out in ("", "garbage\n", "Result=success\n"):
            self.assertEqual(cj.inspect("a.timer", lambda a, out=out: (0, out))["state"], "unknown")
        self.assertEqual(cj.inspect("a.timer", lambda a: (0, None))["state"], "unknown")
        # timer fine but its service unreadable
        self.assertEqual(cj.inspect("a.timer", fake({"a.timer": timer()}))["state"], "unknown")

    def test_render_never_green_for_missing_and_only_runs_show(self):
        runner = fake({})
        html = cj.render(UNITS, runner)
        self.assertEqual(html.count("NOT INSTALLED"), len(UNITS))
        self.assertNotIn(">ok<", html)
        self.assertTrue(all(c[0] == "show" for c in runner.calls))
        self.assertNotIn("<form", html)
        self.assertNotIn("<button", html)
        self.assertIn("job list unknown", cj.render([], runner))

    def test_github_not_configured_without_token(self):
        fetcher = mock.Mock()
        for env in ({}, {cj.REPO_ENV: "o/r"}, {cj.TOKEN_ENV: "t"}, {cj.TOKEN_ENV: "t", cj.REPO_ENV: "bad slug"}):
            self.assertEqual(cj.github_runs(env, fetcher)["state"], "not_configured")
        fetcher.assert_not_called()
        self.assertIn("not configured", cj.render([], fake({}), cj.github_runs({}, fetcher)))

    def test_github_present_with_fake_fetcher(self):
        seen = []

        def fetcher(repo, token):
            seen.append(repo)
            return {"workflow_runs": [
                {"name": "check", "conclusion": "success", "updated_at": "2026-11-07T01:00:00Z"},
                {"name": "production", "conclusion": "failure", "updated_at": "2026-11-06T01:00:00Z"},
                {"name": "check", "conclusion": "failure", "updated_at": "2026-11-01T01:00:00Z"}]}
        env = {cj.TOKEN_ENV: "SECRET-TOKEN-VALUE", cj.REPO_ENV: "example-org/example-site"}
        data = cj.github_runs(env, fetcher)
        self.assertEqual(seen, ["example-org/example-site"])
        states = {r["workflow"]: r["state"] for r in data["rows"]}
        self.assertEqual(states, {"check": "ok", "camera-source-review": "unknown", "production": "failed"})
        html = cj.render([], fake({}), data)
        self.assertNotIn("SECRET-TOKEN-VALUE", html)
        self.assertIn("no run found", html)

    def test_github_failure_and_token_file(self):
        def boom(repo, token):
            raise OSError("secret detail")
        data = cj.github_runs({cj.TOKEN_ENV: "t", cj.REPO_ENV: "o/r"}, boom)
        self.assertEqual(data["state"], "unavailable")
        self.assertNotIn("secret detail", data["reason"])
        with tempfile.TemporaryDirectory() as d:
            good, loose = Path(d, "good"), Path(d, "loose")
            good.write_text("tok\n"); good.chmod(0o600)
            loose.write_text("tok\n"); loose.chmod(0o644)
            self.assertEqual(cj.load_token({cj.TOKEN_FILE_ENV: str(good)}), ("tok", ""))
            self.assertIsNone(cj.load_token({cj.TOKEN_FILE_ENV: str(loose)})[0])
            self.assertIsNone(cj.load_token({cj.TOKEN_FILE_ENV: str(Path(d, "none"))})[0])

    # AGE-3184: the visible page. Fails if a unit name, systemd word or workflow code shows outside Technical details,
    # a job that is turned off, failed or not set up is counted as fine or listed after the working ones, a failed or
    # missing online check reads as passed, or the page says every job worked when the job list is missing.
    def test_visible_page_reads_in_plain_words(self):
        runner = fake({"records-run.timer": timer(), "records-run.service": service(),
                       "records-health.timer": timer(),
                       "records-health.service": service(Result="exit-code", ExecMainStatus="1"),
                       "deflock-backup.timer": timer(UnitFileState="disabled"), "deflock-backup.service": service()})
        github = {"state": "ok", "reason": "", "rows": [
            {"workflow": "check", "state": "ok", "text": "success", "when": "2026-11-07T01:00:00Z"},
            {"workflow": "camera-source-review", "state": "unknown", "text": "no run found", "when": ""},
            {"workflow": "production", "state": "failed", "text": "failure", "when": "2026-11-06T01:00:00Z"}]}
        page = cj.render(["records-run.timer", "records-health.timer", "records-arrival.path", "deflock-backup.timer"],
                         runner, github)
        self.assertEqual(banned_words(page), [])
        self.assertNotIn('class="task-primary"', page)  # nothing to do here but read
        self.assertEqual(visible_text(page[page.index("<main"):]).strip(), (
            "Jobs Each job that runs on its own, and how it went last time. Nothing here starts or stops a job. "
            "5 things need a look Jobs that need a look are listed first. Daily backup · Turned off Last ran Nov 7, "
            "3:00 AM · Next Nov 8, 3:00 AM New mail trigger · Not set up System health check · Failed last time Last "
            "ran Nov 7, 3:00 AM · Next Nov 8, 3:00 AM Scheduled update · Worked last time Last ran Nov 7, 3:00 AM · "
            "Next Nov 8, 3:00 AM Website and code checks Check · Passed Last checked Nov 6, 5:00 PM Camera source "
            "review · Not known No check found Production · Failed Last checked Nov 5, 5:00 PM"))
        for code in ("records-health.timer", "DISABLED", "NOT INSTALLED", "camera-source-review"):
            self.assertIn(code, page)  # the evidence is kept, under Technical details
        ok = fake({"records-run.timer": timer(), "records-run.service": service()})
        shown = visible_text(cj.render(["records-run.timer"], ok))
        self.assertIn("Every job worked last time Scheduled update", shown)
        self.assertIn("Website and code checks Not set up on this console.", shown)
        shown = visible_text(cj.render(["records-run.timer"], ok, {"state": "unavailable", "rows": [], "reason": "x"}))
        self.assertIn("1 thing needs a look Scheduled update", shown)  # the job is fine; the checks could not be read
        self.assertIn("These could not be checked right now.", shown)
        shown = visible_text(cj.render([], ok))
        self.assertIn("The job list could not be found", shown)
        self.assertNotIn("Every job", shown)
        self.assertEqual(banned_words(cj.render(UNITS, fake({}))), [])  # every shipped unit has a plain name

    # AGE-3184 live census 12-15: "8 things need a look", six of them "... · Not set up", one line each. Contract: two or
    # more jobs that are not set up share one line after the other problems and count as one; each stays named; the
    # technical table keeps one row per job. Believable bug: a failed job is folded in or lost, a missing job is not
    # named, or the count drops a real problem.
    def test_jobs_not_set_up_share_one_line(self):
        runner = fake({"records-run.timer": timer(), "records-run.service": service(), "records-health.timer": timer(),
                       "records-health.service": service(Result="exit-code", ExecMainStatus="1")})
        units = ["deflock-site-build.timer", "records-run.timer", "deflock-backup.timer", "records-health.timer",
                 "deflock-deadlines.timer"]
        page = cj.render(units, runner)
        shown = visible_text(page[page.index("<main"):page.index("Website and code checks")])
        self.assertIn("2 things need a look Jobs that need a look are listed first. System health check · Failed last "
                      "time Last ran Nov 7, 3:00 AM · Next Nov 8, 3:00 AM Not set up · Daily backup, Deadline check and "
                      "Website build Scheduled update · Worked last time", shown)
        self.assertEqual(page.count("NOT INSTALLED"), 3)  # Technical details: still one row per job
        self.assertEqual(banned_words(page), [])
        one = visible_text(cj.render(["records-run.timer", "deflock-backup.timer"], runner))
        self.assertIn("1 thing needs a look Jobs that need a look are listed first. Daily backup · Not set up", one)
        self.assertNotIn("Not set up ·", one)  # one job keeps its own line


class JobsHttp(Base):
    request = http_fixture.ManualEvents.request
    close_server = http_fixture.ManualEvents.close_server

    def test_route_nav_and_no_network(self):
        (self.project / "run-outputs" / "run_1").mkdir(parents=True)
        server = serve_export(self.project, "run_1", actor="Operator", system=False)
        server.jobs_hooks = {"runner": fake({}), "environ": {}}
        self.thread = threading.Thread(target=server.serve_forever, daemon=True)
        self.thread.start()
        self.server = server
        self.addCleanup(self.close_server)
        self.origin = "http://127.0.0.1:%d" % server.server_port
        with mock.patch.object(cj.urllib.request, "urlopen", side_effect=AssertionError("no network")):
            status, page, _ = self.request("GET", "/jobs")
            home = self.request("GET", "/")[1]
        self.assertEqual(status, 200)
        self.assertIn("records-run.timer", page)
        self.assertIn("NOT INSTALLED", page)
        self.assertIn("GitHub Actions: not configured", page)
        self.assertEqual(banned_words(page), [])  # the real route, not only the renderer
        self.assertIn('href="/jobs"', home)
        before = server.kept()
        self.assertEqual(self.request("POST", "/jobs", {"csrf_token": server.csrf_token})[0], 404)
        self.assertEqual(server.kept(), before)
