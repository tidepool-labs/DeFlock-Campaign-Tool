"""GET /health over synthetic runtime data, not a live console or pipeline run."""
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
from datetime import timedelta
from pathlib import Path
from unittest import mock

from campaign_tool.records import admin_panel, pipeline_health as ph
from tests.records.test_console_copy import banned_words, visible_text
from tests.records.test_console_jobs import fake, service, timer
from tests.records.test_console_model import RUN
from tests.records.test_console_snapshot import Panel
from tests.records.test_pipeline_health import NOW, report_for


def backup_unit(begun="", ended="", due="", **state):
    """systemctl's answers about the backup unit; the times are of Nov 11, 2026, Pacific, and "" is never since the machine started."""
    begun, ended, due = ("Wed 2026-11-11 %s PST" % at if at else "" for at in (begun, ended, due))
    return fake({"records-backup-check.service": service(InactiveExitTimestamp=begun, InactiveEnterTimestamp=ended, **state),
                 "records-backup-check.timer": timer(LastTriggerUSec=due)})


class HealthPage(Panel):
    def setUp(self):
        super().setUp()
        self.target = self.tmp / "runtime" / "target"
        self.alerts = self.target / "alerts"
        self.alerts.mkdir(parents=True)
        self.report_path = str(self.target / "run-report.json")

    def start_health(self, *, export=False, system=False, backups="", systemd=backup_unit()):
        if backups == "":  # a fresh, whole backup, so that a test about something else meets no other problem
            backups = self.backup_log(self.row())
        server = admin_panel.build_server(project=None if export else str(self.live),
                                          export_root=str(self.root) if export else None,
                                          run_id="auto" if export else "run_1", actor="operator", system=system,
                                          as_of="2026-11-12", run_report_path=self.report_path, backup_alerts_dir=backups)
        self.server = server
        server.jobs_hooks = {"runner": systemd}
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(lambda: (server.shutdown(), server.server_close(), thread.join()))

    def test_daily_check_in_both_console_readers_and_the_private_page(self):
        from datetime import datetime
        from campaign_tool.records import console_oversight, console_page_health, mail_arrival

        runtime = self.target.parent
        runtime.chmod(0o700)
        now = NOW
        options = {"project": str(self.live), "run_report_path": self.report_path, "system": False}

        def readers(expected):
            def page():
                return console_page_health.assessment(options, None, None, now)[0]

            def oversight():
                return console_oversight._load_health(str(self.live), self.target, now)["report"]

            for read in (page, oversight, oversight, page):
                item, = [c for c in read()["checks"] if c["check"] == "mail_poll"]
                self.assertEqual(item, expected)

        readers(ph._check("mail_poll", "unknown", "mail_poll_not_configured"))
        mail_arrival.write_state(str(runtime))
        state = runtime / "mail-poll" / "state.json"
        baseline = json.loads(state.read_text())["updated_at"]
        now = datetime.fromisoformat(baseline)
        readers(ph._check("mail_poll", "ok", "mail_poll_recent", now))
        now, _ = admin_panel.parse_as_of("2026-11-12")
        self.make_export()
        self.start_health(export=True)
        limits = dict(ph.LIMITS, mail_poll_warn_hours=26, mail_poll_stop_hours=50)
        for hours, seconds, level in ((26, 0, "ok"), (26, 1, "warn"), (50, 0, "warn"), (50, 1, "stop"), (1, 0, "ok")):
            stamp = now - timedelta(hours=hours, seconds=seconds)
            state.write_text(json.dumps({"updated_at": stamp.isoformat()}))
            before = state.read_bytes()
            service = ph.assess(runtime_dir=str(runtime), target=self.target.name, mail_store=str(runtime),
                                records_root=self.live / "processing-v1", limits=limits, check_disk=False, now=now)
            normal, = [c for c in service["checks"] if c["check"] == "mail_poll"]
            self.assertEqual(normal["state"], level)
            readers(normal)
            html = self.get("/health")
            self.assertIn("Mail poll: " + level, html)
            self.assertNotIn("Checking email Not set up", visible_text(html))
            self.assertEqual(state.read_bytes(), before)
        self.assertIn("The mailbox check last succeeded on Nov 11 at 3:00 PM Pacific time.", visible_text(html))
        good = state.read_bytes()
        unknown = ph._check("mail_poll", "unknown", "mail_poll_unreadable")
        for invalid in (b'{"updated_at":"2099-01-01T00:00:00+00:00"}', b'{"updated_at":"1990-01-01T00:00:00"}',
                        b'{"unexpected":"private-canary",' + good[1:], b'{"updated_at":null,' + good[1:],
                        good + b" " * 512):
            state.write_bytes(invalid)
            readers(unknown)
            self.assertNotIn("private-canary", self.get("/health"))
        state.write_bytes(good)
        state.chmod(0o644)
        readers(unknown)
        state.chmod(0o600)
        hidden = state.rename(state.with_suffix(".outside"))
        readers(ph._check("mail_poll", "unknown", "mail_poll_never"))
        state.symlink_to(hidden)
        readers(unknown)
        state.unlink()
        state.hardlink_to(hidden)
        readers(unknown)
        state.unlink()
        hidden.rename(state)
        readers(normal)
        elsewhere = state.parent.rename(runtime / "other")
        state.parent.symlink_to(elsewhere, target_is_directory=True)
        readers(unknown)
        self.assertEqual(list(self.alerts.iterdir()), [])

    # Owner: the GET composition. Fails if the engine's optional-check roll-up is copied,
    # a future check is omitted, or one unreadable source hides the others.
    def test_health_verdict_and_failed_source_isolation(self):
        newest = report_for(NOW + timedelta(days=7))
        (self.target / "reports").mkdir()
        (self.target / "reports" / (newest["run_id"] + ".json")).write_text(json.dumps(newest))

        def date_export(dest):
            path = dest / "EXPORT.json"
            path.write_text(json.dumps(dict(json.loads(path.read_text()), exported_at="2026-11-11T00:00:00Z")))

        self.make_export(mutate=date_export)
        self.start_health(export=True, system=True)
        real_open = os.open

        def refuse_alerts(path, flags, *args, **kwargs):
            if path == self.alerts:
                raise PermissionError("alert-error-canary")
            return real_open(path, flags, *args, **kwargs)

        def usage(path):
            if path == self.target.parent:
                raise OSError("disk-error-canary")
            self.assertEqual(Path(path).parent.parent, self.root / "exports")
            self.assertEqual(Path(path).name, "processing-v1")
            return shutil._ntuple_diskusage(120 * ph.GIB, 42 * ph.GIB, 78 * ph.GIB)

        checks = [dict(check="arrival_backlog", state="ok", reason_code="none_waiting", since=None),
                  dict(check="analysis", state="unknown", reason_code="analysis_not_configured", since=None),
                  dict(check="notify", state="warn", reason_code="notify_failed", since=None),
                  dict(check="later_check", state="stop", reason_code="later_reason", since=NOW.isoformat(),
                       free_gib=19.5, path_role="runtime", body="check-body-canary")]
        with (mock.patch.object(os, "open", side_effect=refuse_alerts),
              mock.patch.object(shutil, "disk_usage", side_effect=usage),
              mock.patch.object(ph, "assess") as assess):
            boxes = {4: "<h2>Something has stopped</h2><p>1 thing stopped: another check. The team fixes it. 1 thing also "
                        "needs a look: alerts to the team.</p>",
                     3: "<h2>Needs a look</h2><p>1 thing needs a look from the team: alerts to the team.</p>",
                     2: "<h2>Working, but not everything is set up</h2><p>Every check that is set up is fine. Not set "
                        "up here: document analysis.</p></section>",
                     1: "<h2>Everything is working</h2><p>Every check is fine.</p></section>",
                     0: "<h2>We cannot tell</h2><p>We could not read the system checks. This does not mean "
                        "everything is fine.</p></section>"}
            for count, state in ((4, "stop"), (3, "warn"), (2, "unknown"), (1, "ok"), (0, "unknown")):
                with self.subTest(state=state, count=count):
                    assess.return_value = dict(state="ok", checks=checks[:count], waiting=0)
                    html = self.get("/health")
                    self.assertIn(boxes[count], html)
                    self.assertEqual(html.count('class="task-primary"'), int(count > 2))
                    self.assertEqual(banned_words(html), [])
                    # Unread checks are said once, in the box; no "What is wrong" list repeats it (census 12-16).
                    self.assertEqual(visible_text(html).count("could not read the system checks"), int(count == 0))
                    self.assertEqual("What is wrong" in html, count > 2)
                    self.assertIn("System storage: could not be read. This console's copy: 65% free.", visible_text(html))
                    self.assertIn("A newer update has finished since.", html)
                    self.assertIn(f"Verdict: {state}", html)
                    self.assertIn("Open alerts: unavailable: the alerts directory cannot be read safely.", html)
                    self.assertIn("Runtime: unavailable:", html)
                    self.assertIn("Mounted export: 78.0 GiB free of 120.0 GiB", html)
                    self.assertRegex(html, rf"Console export: run {RUN}, .+? \(24 h ago\)")
                    self.assertIn("Stale: a newer run has completed.", html)
                    self.assertIn(newest["run_id"], html)
            assess.side_effect = ValueError("assessment-error-canary")
            failed = self.get("/health")
            self.assertIn("Health checks: unavailable:", failed)
            self.assertIn("<h2>We cannot tell</h2>", failed)
            self.assertEqual(visible_text(failed).count("could not read the system checks"), 1)
            self.assertNotIn("What is wrong", failed)
            self.assertEqual(banned_words(failed), [])
            self.assertIn("Verdict: unknown", failed)
            self.assertIn("Mounted export: 78.0 GiB free", failed)
            self.assertNotIn("assessment-error-canary", failed)
            assess.side_effect = None
            assess.return_value = dict(state="ok", checks=checks, waiting=0)
            html = self.get("/health")
        ordered = ("Verdict:", "Pipeline checks", "Open alerts", "Backups", "Free disk space", "Console export freshness")
        tech = html.split('<details class="tech"><summary>Technical details</summary>', 1)[1]
        self.assertEqual(re.findall(r"Verdict:|(?<=<h2>)[^<]+", tech), list(ordered))
        self.assertIn('<title>System health</title>', html)
        for fragment in ("Later check: stop", "No description is available for this reason (later_reason).",
                         "Since: 2026-11-04 14:30 PST", "Free: 19.5 GiB", "Filesystem: Runtime",
                         "Waiting arrivals: 0", '<a href="/jobs">Jobs</a>', '<a href="/runs">Run history</a>'):
            self.assertIn(fragment, html)
        for canary in ("alert-error-canary", "disk-error-canary", "check-body-canary", str(self.tmp)):
            self.assertNotIn(canary, html)

    # Owner: the page's alert metadata projection. A cleared, misnamed, nonregular,
    # invalid or symlinked entry must not become an open alert or leak its payload.
    def test_health_open_alert_timestamps_and_safe_projection(self):
        first, last = "2026-07-01T22:00:00Z", "2026-11-04T22:30:00+00:00"

        def put(check, reason, state, name=None, **extra):
            path = self.alerts / (name or f"health-{check}-{reason}.json")
            data = dict(schema=ph.ALERT_SCHEMA, check=check, reason_code=reason, state=state,
                        first_seen=first, last_seen=last, body="alert-body-canary")
            path.write_text(json.dumps(dict(data, **extra)))
            return path

        valid = put("mail_poll", "mail_poll_stale", "stop")
        put("notify", "notify_failed", "warn")
        put("notify", "notify_failed", "cleared", "health-notify-notify_failed.cleared.json")
        put("analysis", "analysis_stale", "stop", "health-schedule-missed_slot.json")
        put("notify", "notify_failed", "warn", "health-notify-notify_failed.json\n")
        put("run_failures", "latest_run_failed", "warn", last_seen="2026-11-04T22:00:00")
        (self.alerts / "health-mail_poll-mail_poll_unreadable.json").symlink_to(valid)
        os.mkfifo(self.alerts / "health-analysis-analysis_stale.json")
        before = {path: path.read_bytes() for path in self.alerts.iterdir() if path.is_file()}
        self.start_health()
        with (mock.patch.object(shutil, "disk_usage", side_effect=AssertionError("disk disabled")),
              mock.patch.object(ph, "_disk", side_effect=AssertionError("disk check disabled")),
              mock.patch.object(subprocess, "Popen", side_effect=AssertionError("no subprocess"))):
            html = self.get("/health")
        alerts = html.split("Open alerts</h2>", 1)[1].split("<h2>", 1)[0]
        self.assertEqual(alerts.count("First seen:"), 2)
        for fragment in ("Mail poll: stop", "Notify: warn", "First seen: 2026-07-01 15:00 PDT",
                         "Last seen: 2026-11-04 14:30 PST", "6 entries not shown"):
            self.assertIn(fragment, alerts)
        for fragment in ("alert-body-canary", "analysis_stale", str(self.tmp), "<form"):
            self.assertNotIn(fragment, html)
        self.assertIn("Disk checks are disabled", html)
        self.assertIn("Console export: unavailable: this console is serving live project data.", html)
        self.assertEqual({path: path.read_bytes() for path in self.alerts.iterdir() if path.is_file()}, before)

    # Owner: the freshness comparison as served, including the real engine's check from the pin.
    # Fails if an absent history is called current or the engine still treats a pinned export as unconfigured.
    def test_health_compares_the_pin_only_to_usable_run_evidence(self):
        def date_export(dest):
            path = dest / "EXPORT.json"
            path.write_text(json.dumps(dict(json.loads(path.read_text()), exported_at="2026-11-11T23:00:00Z")))

        self.make_export(mutate=date_export)
        self.start_health(export=True)
        report = dict(report_for(NOW + timedelta(days=7)), run_id=RUN)
        Path(self.report_path).write_text(json.dumps(report))
        html = self.get("/health")
        self.assertIn("Console export: ok", html)
        self.assertIn("Run comparison: unavailable:", html)
        self.assertIn("We could not compare it with the newest update.", html)
        self.assertNotIn("Current:", html)
        archive = self.target / "reports"
        archive.mkdir()
        (archive / (RUN + ".json")).write_text(json.dumps(report))
        html = self.get("/health")
        self.assertIn("Current: the export matches that run.", html)
        self.assertIn("It is the newest update.", html)

    # Owner: one list keeps the check's own result (AGE-3184 #2595 RETURN: a copy still within its grace window read
    # only "... A newer update has finished since." or "could not compare"). Fails if the pending sentence is dropped,
    # or if "shows the newest update" is dropped when the comparison cannot confirm it.
    def test_data_line_keeps_a_pending_copy_and_an_unconfirmed_current_result(self):
        def date_export(dest):
            path = dest / "EXPORT.json"
            path.write_text(json.dumps(dict(json.loads(path.read_text()), exported_at="2026-11-11T23:00:00Z")))

        self.make_export(mutate=date_export)
        self.start_health(export=True)
        Path(self.report_path).write_text(json.dumps(dict(report_for(NOW + timedelta(days=7)), run_id=RUN)))
        pending = dict(check="console_export", state="ok", reason_code="console_export_pending", since=None)
        current = dict(pending, reason_code="console_export_current")
        for check, first in ((pending, "The newest update is still being copied to this console. "),
                             (current, "This console shows the newest update. ")):
            with self.subTest(check["reason_code"]), \
                    mock.patch.object(ph, "assess", return_value=dict(state="ok", checks=[check], waiting=0)):
                shown = visible_text(self.get("/health"))
                self.assertIn("This console's data " + first + "This console shows data copied", shown)
                self.assertIn("We could not compare it with the newest update.", shown)
                self.assertEqual(shown.split("Technical details")[0].count("This console's data"), 1)

    # Owner: the data-age line in the page's own words (AGE-3184 census 12-16: "(0 hours ago)" under a header that
    # said "(less than an hour ago)"). Fails if a fresh copy reads as 0 hours, or the line and header disagree.
    def test_data_age_line_uses_the_header_words(self):
        from types import SimpleNamespace

        from campaign_tool.records import console_data_age, console_page_health as cph
        now = NOW
        for age, shown in ((timedelta(minutes=20), "less than an hour ago"), (timedelta(hours=1), "1 hour ago"),
                           (timedelta(hours=5), "5 hours ago"), (timedelta(days=3), "3 days ago")):
            with self.subTest(age=age):
                pin = SimpleNamespace(exported_at=(now - age).isoformat(), run_id=RUN)
                line = cph._plain_data(pin, str(self.tmp / "no-such-target"), now)
                self.assertIn("(%s)." % shown, line)
                self.assertEqual(console_data_age._ago(age), shown)  # the header's words for the same age
                self.assertNotIn("0 hours", line)
                self.assertIn("We could not compare it with the newest update.", line)  # no history: unchanged

    # Owner: the plain-words page (AGE-3184). G reads whether everything is working and, if not, what is wrong,
    # worst first, with one button to it. Fails if a check name, state or reason code, a run id or a path shows
    # outside Technical details, if a stopped check is listed after a warning, or if a check that is not set up
    # reads as working.
    def test_page_says_in_plain_words_what_is_wrong_worst_first(self):
        self.start_health()
        checks = [dict(check="arrival_backlog", state="ok", reason_code="none_waiting", since=None),
                  dict(check="mail_poll", state="unknown", reason_code="mail_poll_unreadable", since=None),
                  dict(check="notify", state="warn", reason_code="notify_failed", since=None),
                  dict(check="analysis", state="unknown", reason_code="analysis_not_configured", since=None),
                  dict(check="later_check", state="stop", reason_code="later_reason", since=NOW.isoformat())]
        with mock.patch.object(ph, "assess", return_value=dict(state="ok", checks=checks, waiting=0)):
            html = self.get("/health")
        self.assertIn('<section class="task"><h2>Something has stopped</h2><p>1 thing stopped: another check. The team fixes it.'
                      ' 1 thing also needs a look: alerts to the team. We cannot tell how 1 more thing is doing: '
                      'checking email.</p><a class="task-primary" href="#problems">See what is wrong</a></section>', html)
        self.assertEqual(html.count('id="problems"'), 1)
        shown = visible_text(html)
        self.assertIn("What is wrong Another check Stopped since Nov 4, 2:30 PM. We do not have a plain description "
                      "of this result yet; Technical details has its code. Alerts to the team Needs a look. An alert "
                      "to the team failed to send, and none has worked since. Checking email Could not be read. We "
                      "could not read when email was last checked.", shown)
        self.assertIn("Working or not set up · 3 New documents No new documents are waiting. Backups The last backup is "
                      "whole and was checked. It ended on Nov 11 at 1:00 PM Pacific time (3 hours ago). Document analysis "
                      "Document analysis is not set up here. "
                      "Other checks Storage space Storage is not checked on this console. This console's data This "
                      "console shows live data.", shown)
        self.assertEqual(banned_words(html), [])
        self.assertIn("later_reason", html)  # the code stays, under Technical details
        from campaign_tool.records import console_page_health as page
        two = [dict(check="last_run", state="stop", reason_code="no_recent_run"),
               dict(check="disk", state="stop", reason_code="disk_critical"),
               dict(check="notify", state="warn", reason_code="notify_failed")]
        self.assertIn("<p>2 things stopped: records updates and storage space. The team fixes them. 1 thing also needs "
                      "a look: alerts to the team.</p>", page._task_box(two))

    # Owner: one list (AGE-3184 live 12-17: "Storage space" and "This console's data" were each listed under Working
    # and again under Other checks). Fails if a check's extra line is said twice or lost, whether the check works or not.
    def test_a_check_says_its_extra_line_once(self):
        self.start_health()
        fine = [dict(check="disk", state="ok", reason_code="disk_ok", since=None),
                dict(check="console_export", state="ok", reason_code="console_export_current", since=None)]
        with mock.patch.object(ph, "assess", return_value=dict(state="ok", checks=fine, waiting=0)):
            shown = visible_text(self.get("/health"))
        self.assertIn("Working or not set up · 3 Storage space There is enough storage space. Storage is not checked "
                      "on this console. This console's data This console shows live data.", shown)
        self.assertNotIn("Other checks", shown)
        for name in ("Storage space", "This console's data"):
            self.assertEqual(shown.split("Technical details")[0].count(name), 1, name)
        wrong = [dict(check="disk", state="stop", reason_code="disk_critical", since=None), fine[1]]
        with mock.patch.object(ph, "assess", return_value=dict(state="ok", checks=wrong, waiting=0)):
            html = self.get("/health")
        shown = visible_text(html)
        self.assertIn("What is wrong Storage space Stopped. Storage is almost full. Storage is not checked on this "
                      "console. Working or not set up · 2 This console's data This console shows live data.", shown)
        self.assertNotIn("Other checks", shown)
        self.assertEqual(shown.split("Technical details")[0].count("Storage space"), 1)  # the row only
        # Only extra lines no check names stay under Other checks (no system checks read: both do).
        with mock.patch.object(ph, "assess", return_value=dict(state="ok", checks=[], waiting=0)):
            shown = visible_text(self.get("/health"))
        self.assertIn("Other checks Storage space Storage is not checked on this console. This console's data This "
                      "console shows live data.", shown)
        self.assertEqual(banned_words(html), [])

    # Owner: the Agency mail row says the mail facts in the words the rest of the console uses (AGE-3184 live 12-17:
    # it read "Mail filed in the last day took at least an hour to reach intake.", "exported inbox check", "off the
    # timeline"). Fails if any agency mail reason shows the engine's words, or a reason has no plain sentence.
    def test_agency_mail_row_says_what_happened_not_intake_or_timeline(self):
        from campaign_tool.records import console_page_health as page
        codes = sorted(k for k in page.REASONS if k.startswith("agency_mail_"))
        self.assertEqual(len(codes), 6)
        self.start_health()
        for code in codes:
            with self.subTest(code):
                state = "ok" if code == "agency_mail_filed" else "unknown" if code.endswith("unavailable") else "warn"
                checks = [dict(check="agency_mail", state=state, reason_code=code, since=None),
                          dict(check="notify", state="ok", reason_code="notify_ok", since=None)]
                with mock.patch.object(ph, "assess", return_value=dict(state=state, checks=checks, waiting=0)):
                    html = self.get("/health")
                shown = visible_text(html)
                self.assertIn(page.SAYS[code], shown)
                self.assertNotEqual(page.SAYS[code], page.REASONS[code])
                for engine in ("intake", "timeline", "exported", "inbox"):
                    self.assertNotIn(engine, page.SAYS[code].lower())
                self.assertNotIn(page.REASONS[code], shown)
                self.assertEqual(banned_words(html), [])
        late = page.SAYS["agency_mail_late_intake"]
        self.assertEqual(late, "In the last day, at least one email reached What happened more than an hour after it "
                               "came in.")
        # the row says what the mail line at the top of the same page says, word for word, where they share a fact
        from campaign_tool.records import mail_coverage
        self.assertEqual(page.SAYS["agency_mail_filed"], mail_coverage.words({"unhandled": 0}))
        self.assertEqual(page.SAYS["agency_mail_unavailable"], mail_coverage.words({}))

    # Owner: the box counts every row under "What is wrong" (live readback 12-13: "2 things need a look" sat above
    # three problems, and a check that is not set up read "Could not be read. ... is not set up here"). Fails if a
    # less serious problem is left out of the box, or if a counted check that is not set up says it could not be read.
    def test_box_names_every_problem_and_not_set_up_reads_as_such(self):
        self.start_health()
        checks = [dict(check="schedule", state="warn", reason_code="schedule_degraded", since=None),
                  dict(check="analysis", state="warn", reason_code="analysis_error", since=None),
                  dict(check="mail_poll", state="unknown", reason_code="mail_poll_not_configured", since=None),
                  dict(check="notify", state="ok", reason_code="notify_ok", since=None)]
        with mock.patch.object(ph, "assess", return_value=dict(state="warn", checks=checks, waiting=0)):
            html = self.get("/health")
        self.assertIn("<h2>Needs a look</h2><p>2 things need a look from the team: update schedule and document "
                      "analysis. We cannot tell how 1 more thing is doing: checking email.</p>", html)
        shown = visible_text(html)
        self.assertIn("Checking email Not set up. So we cannot tell whether new email is being picked up.", shown)
        self.assertNotIn("Could not be read", shown)
        self.assertEqual(html.count('class="task-primary"'), 1)
        self.assertEqual(banned_words(html), [])
        from campaign_tool.records import console_page_health as page
        unread = [dict(check="last_run", state="stop", reason_code="no_recent_run"),
                  dict(check="mail_poll", state="unknown", reason_code="mail_poll_unreadable"),
                  dict(check="disk", state="unknown", reason_code="disk_unreadable")]
        self.assertIn("<p>1 thing stopped: records updates. The team fixes it. We cannot tell how 2 more things are "
                      "doing: checking email and storage space.</p>", page._task_box(unread))
        self.assertIn("Could not be read. We could not read when email was last checked.", page._problem(unread[1]))

    AT = "2026-11-11T21:00:00+00:00"  # three hours before the page's clock

    def row(self, code="BACKUP_OK", at=AT, **more):
        """One row as `records backup-daily` writes it; a failed one has a code and a time only."""
        full = dict(set="set-canary.json", manifest_sha256="d1" * 32, files=24430, gaps=0, new_kinds=3, new_bytes=1,
                    sqlite_snapshots=3, skipped={"outside": 10, "lock": 2})
        return json.dumps({**(full if code in ("BACKUP_OK", "BACKUP_GAPS", "BACKUP_IMPORTED") else {}), "code": code, "at": at, **more})

    def backup_log(self, *lines, end="\n"):
        path = Path(tempfile.mkdtemp(prefix="backup-alerts-", dir=self.tmp))
        if lines:
            (path / "backup-digests.jsonl").write_text("\n".join(lines) + end)
        return str(path)

    # Owner: the Backups line. Fails if a backup that failed, has gaps, is old, was never made or cannot be read looks good,
    # if a row of the one-time import passes for a daily one, or if the page shows a path, a name or a whole digest.
    def test_backups_show_the_last_daily_run_and_its_age(self):
        ok, unread = self.row(), "Could not be read. We could not read how the last backup went."
        ended = " It ended on Nov 11 at 1:00 PM Pacific time (3 hours ago)."
        never, gaps = "Stopped. No daily backup has been made yet.", self.row("BACKUP_GAPS", gaps=2)
        cases = (
            ("fresh", self.backup_log(gaps, ok), "ok", "backup_ok", "The last backup is whole and was checked." + ended),
            ("36 hours", self.backup_log(self.row(at="2026-11-10T12:00:00+00:00")), "ok", "backup_ok", "(36 hours ago)."),
            ("older", self.backup_log(self.row(at="2026-11-10T11:59:59+00:00")), "stop", "backup_stale",
             "Stopped. The last backup is more than 36 hours old. It ended on Nov 10 at 3:59 AM Pacific time (36 hours ago)."),
            ("gaps", self.backup_log(ok, gaps), "stop", "backup_gaps",
             "Stopped. The last backup has gaps: at least one file is missing or damaged." + ended),
            ("failed", self.backup_log(ok, self.row("BACKUP_FAILED:object_damaged:0123456789ab")), "stop", "backup_failed",
             "Stopped. The last backup failed." + ended),
            ("no log", self.backup_log(), "stop", "backup_none", never),
            ("empty", self.backup_log("", end=""), "stop", "backup_none", never),
            ("only the import", self.backup_log(self.row("BACKUP_IMPORTED"), self.row("BACKUP_GAPS", imported=True),
                                                self.row("BACKUP_FAILED:disk_low", imported=True)), "stop", "backup_none", never),
            ("import after a good one", self.backup_log(ok, self.row("BACKUP_IMPORTED"), self.row("BACKUP_GAPS", imported=True)),
             "ok", "backup_ok", "The last backup is whole and was checked." + ended),
            ("import after a failed one", self.backup_log(self.row("BACKUP_FAILED:disk_low"), self.row("BACKUP_IMPORTED", imported=True)),
             "stop", "backup_failed", "Stopped. The last backup failed." + ended),
            ("cut last line", self.backup_log(ok, ok[:40], end=""), "unknown", "backup_log_unreadable", unread),
            ("cut line before a good one", self.backup_log(ok[:40], ok), "ok", "backup_ok", "The last backup is whole and was checked." + ended),
            ("from the future", self.backup_log(self.row(at="2026-11-12T00:00:01+00:00")), "unknown", "backup_log_unreadable", unread),
            ("no time zone", self.backup_log(self.row(at="2026-11-11T21:00:00")), "unknown", "backup_log_unreadable", unread),
            ("unknown code", self.backup_log(self.row("BACKUP_OK /srv/path-canary")), "unknown", "backup_log_unreadable", unread),
            ("no object", self.backup_log("[1]"), "unknown", "backup_log_unreadable", unread),
            ("unreadable", self.backup_log(ok), "unknown", "backup_log_unreadable", unread),
            ("console without the path", None, "unknown", "backup_alerts_not_configured",
             "Not set up. So we cannot tell whether our records are backed up."))
        fine = [dict(check="notify", state="ok", reason_code="notify_ok", since=None)]
        boxes = {"ok": "<h2>Everything is working</h2>", "stop": "<h2>Something has stopped</h2><p>1 thing stopped: backups. ",
                 "unknown": "<h2>Some checks could not be read</h2><p>1 check could not be read. This does not mean it is fine.</p>"}
        real_open = os.open

        def refuse(path, *args, **kwargs):
            if str(path).startswith(str(self.tmp)) and str(path).endswith("backup-digests.jsonl"):
                raise PermissionError("path-canary")
            return real_open(path, *args, **kwargs)

        for name, directory, state, reason, words in cases:
            with self.subTest(name), mock.patch.object(ph, "assess", return_value=dict(state="ok", checks=fine)), \
                    mock.patch.object(os, "open", side_effect=refuse if name == "unreadable" else real_open):
                self.start_health(backups=directory)
                html = self.get("/health")
                shown = visible_text(html).split("Technical details")[0]
                self.assertIn(boxes[state], html)
                self.assertIn("Backups " + words if name != "36 hours" else words, shown)
                self.assertEqual((shown.count("Backups"), "What is wrong" in shown), (1, state != "ok"))
                section = html.split("Backups</h2>", 1)[1].split("<h2>", 1)[0]
                self.assertIn("Backup: %s (%s)" % (state, reason), section)
                self.assertEqual("Digest: d1d1d1d1d1d1<" in section.replace("</p>", "<"), reason in ("backup_ok", "backup_stale", "backup_gaps"))
                if name in ("gaps", "failed"):
                    self.assertIn("Code: BACKUP_GAPS; Ended: 2026-11-11 13:00 PST; Files: 24430; Gaps: 2; New kinds of file: 3; "
                                  "Folders left out on purpose: 10; " if name == "gaps" else "Code: BACKUP_FAILED:object_damaged:0123456789ab; Ended", section)
                self.assertEqual(banned_words(html), [])
                for canary in ("canary", "d1" * 7, "backup-digests", str(self.tmp)):
                    self.assertNotIn(canary, html)

    # Owner: a backup that failed outside its own job, so without a row in the log (review of #2673). Fails if the good row
    # before it still counts, if a run with a row of its own is told twice, or if "not known" looks good.
    def test_a_backup_that_left_no_row_is_not_hidden_by_the_good_one_before(self):
        good, by_hand = self.row(), self.row(at="2026-11-11T22:40:00+00:00")  # 1:00 PM and 2:40 PM; the page's clock is 4:00 PM
        failed = dict(begun="14:10:00", ended="14:10:01", due="14:10:00", ActiveState="failed", Result="exit-code")
        lost = ("stop", "backup_no_result", "Stopped. The last backup failed and left no result. The last result is from Nov 11 at "
                                            "1:00 PM Pacific time (3 hours ago).")
        unsure = ("unknown", "backup_unconfirmed", "Could not be read. The last result is good, but we cannot tell whether a later "
                  "backup failed. The last result is from Nov 11 at 1:00 PM Pacific time (3 hours ago).")
        whole = "The last backup is whole and was checked. It ended on Nov 11 at "
        cases = (
            ("Docker did not start", [good], backup_unit(**failed, ExecMainStatus="125"), *lost),
            ("ended at the time limit", [good], backup_unit(**{**failed, "ended": "14:55:00", "Result": "timeout"}), *lost),
            ("killed", [good], backup_unit(**{**failed, "Result": "signal", "ExecMainStatus": "9"}), *lost),
            ("failed by hand, after the timer's good one", [good], backup_unit(**{**failed, "due": "12:50:00"}), *lost),
            ("failed after one with gaps", [self.row("BACKUP_GAPS", gaps=2)], backup_unit(**failed), *lost),
            ("the next one runs", [good], backup_unit("15:30:00", "14:10:01", "14:10:00", ActiveState="activating"), *lost),
            ("the machine started again", [good], backup_unit(due="14:10:00"), *unsure),
            ("the same, and the next one runs", [good], backup_unit("15:30:00", due="14:10:00", ActiveState="activating"), *unsure),
            ("by hand after it", [good, by_hand], backup_unit("14:30:00", "14:40:02", "14:10:00"), "ok", "backup_ok", whole + "2:40 PM"),
            ("whole, then its container hung until the time limit", [good, by_hand], backup_unit(
                "14:30:00", "15:15:00", "14:30:00", ActiveState="failed", Result="timeout"), "ok", "backup_ok", whole + "2:40 PM"),
            ("by hand without the unit", [good, by_hand], backup_unit(**failed), "ok", "backup_ok", whole + "2:40 PM"),
            ("a row of its own", [good, self.row("BACKUP_FAILED:disk_low", at="2026-11-11T22:10:01+00:00")], backup_unit(**failed),
             "stop", "backup_failed", "Stopped. The last backup failed. It ended on Nov 11 at 2:10 PM"),
            ("today's runs", [good], backup_unit("15:30:00", "13:00:02", "15:30:00", ActiveState="activating"), "ok", "backup_ok", whole + "1:00 PM"),
            ("the machine was off at the hour", [good], backup_unit(due="12:50:00"), "ok", "backup_ok", whole + "1:00 PM"),
            ("systemd does not answer", [good], mock.Mock(side_effect=OSError), *unsure),
            ("--no-system", [good], None, *unsure),
            ("no unit here", [good], fake({"records-backup-check.service": dict(  # as systemctl answers for a unit it does not know
                LoadState="not-found", ActiveState="inactive", InactiveExitTimestamp="", InactiveEnterTimestamp="")}), *unsure),
            ("a time nobody can read", [good], fake({"records-backup-check.service": service(InactiveExitTimestamp="?", InactiveEnterTimestamp=""),
                                                     "records-backup-check.timer": timer(LastTriggerUSec="")}), *unsure),
            ("no answer, but the log is enough", [self.row("BACKUP_FAILED:disk_low")], None, "stop", "backup_failed",
             "Stopped. The last backup failed. It ended on Nov 11 at 1:00 PM"))
        fine = [dict(check="notify", state="ok", reason_code="notify_ok", since=None)]
        for name, rows, systemd, state, reason, words in cases:
            with self.subTest(name), mock.patch.object(ph, "assess", return_value=dict(state="ok", checks=fine)), \
                    mock.patch.object(subprocess, "run", side_effect=AssertionError("no systemctl")):
                self.start_health(backups=self.backup_log(*rows), systemd=systemd)
                html = self.get("/health")
                shown = visible_text(html).split("Technical details")[0]
                self.assertIn("Backups " + words, shown)
                self.assertEqual(("Everything is working" in shown, "What is wrong" in shown), (state == "ok", state != "ok"))
                self.assertIn("Backup: %s (%s)<br>%sCode: " % (state, reason, "Last row: " * (words in (lost[2], unsure[2]))), html)
                self.assertEqual(banned_words(html), [])

    # Owner: the moment a run ends. Fails if the log is read before systemd is asked: a good run would read as a lost one.
    def test_a_backup_that_ends_while_the_page_opens_is_not_a_lost_one(self):
        folder, ended = self.backup_log(self.row()), backup_unit("15:30:00", "15:40:02", "15:30:00")

        def systemd(args):
            Path(folder, "backup-digests.jsonl").write_text(self.row(at="2026-11-11T23:40:00+00:00") + "\n")
            return ended(args)

        self.start_health(backups=folder, systemd=systemd)
        self.assertIn("Backup: ok (backup_ok)", self.get("/health"))

    # Owner: the summary with other problems beside the backup (AGE-3184 #2304 review). Fails if a missing assessment hides
    # the backup, or if the box leaves one of two problems out.
    def test_summary_counts_the_backup_with_other_checks(self):
        failed = self.backup_log(self.row("BACKUP_FAILED:disk_low"))
        stopped = [dict(check="last_run", state="stop", reason_code="no_recent_run", since=None)]
        cases = ((failed, [], "<p>1 thing stopped: backups. The team fixes it. We cannot tell how 1 more thing is doing: system checks.</p>",
                  "What is wrong Backups Stopped. The last backup failed."),
                 (failed, stopped, "<p>2 things stopped: records updates and backups. The team fixes them.</p>", "Backups Stopped. The last"),
                 (self.backup_log("{"), [], "<h2>We cannot tell</h2>", "What is wrong Backups Could not be read."))
        for directory, checks, box, line in cases:
            with self.subTest(box), mock.patch.object(ph, "assess", return_value=dict(state="ok", checks=checks)):
                self.start_health(backups=directory)
                html = self.get("/health")
                self.assertIn(box, html)
                self.assertIn(line, visible_text(html))
                self.assertEqual(banned_words(html), [])

    def backup_dir(self, name="backup-alerts"):
        path = self.tmp / name
        path.mkdir(mode=0o700)
        return path

    # Owner: option validation. Fails if a relative, missing, symlinked or console-write-overlapping directory
    # starts a server, or if the refusal comes after bind.
    def test_backup_alert_option_refuses_invalid_roots(self):
        good = self.backup_dir()
        server = admin_panel.build_server(project=str(self.live), run_id="run_1", actor="operator", backup_alerts_dir=str(good))
        self.addCleanup(server.server_close)
        self.assertEqual(server.backup_alerts_dir, str(good))
        link = self.tmp / "link"
        link.symlink_to(good)
        inside = self.live / "backup-alerts"
        inside.mkdir()
        file = self.tmp / "file"
        file.write_text("x")
        for bad in ("backup-alerts", str(self.tmp / "missing"), str(link), str(file), str(inside), str(self.live),
                    str(self.live.parent), os.sep):  # os.sep: the filesystem root holds every write root
            with self.subTest(bad=bad), mock.patch("http.server.HTTPServer", side_effect=AssertionError("bound")):
                with self.assertRaises(admin_panel.PanelError) as raised:
                    admin_panel.build_server(project=str(self.live), run_id="run_1", actor="operator", backup_alerts_dir=bad)
                self.assertEqual(raised.exception.code, "backup_alerts_dir_invalid")
        self.make_export()
        (self.root / "inner").mkdir()
        with self.assertRaises(admin_panel.PanelError) as raised:
            admin_panel.build_server(export_root=str(self.root), run_id="auto", actor="operator",
                                     backup_alerts_dir=str(self.root / "inner"))
        self.assertEqual(raised.exception.code, "backup_alerts_dir_invalid")
        with mock.patch("sys.stderr") as err:
            self.assertEqual(admin_panel.main(["--project", str(self.live), "--run-id", "run_1", "--actor", "operator",
                                               "--backup-alerts-dir", "relative"]), 2)
        self.assertIn("backup_alerts_dir_invalid", "".join(call.args[0] for call in err.write.call_args_list))
