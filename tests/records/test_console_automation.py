"""Automation page acceptance on synthetic metadata; no real records, network or units."""
import json
import os
import re
import tempfile
import threading
import unittest
from contextlib import nullcontext
from datetime import timedelta
from pathlib import Path
from unittest import mock

from campaign_tool.records import console_automation as ca
from tests.records.test_console_jobs import fake, timer, service
from tests.records.test_console_copy import banned_words, visible_text
from tests.records import test_console_manual_events as http_fixture
from tests.records.export_console import serve_export
from tests.records.test_admin_panel import Base as HttpBase
from tests.records.test_pipeline_health import NOW, report_for
from tests.records.test_console_snapshot import Panel, tree_state, OpenSpy


class Automation(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = self.root / "run-report.json"
        self.data = report_for(NOW - timedelta(minutes=5))
        self.put()
        self.runner = fake({"records-run.timer": timer(), "records-run.service": service()})

    def put(self):
        self.path.write_text(json.dumps(self.data))

    def archive(self):
        """Save the current report in the reports list /run reads (the run itself writes both)."""
        (self.root / "reports").mkdir(exist_ok=True)
        (self.root / "reports" / (self.data["run_id"] + ".json")).write_text(json.dumps(self.data))

    def model(self):
        return ca.load(self.path, units=["records-run.timer", "records-health.timer"], runner=self.runner, now=NOW)

    def test_report_and_units_match_sources_without_implying_substeps(self):
        self.data["stages"][4].update(status="warn", error_code="EXTRACT_NOT_ACCEPTED",
                                      counts={"input": 3, "output": 1, "failed": 2, "skipped": 0})
        self.data["overall_status"] = "warn"
        self.data["needs_g"] = [{"stage": "extract", "code": "EXTRACT_NOT_ACCEPTED", "count": 2, "severity": "action"}]
        self.put()
        model = self.model()
        self.assertEqual(model["report"]["data"]["stages"], self.data["stages"])
        self.assertEqual([(r["unit"], r["state"]) for r in model["timers"]],
                         [("records-health.timer", "not_installed"), ("records-run.timer", "ok")])
        page = ca.render(model)
        for value in (self.data["run_id"], self.data["finished_at"], "EXTRACT_NOT_ACCEPTED", "(needs G)",
                      "NOT INSTALLED", "2026-11-08", "UNKNOWN (not separately reported)", "semantic acceptance"):
            self.assertIn(value, page)
        for name in ca.UNREPORTED:
            self.assertIn(name, page)
        self.assertTrue(all(call[0] == "show" for call in self.runner.calls))
        self.assertNotIn("<form", page)

    def test_old_success_is_historical_and_exact_age_boundary(self):
        for hours, stale in ((ca.STALE_HOURS, False), (ca.STALE_HOURS + 1, True)):
            self.data = report_for(NOW - timedelta(hours=hours))
            self.put()
            model = self.model()
            self.assertEqual(model["report"]["state"] == "stale", stale)
            self.assertEqual("ok (historical)" in ca.render(model), stale)

    def test_missing_bad_shape_canary_and_future_report_are_unknown(self):
        for raw in ("bad json", "[]", json.dumps(dict(self.data, private_text="CANARY-secret")),
                    json.dumps(report_for(NOW + timedelta(seconds=1))),
                    json.dumps(dict(self.data, finished_at="2026-99-99T00:00:00Z"))):
            self.path.write_text(raw)
            model = self.model()
            self.assertIsNone(model["report"]["data"])
            page = ca.render(model)
            self.assertIn("Run report unavailable", page)
            self.assertNotIn("CANARY-secret", page)
            self.assertIn("records-run.timer", page)  # sources fail independently
        self.path.unlink()
        self.assertIsNone(self.model()["report"]["data"])
        self.assertEqual(ca.report(None, NOW)["code"], "run_report_not_configured")

    def test_no_follow_nonregular_or_oversized_metadata(self):
        self.path.unlink()
        real = self.root / "real.json"
        real.write_text(json.dumps(self.data))
        self.path.symlink_to(real)
        self.assertIsNone(self.model()["report"]["data"])
        self.path.unlink()
        os.mkfifo(self.path)
        self.assertIsNone(self.model()["report"]["data"])
        self.path.unlink()
        self.path.write_bytes(b" " * (ca.pipeline_health.MAX_JSON_BYTES + 1))
        self.assertIsNone(self.model()["report"]["data"])

    def test_open_cleared_and_notify_markers_are_distinguished_without_writes(self):
        self.data["stages"][4].update(status="warn", error_code="EXTRACT_NOT_ACCEPTED")
        self.data["overall_status"] = "warn"
        self.put()
        alerts = self.root / "alerts"
        alerts.mkdir()
        open_alert = {"schema": ca.pipeline_health.ALERT_SCHEMA, "check": "last_run", "reason_code": "no_recent_run",
                      "state": "warn"}
        warning = "health-last_run-no_recent_run.json"
        marker = "notify-failed-run_1.json"
        (alerts / warning).write_text(json.dumps(open_alert))
        (alerts / "health-last_run-run_recent.cleared.json").write_text("never read me")
        (alerts / marker).write_text("CANARY-private-body")
        before = {p.name: p.read_bytes() for p in alerts.iterdir()}
        model = self.model()
        self.assertEqual(model["alarms"], {"state": "read", "rows": [("last_run", "no_recent_run", "warn")],
                                           "notify_markers": 1})
        page = ca.render(model)
        self.assertIn("Saved health alarms: 1.", page)
        self.assertIn("<td>last_run</td><td>no_recent_run (warn)</td>", page)
        self.assertIn("<td>Notify failure markers</td><td>1 (historical; resolution unknown)</td>", page)
        self.assertIn("<li>No update has finished in the last 26 hours.</li>", page)
        self.assertIn("<li>The summary message could not be sent once before. It may be fixed now.</li>", page)
        self.assertNotIn("CANARY-private-body", page)
        self.assertEqual(before, {p.name: p.read_bytes() for p in alerts.iterdir()})

        # An invalid matching file after good entries must not leak a partial scan.
        bad = "health-last_run-invalid.json"
        (alerts / bad).write_text("{")
        with os.scandir(alerts) as entries:
            by_name = {entry.name: entry for entry in entries}
        ordered = (by_name[warning], by_name[marker], by_name[bad])
        with mock.patch.object(ca.os, "scandir", return_value=nullcontext(iter(ordered))):
            model = self.model()
        page = ca.render(model)
        self.assertIn("Saved health alarms: UNKNOWN", page)
        gaps = page.split('<h2>Stages</h2>')[0]
        self.assertIn("<td>extract</td><td>EXTRACT_NOT_ACCEPTED</td>", gaps)
        self.assertIn("<td>records-health.timer</td><td>NOT INSTALLED", gaps)
        self.assertEqual([label for label in ("last_run", "no_recent_run", "Notify failure markers",
                                              "No update has finished", "summary message could not be sent")
                          if label in page], [], "refused scan rendered partial alarm evidence")
        self.assertEqual(model["alarms"], {"state": "unknown", "rows": [], "notify_markers": 0})

    def test_alarm_missing_invalid_symlink_and_cap_never_zero(self):
        self.assertEqual(self.model()["alarms"]["state"], "unknown")
        alerts = self.root / "alerts"
        alerts.mkdir()
        self.assertEqual(self.model()["alarms"]["state"], "read")
        bad = alerts / "health-last_run-no_recent_run.json"
        bad.write_text('{"schema":"wrong","private":"CANARY-secret"}')
        self.assertEqual(self.model()["alarms"]["state"], "unknown")
        bad.unlink()
        bad.symlink_to(self.path)
        self.assertEqual(self.model()["alarms"]["state"], "unknown")
        bad.unlink()
        for index in range(1001):
            (alerts / str(index)).touch()
        self.assertEqual(self.model()["alarms"]["state"], "unknown")
        self.assertNotIn("Saved health alarms: 0", ca.render(self.model()))
        self.assertEqual(ca.alarms(self.root / "historical.json")["state"], "unknown")

    def test_skipped_and_held_exit_are_not_passes(self):
        self.data = report_for(NOW - timedelta(minutes=2), status="fail")
        self.put()
        self.runner = fake({"records-run.timer": timer(),
                            "records-run.service": service(Result="exit-code", ExecMainStatus="73")})
        page = ca.render(self.model())
        self.assertIn("SKIPPED (not a pass)", page)
        self.assertIn("UPSTREAM_FAILED", page)
        self.assertIn("unknown / not run", page)

    def test_ocr_counters_and_no_monitor_are_not_acceptance(self):
        self.data["ocr"] = {"pages_ocr": 2, "pages_conf_ge80": 1, "pages_conf_lt80": 1, "pages_conf_unknown": 0,
                            "pages_reviewed": 0, "awaiting_ocr_images": 3}
        self.put()
        page = ca.render(self.model())
        self.assertIn("pages_ocr=2", page)
        self.assertIn("not proof of acceptance", page)
        self.assertIn("Saved health alarms: UNKNOWN", page)

    def test_service_failure_unknown_and_escape(self):
        runner = fake({"records-run.service": service(ActiveState="failed", Result="exit-code", ExecMainStatus="14"),
                       "records-console.service": service(ActiveState="active", UnitFileState="<script>x</script>")})
        model = ca.load(self.path, units=[], runner=runner, now=NOW)
        self.assertEqual(model["services"][0]["state"], "FAILED")
        page = ca.render(model)
        self.assertIn("&lt;script&gt;", page)
        self.assertNotIn("<script>", page)
        self.assertIn("NOT INSTALLED", page)

    def test_enabled_but_stopped_trigger_does_not_supply_next_opportunity(self):
        runner = fake({"records-run.timer": timer(ActiveState="inactive"), "records-run.service": service()})
        model = ca.load(self.path, units=["records-run.timer"], runner=runner, now=NOW)
        self.assertEqual(model["timers"][0]["state"], "unknown")
        self.assertIn("trigger is not active", ca.render(model))

    def test_stopped_console_is_a_gap_but_idle_oneshot_is_not(self):
        runner = fake({"records-run.service": service(), "records-console.service": service()})
        model = ca.load(self.path, units=[], runner=runner, now=NOW)
        alarms = ca.render(model).split('<h2>Stages</h2>')[0]
        self.assertIn('records-console.service</td><td>INACTIVE', alarms)
        self.assertNotIn('records-run.service</td><td>INACTIVE', alarms)

    # AGE-3184 live census 12-15 06:45: 26 lines, 10 of them "X is not set up." and three warnings said twice (once as
    # the step's warning, once as its "waiting for you" line). Contract: everything not set up shares one sentence
    # after the other job problems; one alone keeps its own sentence; a warning is dropped only when the same step's
    # waiting line has the same reason. Fails if a problem is lost, a failure is folded away, or a warning with another
    # reason (or a failed step) is dropped.
    def test_not_set_up_shares_one_sentence_and_a_warning_is_said_once(self):
        first, second = self.data["stages"][3]["name"], self.data["stages"][4]["name"]
        data = {"stages": [{"name": first, "status": "warn", "error_code": "EXTRACT_NOT_ACCEPTED"},
                           {"name": second, "status": "warn", "error_code": "EXTRACT_NOT_ACCEPTED"},
                           {"name": first, "status": "fail", "error_code": "EXTRACT_NOT_ACCEPTED"}],
                "needs_g": [{"stage": second, "code": "EXTRACT_NOT_ACCEPTED", "count": 2},
                            {"stage": first, "code": "OTHER_CODE", "count": 1}]}
        model = {"report": {"state": "ok", "code": None, "data": data},
                 "alarms": {"state": "read", "rows": [], "notify_markers": 0},
                 "timers": [{"unit": "records-arrival.path", "state": "not_installed"},
                            {"unit": "records-run.timer", "state": "failed"},
                            {"unit": "records-health.timer", "state": "not_installed"}],
                 "services": [{"unit": "records-console.service", "state": "NOT INSTALLED"},
                              {"unit": "deflock-console-hosted.service", "state": "FAILED"}]}
        got = ca.problems(model)
        step = ca.runs.step
        reason = ca.codes.plain("EXTRACT_NOT_ACCEPTED")
        self.assertEqual(got, [
            "Scheduled update failed last time.", "Online console stopped with an error.",
            "Not set up: New mail trigger, System health check and This console.",
            "In the last update, %s had a warning: %s" % (step(first), reason),  # its waiting line has another reason
            "In the last update, %s failed: %s" % (step(first), reason),  # a failure is never folded away
            "2 waiting for you in %s: %s" % (step(second), reason),
            "1 waiting for you in %s: %s" % (step(first), ca.codes.plain("OTHER_CODE"))])
        model["timers"], model["services"] = [{"unit": "records-arrival.path", "state": "not_installed"}], []
        self.assertIn("New mail trigger is not set up.", ca.problems(model))

    # AGE-3184 live census 12-15: "121 waiting for you in finding what is new: <reason>" and "121 waiting for you in
    # adding new records: <reason>", same count and reason. Fails if they stay two lines or a different count or
    # reason is folded in. Nearest allowed: another count or another reason in the same step keeps its own line.
    def test_same_waiting_problem_in_two_steps_is_one_line(self):
        first, second = self.data["stages"][0]["name"], self.data["stages"][1]["name"]
        step, plain = ca.runs.step, ca.codes.plain
        needs = [{"stage": first, "code": "A_CODE", "count": 121}, {"stage": second, "code": "A_CODE", "count": 121},
                 {"stage": second, "code": "A_CODE", "count": 1}, {"stage": second, "code": "B_CODE", "count": 121}]
        for order in (needs, needs[::-1]):
            model = {"report": {"state": "ok", "code": None, "data": {"stages": [], "needs_g": order}},
                     "alarms": {"state": "read", "rows": [], "notify_markers": 0}, "timers": [], "services": []}
            got = ca.problems(model)
            pair = [step(s["stage"]) for s in order if (s["count"], s["code"]) == (121, "A_CODE")]
            self.assertEqual(sorted(got), sorted([
                "121 waiting for you in %s and %s: %s" % (pair[0], pair[1], plain("A_CODE")),
                "1 waiting for you in %s: %s" % (step(second), plain("A_CODE")),
                "121 waiting for you in %s: %s" % (step(second), plain("B_CODE"))]))
            self.assertEqual(len(got), 3)

    # AGE-3184 census 12-15 22:00: with the job list unreadable the page listed 17 "<job> could not be confirmed as
    # working." lines and 4 "<service> could not be checked." lines. Contract: jobs (or services) that share one problem
    # are one line naming each, in the order first seen; a problem one job has keeps its own sentence; jobs and
    # services never share a line; running services and the idle update job are not problems. Fails if a job is lost,
    # two different problems are folded together, or a lone problem loses its sentence.
    def test_jobs_with_the_same_problem_share_one_line(self):
        timers = [{"unit": "records-run.timer", "state": "unknown"}, {"unit": "records-health.timer", "state": "failed"},
                  {"unit": "records-arrival.path", "state": "unknown"}, {"unit": "flock-daily.timer", "state": "unknown"},
                  {"unit": "inbox-watch.timer", "state": "ok"}]
        services = [{"unit": "records-run.service", "state": "UNKNOWN"}, {"unit": "records-console.service", "state": "UNKNOWN"},
                    {"unit": "deflock-console-hosted.service", "state": "INACTIVE"},
                    {"unit": "deflock-admin-tunnel.service", "state": "RUNNING"}]
        model = {"report": {"state": "ok", "code": None, "data": None},
                 "alarms": {"state": "read", "rows": [], "notify_markers": 0}, "timers": timers, "services": services}
        name = ca.jobs.name
        self.assertEqual(ca.problems(model), [
            "Could not be confirmed as working: %s, %s and %s." % (name("records-run.timer"), name("records-arrival.path"),
                                                                  name("flock-daily.timer")),
            "%s failed last time." % name("records-health.timer"),
            "Could not be checked: %s and %s." % (name("records-run.service"), name("records-console.service")),
            "%s is not running." % name("deflock-console-hosted.service")])
        model["timers"] = timers[::-1]  # the other order: same lines, each listing its jobs in the order shown
        self.assertEqual(ca.problems(model)[:2], [
            "Could not be confirmed as working: %s, %s and %s." % (name("flock-daily.timer"), name("records-arrival.path"),
                                                                  name("records-run.timer")),
            "%s failed last time." % name("records-health.timer")])
        model["timers"], model["services"] = timers[:2], services[1:]
        self.assertEqual(ca.problems(model), [
            "%s could not be confirmed as working." % name("records-run.timer"),
            "%s failed last time." % name("records-health.timer"),
            "%s could not be checked." % name("records-console.service"),
            "%s is not running." % name("deflock-console-hosted.service")])
        model["services"] = [dict(s, state="INACTIVE") for s in services]  # the update job idles between runs
        self.assertEqual(ca.problems(model)[2:], ["Not running: %s, %s and %s." % (
            name("records-console.service"), name("deflock-console-hosted.service"), name("deflock-admin-tunnel.service"))])

    # AGE-3184 live census 12-17 13:30: Automation said "1 waiting for you in adding new records: No backup was needed
    # because nothing new was going to be added." and "344 waiting for you in reading documents: ..." for notes the
    # update marked as information, not as something for G to do (the update page lists only action items). Fails if
    # an information note reads as waiting for G or counts as a thing that needs a look, if an action item is lost, or
    # if a warning step whose only note is information loses its own warning line. Both orders of the notes.
    def test_information_notes_are_not_waiting_for_you(self):
        stage = {s["name"]: s for s in self.data["stages"]}
        stage["adoption"].update(status="warn", error_code="ADOPTION_CODED_GAPS")
        stage["extract"].update(status="warn", error_code="EXTRACT_NOT_ACCEPTED")
        self.data["overall_status"] = "warn"
        notes = [{"stage": "delta", "code": "ADOPTION_CODED_GAPS", "count": 121, "severity": "info"},
                 {"stage": "adoption", "code": "ADOPTION_CODED_GAPS", "count": 121, "severity": "info"},
                 {"stage": "adoption", "code": "ADOPT_BACKUP_SKIPPED", "count": 1, "severity": "info"},
                 {"stage": "extract", "code": "EXTRACT_NOT_ACCEPTED", "count": 2, "severity": "action"},
                 {"stage": "extract", "code": "EXTRACT_PRESERVE_PENDING", "count": 344, "severity": "info"}]
        step, plain = ca.runs.step, ca.codes.plain
        for order in (notes, notes[::-1]):
            with self.subTest(first=order[0]["code"]):
                self.data["needs_g"] = order
                self.put()
                found = ca.problems(self.model())
                self.assertIn("2 waiting for you in %s: %s" % (step("extract"), plain("EXTRACT_NOT_ACCEPTED")), found)
                self.assertIn("In the last update, %s had a warning: %s" % (step("adoption"),
                                                                            plain("ADOPTION_CODED_GAPS")), found)
                self.assertEqual([line for line in found if "waiting for you" in line],
                                 ["2 waiting for you in %s: %s" % (step("extract"), plain("EXTRACT_NOT_ACCEPTED"))])
                for gone in (plain("ADOPT_BACKUP_SKIPPED"), plain("EXTRACT_PRESERVE_PENDING")):
                    self.assertFalse([line for line in found if gone in line], gone)
                page = ca.render(self.model())
                self.assertIn("%d things need a look" % len(found), visible_text(page))
                for code in ("ADOPT_BACKUP_SKIPPED (needs G); count=1", "EXTRACT_PRESERVE_PENDING (needs G); count=344"):
                    self.assertIn(code, page)  # the evidence stays under Technical details

    # AGE-3184: the visible page. Fails if a problem the old table listed is dropped from the plain list, a unit name,
    # code or run id shows outside Technical details, the page claims "Everything is working" while saved health
    # warnings could not be read, or there is not exactly one main button pointing at the last update.
    def test_visible_page_reads_in_plain_words(self):
        self.data["stages"][4].update(status="warn", error_code="EXTRACT_NOT_ACCEPTED")
        self.data["overall_status"] = "warn"
        self.data["needs_g"] = [{"stage": "extract", "code": "EXTRACT_NOT_ACCEPTED", "count": 2, "severity": "action"}]
        self.put()
        self.archive()
        page = ca.render(ca.load(self.path, units=["records-run.timer", "records-health.timer", "records-arrival.path"],
                                 runner=self.runner, now=NOW))
        self.assertEqual(banned_words(page), [])
        self.assertEqual(re.findall(r'class="task-primary" href="([^"]+)"', page), ["/run?id=" + self.data["run_id"]])
        self.assertEqual(visible_text(page[page.index("<main"):]).strip(), (
            "Automation Whether the jobs that run on their own are working. Nothing here starts, stops or sends anything. "
            "3 things need a look Last update: Nov 4, 2:24 PM · Worked, with a warning in reading documents. "
            "Checked Nov 4, 2:30 PM. See the last update What needs a look Not set up: New mail trigger, System health "
            "check, This console, Online console and Online console connection. 2 waiting for you in reading "
            "documents: A document was turned away by the rules for which documents we read. Saved health warnings "
            "could not be read, so some problems may not show here. "
            "All automatic jobs (3) New mail trigger · Not set up Scheduled update · Worked last time Last ran Nov 7, "
            "3:00 AM · Next Nov 8, 3:00 AM System health check · Not set up Services that stay on Update job · Waits "
            "for the next update This console · Not set up Online console · Not set up Online console connection · "
            "Not set up"))
        self.assertIn("EXTRACT_NOT_ACCEPTED", page)  # the evidence is kept, under Technical details

        (self.root / "alerts").mkdir()
        self.data = report_for(NOW - timedelta(minutes=5))
        self.put()
        up = service(ActiveState="active")
        healthy = fake({"records-run.timer": timer(), "records-run.service": service(), "records-console.service": up,
                        "deflock-console-hosted.service": up, "deflock-admin-tunnel.service": up})
        shown = visible_text(ca.render(ca.load(self.path, units=["records-run.timer"], runner=healthy, now=NOW)))
        self.assertIn("Everything is working Last update: Nov 4, 2:24 PM · Worked.", shown)
        self.assertIn("Nothing wrong was found in what could be checked.", shown)
        (self.root / "alerts").rmdir()  # monitoring gone: never an all-clear
        shown = visible_text(ca.render(ca.load(self.path, units=["records-run.timer"], runner=healthy, now=NOW)))
        self.assertIn("1 thing needs a look", shown)
        self.assertNotIn("Everything is working", shown)
        self.path.write_text("bad json")
        page = ca.render(ca.load(self.path, units=["records-run.timer"], runner=healthy, now=NOW))
        self.assertEqual(re.findall(r'class="task-primary" href="([^"]+)"', page), ["/runs"])
        self.assertIn("The last update could not be read. Checked Nov 4, 2:30 PM. See all updates What needs a look The "
                      "last update's report could not be read, so what it did is not known.", visible_text(page))

    # AGE-5356 (G card 57 FASTER): the mailbox check runs every 10 minutes, not once a day. Fails if the job still reads
    # as a daily summary, or loses its plain name to the unit name.
    def test_mailbox_check_is_named_for_what_it_does(self):
        self.put()
        up = service(ActiveState="active")
        runner = fake({"deflockslo-daily-mail.timer": timer(), "records-run.service": service(),
                       "records-console.service": up, "deflock-console-hosted.service": up,
                       "deflock-admin-tunnel.service": up})
        shown = visible_text(ca.render(ca.load(self.path, units=["deflockslo-daily-mail.timer"], runner=runner,
                                               now=NOW)))
        self.assertIn("All automatic jobs (1) Mail check · ", shown)
        for old in ("Daily mail summary", "daily", "deflockslo-daily-mail"):
            self.assertNotIn(old, shown)

    # AGE-3184 live 12-17 14:24: "System health check failed last time." beside "A health check about agency mail raised
    # a warning." The check exits 1 for a warning (3 for a stop) and systemd calls that failed; but a crash exits 1 too.
    # Fails if a warning the same run saved still reads as a failed check, or if anything else stops reading as failed.
    def test_health_check_that_found_a_warning_did_not_fail(self):
        self.put()
        alerts = self.root / "alerts"
        alerts.mkdir()

        def page(status="1", seen="2026-11-04T22:00:02.500000+00:00", level="warn", zone="PST", hour="14", mark=(),
                 others=(), before=False):
            for old in alerts.iterdir():
                old.unlink()
            (self.root / ca.pipeline_health.RUN_MARK).unlink(missing_ok=True)
            (alerts / ("health-agency_mail-mail_%s.json" % level)).write_text(json.dumps({
                "schema": ca.pipeline_health.ALERT_SCHEMA, "check": "agency_mail", "reason_code": "mail_" + level,
                "state": level, "first_seen": seen, "last_seen": seen, "count": 3}))
            if mark is not None or others:  # the run mark pipeline-health writes last, after its alarms and status line
                fields = dict(mark or ())
                schema = fields.pop("schema", ca.pipeline_health.RUN_MARK_SCHEMA)
                own = [] if mark is None else [dict({"pid": 4242, "now": seen, "exit_code": int(status)}, **fields)]
                # RETURN c378428f: a by-hand check's entry beside the service run's, finished before or after it
                runs = list(others) + own if before else own + list(others)
                (self.root / ca.pipeline_health.RUN_MARK).write_text(json.dumps({"schema": schema, "runs": runs}))
            runner = fake({"records-health.timer": timer(), "records-health.service": service(
                Result="exit-code", ExecMainStatus=status, ActiveState="failed", ExecMainPID="4242",
                ExecMainStartTimestamp="Wed 2026-11-04 %s:00:01 %s" % (hour, zone),
                ExecMainExitTimestamp="Wed 2026-11-04 %s:00:02 %s" % (hour, zone))})
            model = ca.load(self.path, units=["records-health.timer"], runner=runner, now=NOW)
            jobs = visible_text(ca.jobs.render(["records-health.timer"], runner, run_report_path=self.path))
            return ca.render(model), visible_text(ca.render(model)) + " JOBS " + jobs

        found = "System health check · Worked last time and found something to look at"
        by_hand = [{"pid": 999, "now": "2026-11-04T22:30:00+00:00", "exit_code": 0}]
        for args in ({}, {"zone": "UTC", "hour": "22"}, {"status": "3", "level": "stop"},
                     {"others": by_hand}, {"others": by_hand, "before": True}):
            html, shown = page(**args)
            self.assertIn(found, shown, args)
            jobs = shown.split(" JOBS ", 1)[1]  # /jobs says the same, and counts nothing to look at
            self.assertIn("Every job worked last time", jobs)
            self.assertIn(found, jobs)
            self.assertNotIn("System health check failed last time.", shown)
            self.assertNotIn("Failed last time", shown)
            self.assertIn("A health check about agency mail", shown)  # the warning itself is still said, once
            self.assertIn("ran; found problems (see the saved health alarms)", html)
            self.assertEqual(banned_words(html), [])
        # Nearest cases that must still read failed: a crash after an older run's warning, exit 2 (could not tell),
        # a stop alarm when the run exited for a warning, and a zone the page does not read. RETURN bee5f02b: a crash
        # after this run saved its warning (no run mark), a mark from another process (a by-hand check), a mark
        # with another exit code or schema, and a mark from outside the run.
        for args in ({"seen": "2026-11-04T21:00:02+00:00"}, {"status": "2"}, {"level": "stop"}, {"zone": "EST"},
                     {"mark": None}, {"mark": {"pid": 999}}, {"mark": {"pid": "4242"}}, {"mark": {"exit_code": 3}},
                     {"mark": {"schema": "other"}}, {"mark": {"now": "2026-11-04T21:00:02+00:00"}},
                     {"mark": None, "others": by_hand}):
            html, shown = page(**args)
            self.assertIn("System health check failed last time.", shown, args)
            jobs = shown.split(" JOBS ", 1)[1]
            self.assertIn("1 thing needs a look", jobs, args)
            self.assertIn("System health check · Failed last time", jobs, args)
            self.assertNotIn(found, shown, args)
        alerts.rename(self.root / "gone")  # saved alarms unreadable: never settled from them
        runner = fake({"records-health.timer": timer(), "records-health.service": service(
            Result="exit-code", ExecMainStatus="1", ExecMainStartTimestamp="Wed 2026-11-04 14:00:01 PST",
            ExecMainExitTimestamp="Wed 2026-11-04 14:00:02 PST")})
        shown = visible_text(ca.render(ca.load(self.path, units=["records-health.timer"], runner=runner, now=NOW)))
        self.assertIn("System health check failed last time.", shown)

    # Merge of #2593 and #2594 (both settle a row in Jobs): a health check that found a warning beside an update running
    # now. Fails if either one counts as a thing to look at, if the running update reads as worked, or if the order of
    # the job list changes the answer.
    def test_found_health_check_beside_running_update(self):
        self.put()
        alerts = self.root / "alerts"
        alerts.mkdir()
        seen = "2026-11-04T22:00:02.500000+00:00"
        (alerts / "health-agency_mail-mail_warn.json").write_text(json.dumps({
            "schema": ca.pipeline_health.ALERT_SCHEMA, "check": "agency_mail", "reason_code": "mail_warn",
            "state": "warn", "first_seen": seen, "last_seen": seen, "count": 3}))
        (self.root / ca.pipeline_health.RUN_MARK).write_text(json.dumps({
            "schema": ca.pipeline_health.RUN_MARK_SCHEMA, "runs": [{"pid": 4242, "now": seen, "exit_code": 1}]}))
        runner = fake({"records-health.timer": timer(), "records-health.service": service(
            Result="exit-code", ExecMainStatus="1", ActiveState="failed", ExecMainPID="4242",
            ExecMainStartTimestamp="Wed 2026-11-04 14:00:01 PST", ExecMainExitTimestamp="Wed 2026-11-04 14:00:02 PST"),
            "records-run.timer": timer(), "records-run.service": service(ActiveState="activating", ExecMainExitTimestamp="")})
        for units in (["records-health.timer", "records-run.timer"], ["records-run.timer", "records-health.timer"]):
            model = ca.load(self.path, units=units, runner=runner, now=NOW)
            self.assertEqual(sorted(r["state"] for r in model["timers"]), ["found", "running"], units)
            # Only the warning itself is said on Automation; neither job is (console services are not faked here).
            said = ca.problems(model)
            self.assertIn("A health check about agency mail raised a warning.", said, units)
            for job in ("System health check", "Scheduled update", "Update job"):
                self.assertFalse([p for p in said if job in p], (units, said))
            jobs = visible_text(ca.jobs.render(units, runner, run_report_path=self.path)).replace("\xa0", " ")
            self.assertIn("Nothing needs you. One job is running now.", jobs, units)
            self.assertIn("System health check · Worked last time and found something to look at", jobs, units)
            self.assertIn("Scheduled update · Running now", jobs, units)
            for wrong in ("Every job worked last time", "need a look", "needs a look", "Failed last time"):
                self.assertNotIn(wrong, jobs, units)

    # AGE-3184 live 12-17 14:24 (a by-hand update after an engine switch): while the update ran, systemd had cleared
    # its finish time, so Automation said "Scheduled update has not run yet." and "Update job · Not running". Fails if
    # a running update reads as never run, not running or as a problem, or if a job that really never ran stops
    # saying so.
    def test_update_running_now_is_not_a_problem(self):
        (self.root / "alerts").mkdir()
        self.put()
        up = service(ActiveState="active")

        def load(update):
            runner = fake({"records-run.timer": timer(), "records-run.service": update, "records-console.service": up,
                           "deflock-console-hosted.service": up, "deflock-admin-tunnel.service": up})
            return ca.load(self.path, units=["records-run.timer"], runner=runner, now=NOW)

        model = load(service(ActiveState="activating", ExecMainExitTimestamp=""))
        self.assertEqual([r["state"] for r in model["timers"]], ["running"])
        self.assertEqual(ca.problems(model), [])
        shown = visible_text(ca.render(model))
        for now in ("Scheduled update · Running now", "Update job · Running now", "Everything is working"):
            self.assertIn(now, shown)
        for old in ("not run yet", "Not run yet", "Update job · Not running"):
            self.assertNotIn(old, shown)
        never = load(service(ExecMainExitTimestamp=""))
        self.assertEqual(ca.problems(never), ["%s has not run yet." % ca.jobs.name("records-run.timer")])
        self.assertIn("Update job · Waits for the next update", visible_text(ca.render(never)))
        # RETURN at 28ca1f67 (finding 2): an update started by hand while its timer is stopped. The update job still
        # reads "Running now", but the stopped schedule stays a thing to look at.
        runner = fake({"records-run.timer": timer(ActiveState="inactive"),
                       "records-run.service": service(ActiveState="activating", ExecMainExitTimestamp=""),
                       "records-console.service": up, "deflock-console-hosted.service": up,
                       "deflock-admin-tunnel.service": up})
        stopped = ca.load(self.path, units=["records-run.timer"], runner=runner, now=NOW)
        self.assertEqual(ca.problems(stopped), ["%s could not be confirmed as working." % ca.jobs.name("records-run.timer")])
        shown = visible_text(ca.render(stopped))
        self.assertIn("Update job · Running now", shown)
        self.assertNotIn("Everything is working", shown)

    # Fails if a failed update's skipped steps are listed one by one, a held lock reads as a pass, or an open alarm or
    # notify marker loses its plain sentence.
    def test_failed_update_alarms_and_skipped_job_in_words(self):
        self.data = report_for(NOW - timedelta(minutes=2), status="fail")
        self.put()
        alerts = self.root / "alerts"
        alerts.mkdir()
        (alerts / "health-last_run-no_recent_run.json").write_text(json.dumps({
            "schema": ca.pipeline_health.ALERT_SCHEMA, "check": "last_run", "reason_code": "no_recent_run", "state": "stop"}))
        (alerts / "health-disk-disk_new.json").write_text(json.dumps({
            "schema": ca.pipeline_health.ALERT_SCHEMA, "check": "disk", "reason_code": "disk_new", "state": "warn"}))
        (alerts / "notify-failed-run_1.json").write_text("{}")
        runner = fake({"records-run.timer": timer(), "records-run.service": service(Result="exit-code", ExecMainStatus="73")})
        page = ca.render(ca.load(self.path, units=["records-run.timer"], runner=runner, now=NOW))
        self.assertEqual(banned_words(page), [])
        shown = visible_text(page)
        for text in ("Last update: Nov 4, 2:27 PM · Failed at fetching mail and files.",
                     "Scheduled update was skipped last time because another run was still going.",
                     "In the last update, fetching mail and files failed: The latest mail could not be fetched.",
                     "In the last update, 7 later steps did not run.",
                     "A health check about disk raised a warning.",
                     "No update has finished in the last 26 hours. This stops the system until it is fixed.",
                     "The summary message could not be sent once before. It may be fixed now.",
                     "Scheduled update · Skipped last time"):
            self.assertIn(text, shown)
        self.assertNotIn("Everything is working", shown)

    # RETURN #2295: fails if the main button links /run for a report the saved list does not hold (/run reads only
    # that list, so the link would 404), or an independently skipped step is folded into "later steps did not run"
    # and loses its name and reason.
    def test_unsaved_update_has_no_dead_button_and_independent_skips_keep_their_reason(self):
        self.data = report_for(NOW - timedelta(minutes=2), status="fail")
        disabled = self.data["stages"][5]
        disabled["error_code"] = "STAGE_DISABLED"
        self.put()
        model = self.model()
        self.assertIsNotNone(model["report"]["data"])
        self.assertFalse(model["archived"])
        page = ca.render(model)
        self.assertEqual(banned_words(page), [])
        self.assertEqual(re.findall(r'class="task-primary" href="([^"]+)"', page), [])
        self.assertNotIn("/run?id=", page[:page.index('<details class="tech">')])
        shown = visible_text(page)
        self.assertIn("The full details of this update are not saved on this console yet.", shown)
        self.assertIn("In the last update, %s was skipped: This step is switched off for this update."
                      % ca.runs.step(disabled["name"]), shown)
        upstream = sum(stage["error_code"] == "UPSTREAM_FAILED" for stage in self.data["stages"])
        self.assertIn("In the last update, %d later steps did not run." % upstream, shown)
        self.assertEqual(upstream, sum(stage["status"] == "skipped" for stage in self.data["stages"]) - 1)
        self.archive()
        self.assertEqual(re.findall(r'class="task-primary" href="([^"]+)"', ca.render(self.model())),
                         ["/run?id=" + self.data["run_id"]])


class AutomationHttp(HttpBase):
    request = http_fixture.ManualEvents.request
    close_server = http_fixture.ManualEvents.close_server

    def test_get_nav_no_system_no_network_post_denied_and_refresh(self):
        path = Path(self.tmp.name) / "run-report.json"
        data = report_for(NOW)
        path.write_text(json.dumps(data))
        (self.project / "run-outputs" / "run_1").mkdir(parents=True)
        server = serve_export(self.project, "run_1", actor="Operator", system=False, run_report_path=str(path))
        self.server = server
        self.thread = threading.Thread(target=server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.close_server)
        self.origin = "http://127.0.0.1:%d" % server.server_port
        with mock.patch.object(ca.jobs, "system_runner", side_effect=AssertionError("no system")), \
                mock.patch.object(ca.jobs, "github_runs", side_effect=AssertionError("no credentials or network")), \
                mock.patch.object(ca.pipeline_health, "assess", side_effect=AssertionError("no ledger")):
            status, page, headers = self.request("GET", "/automation")
            self.assertEqual(status, 200)
            self.assertIn("UNKNOWN (not a pass)", page)
            self.assertIn(data["run_id"], page)
            self.assertIn('aria-current="page">Automation', page)
            self.assertEqual(banned_words(page), [])  # the real route, not only the renderer

            self.assertIn("no-store", str(headers))
            path.write_text("invalid")
            self.assertIn("Run report unavailable", self.request("GET", "/automation")[1])
            before = server.kept()
            self.assertEqual(self.request("POST", "/automation", {"csrf_token": server.csrf_token})[0], 404)
            self.assertEqual(server.kept(), before)
            self.assertEqual(self.request("GET", "/automation?ignored=1")[0], 404)
        server.jobs_hooks = {"environ": {}}
        self.assertIn('href="/automation"', self.request("GET", "/jobs")[1])

    # RETURN #2295, the real route: a valid current report that is not in the saved list gets no button (the /run
    # link would 404); once it is saved, the one button opens that update.
    def test_last_update_button_opens_the_update_only_when_it_is_saved(self):
        root = Path(self.tmp.name)
        (self.project / "run-outputs" / "run_1").mkdir(parents=True)
        data = report_for(NOW - timedelta(minutes=5))
        (root / "run-report.json").write_text(json.dumps(data))
        server = serve_export(self.project, "run_1", actor="Operator", system=False,
                              run_report_path=str(root / "run-report.json"))
        self.server = server
        self.thread = threading.Thread(target=server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.close_server)
        self.origin = "http://127.0.0.1:%d" % server.server_port
        status, page, _ = self.request("GET", "/automation")  # no saved list at all
        self.assertEqual(status, 200)
        self.assertEqual(re.findall(r'class="task-primary" href="([^"]+)"', page), [])
        self.assertIn("The full details of this update are not saved on this console yet.", page)
        (root / "reports").mkdir()  # a saved list that does not hold this update: /run would 404
        self.assertEqual(self.request("GET", "/run?id=" + data["run_id"])[0], 404)
        page = self.request("GET", "/automation")[1]
        self.assertEqual(re.findall(r'class="task-primary" href="([^"]+)"', page), [])
        self.assertIn("The full details of this update are not saved on this console yet.", page)
        (root / "reports" / (data["run_id"] + ".json")).write_text(json.dumps(data))
        buttons = re.findall(r'class="task-primary" href="([^"]+)"', self.request("GET", "/automation")[1])
        self.assertEqual(buttons, ["/run?id=" + data["run_id"]])
        self.assertEqual(self.request("GET", buttons[0])[0], 200)


class AutomationExport(Panel):
    def test_export_mode_without_report_is_unknown_and_nonmutating(self):
        self.make_export()
        self.up()
        before = tree_state(self.root)
        spy = OpenSpy(self.root)
        with mock.patch.object(os, "open", spy), \
                mock.patch.object(ca.jobs, "system_runner", side_effect=AssertionError("no system")):
            page = self.get("/automation")
        self.assertIn("Run report unavailable", page)
        self.assertIn("Saved health alarms: UNKNOWN", page)
        self.assertNotIn("<form", page)
        self.assertEqual(spy.writes, [])
        self.assertEqual(tree_state(self.root), before)
        self.assertEqual(self.request("POST", "/automation", {"csrf_token": self.server.csrf_token})[0], 503)
