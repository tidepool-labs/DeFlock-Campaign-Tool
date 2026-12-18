"""Mailbox health starts at receipt time and ends only at a corresponding, dated timeline entry."""
import copy
import fcntl
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Event
from unittest import TestCase, mock

from campaign_tool.records import console_export as ce, console_page_health as page
from campaign_tool.records import mail_coverage as mc, pipeline_health as ph
from campaign_tool.records.outcomes import received_items as ri, timeline as tl
from tests.records import test_console_snapshot as panel, test_pipeline_health as health

NOW = health.NOW
START = NOW - timedelta(hours=1)
KEY = ri.item_id("a"*64)


def docs(run="run", *, filed=False):
    arrival = dict(item_id=KEY, received_at=START.isoformat())
    inv = dict(monitored=True, rows=[arrival])
    entry = dict(arrival, agency_id="coast", request_id="123")
    filing = dict(inbound=[entry], history=[])
    received = dict(schema=ri.SCHEMA, run_id=run, mail_filing=filing, mail_coverage_required=True)
    event = dict(type="received", date="2026-11-04", source=dict(kind="received_item", item_id=KEY))
    office = dict(agency_key="coast", request_id="123", events=[event] if filed else [])
    # Even a producer erroneously reporting 'zero unmatched' must not mask missing events.
    events = dict(schema=tl.SCHEMA, run_id=run, requests=[office], agency_mail={"unmatched": []})
    return inv, received, events


class Check(TestCase):
    def test_independent_of_adoption_and_unmatched_count(self):
        inv, received, events = docs()
        for filing in (received["mail_filing"], dict(inbound=[], history=[])):
            row = dict(received, mail_filing=filing)
            for seconds, state in ((0, "warn"), (3599, "warn"), (3600, "stop"), (3601, "stop")):
                got = mc.check(inv, row, events, START + timedelta(seconds=seconds))
                self.assertEqual((got["state"], got["total"], got["unhandled"]), (state, 1, 1))
                self.assertEqual(got["escalate_at"], NOW.isoformat())
                self.assertEqual(got["overdue"], int(seconds >= 3600))
                self.assertEqual('role="alert" class="diag overdue"' in mc.banner(got), seconds >= 3600)
                self.assertIn("1 email from an agency is not on What happened yet"
                              + ("; it came in over an hour ago." if seconds >= 3600 else "."), mc.banner(got))
                explanation = page._problem(got)
                self.assertIn("Oldest unfiled message arrived " + page._when(START), explanation)
                self.assertIn("The red alert starts " + page._when(NOW), explanation)
                self.assertNotIn("Stopped since", explanation)
        self.assertEqual(mc.status(mc.check(*docs(filed=True), NOW)), "unhandled agency mail 0")

    def test_wrong_day_wrong_request_and_irrelevant_events_do_not_count(self):
        inv, received, events = docs(filed=True)
        for change in (dict(date="2026-11-05"), dict(superseded=True), dict(type="promised date"),
                       dict(type="draft"), dict(source=dict(kind="sent_mail", item_id=KEY))):
            bad = copy.deepcopy(events)
            bad["requests"][0]["events"][0].update(change)
            self.assertEqual(mc.check(inv, received, bad, NOW)["overdue"], 1)
        for change in (dict(agency_key="port"), dict(request_id="789")):
            bad = copy.deepcopy(events)
            bad["requests"][0].update(change)
            self.assertEqual(mc.check(inv, received, bad, NOW)["overdue"], 1)
        line = dict(date="2026-11-04", agency_id="coast", item_id=KEY)
        received["mail_filing"]["history"] = [line]
        events["requests"] = []
        for change, missing in ((dict(conflict=True), 1), (dict(agency_id="other"), 1), ({}, 0)):
            events["agency_mail"]["history"] = [dict(line, **change)]
            self.assertEqual(mc.check(inv, received, events, NOW)["unhandled"], missing)

    def test_matching_history_copies_must_still_agree_with_the_original_arrival(self):
        inv, received, events = docs(filed=True)
        events["requests"] = []
        line = dict(date="2026-11-04", agency_id="coast", item_id=KEY)
        for change in (dict(date="2026-11-05"), dict(agency_id="other"), dict(conflict=True)):
            received["mail_filing"]["history"] = [dict(line, **change)]
            events["agency_mail"]["history"] = [dict(line, **change)]
            events["agency_mail"]["history"][0].pop("conflict", None)
            self.assertEqual(mc.check(inv, received, events, NOW)["overdue"], 1)

    def test_delayed_discovery_and_age_of_last_inbox_check_cannot_disappear_behind_zero(self):
        inv, received, events = docs(filed=True)
        inv["synced_at"] = START.isoformat()
        fresh = mc.check(inv, received, events, NOW - timedelta(seconds=1))
        self.assertEqual(fresh["state"], "ok")
        stale = mc.check(inv, received, events, NOW)
        self.assertEqual(stale["reason_code"], "agency_mail_old_snapshot")
        self.assertIn("The copy of the mail check shown here is from Nov 4, 2026 at 1:30 PM, over an hour old.",
                      mc.banner(stale))
        self.assertNotIn("Mail checked", mc.banner(stale))
        self.assertIn("Mail checked Nov 4, 2026 at 1:30 PM.", mc.banner(fresh))
        self.assertIn("hour old", mc.status(stale))
        inv["synced_at"] = NOW.isoformat()
        inbound = received["mail_filing"]["inbound"][0]
        inbound["adopted_at"] = NOW.isoformat()
        delayed = mc.check(inv, received, events, NOW)
        self.assertEqual((delayed["unhandled"], delayed["late_intake"]), (0, 1))
        self.assertIn('role="alert"', mc.banner(delayed))
        self.assertIn("late intake", mc.status(delayed))
        later = NOW + timedelta(days=1)
        self.assertEqual(mc.check(dict(inv, synced_at=later.isoformat()), received, events, later)["late_intake"], 0)
        events["requests"][0]["events"] = []
        self.assertEqual(mc.check(inv, received, events, NOW)["reason_code"], "agency_mail_overdue")

    def test_unknown_never_means_clear(self):
        inv, received, events = docs(filed=True)
        for rows in ([], inv["rows"]*2, None, [None], [dict(item_id=KEY, received_at=None)],
                     [dict(item_id=KEY, received_at=(NOW + timedelta(seconds=1)).isoformat())]):
            failure = mc.check(dict(inv, rows=rows), received, events, NOW)
            self.assertEqual(failure, mc.unavailable())
            self.assertIn("unhandled agency mail unknown", mc.status(failure))
        self.assertEqual(mc.check(inv, received, dict(events, run_id="other"), NOW), mc.unavailable())
        self.assertEqual(mc.check(inv, dict(received, mail_filing={"error": "unavailable"}), events, NOW),
                         mc.unavailable())

    def test_banner_says_the_counts_in_plain_sentences(self):
        # AGE-3184 census 12-17: "Unhandled agency mail 0 · inbox snapshot at least one hour old · Inbox through
        # Dec 16, 08:30 PM PST · Check the timeline". The owner's health line (status) keeps its short form.
        base = dict(check="agency_mail", state="stop", late_intake=0, stale=False, synced_at=None)
        for fields, said in (
                (dict(unhandled=0, overdue=0, state="ok"), "Every email from an agency is on What happened."),
                (dict(unhandled=1, overdue=0, state="warn"), "1 email from an agency is not on What happened yet."),
                (dict(unhandled=3, overdue=3), "3 emails from agencies are not on What happened yet; all came in "
                                               "over an hour ago."),
                (dict(unhandled=3, overdue=2), "3 emails from agencies are not on What happened yet; 2 came in "
                                               "over an hour ago."),
                (dict(unhandled=0, overdue=0, late_intake=2, state="warn"),
                 "Every email from an agency is on What happened. In the last day, 2 emails reached What happened "
                 "more than an hour after they came in."),
                (dict(unhandled=0, overdue=0, stale=True, synced_at=START.isoformat(), state="warn"),
                 "Every email from an agency is on What happened. The copy of the mail check shown here is from "
                 "Nov 4, 2026 at 1:30 PM, over an hour old."),
                (dict(mc.unavailable()), "We could not check whether every email from an agency is on What happened.")):
            result = dict(base, **fields)
            with self.subTest(said=said):
                shown = mc.banner(result)
                self.assertIn("<strong>%s</strong>" % said, shown)
                self.assertIn('<a href="/timeline">Open What happened</a>', shown)
                for word in ("nhandled", "snapshot", "intake", "Inbox through", "PST", "PDT", "timeline<", " · "):
                    self.assertNotIn(word, shown)
        self.assertEqual(mc.status(dict(base, unhandled=3, overdue=2)), "unhandled agency mail 3 (2 overdue)")


class Owner(health.Base):
    def test_lock_failure_refuses_recording_without_writes_and_spares_read_only_checks(self):
        args = ["--runtime-dir", str(self.runtime), "--target", "t", "--root", str(self.root),
                "--json", "--now", NOW.isoformat()]
        with mock.patch.object(fcntl, "flock", side_effect=OSError("private path")) as lock, \
                mock.patch("builtins.print") as output:
            self.assertEqual(ph.main(args + ["--record-alerts"]), 2)
            output.assert_called_once_with("records pipeline-health: refused alerts_unsafe", file=ph.sys.stderr)
            self.assertEqual(list((self.target_dir / "alerts").iterdir()), [])
            ph.main(args)
            lock.assert_called_once()

    def test_overlapping_recorders_cannot_clear_a_new_red_or_lose_a_refresh(self):
        alerts = self.target_dir / "alerts"
        late = alerts / "health-agency_mail-agency_mail_overdue.json"
        args = ["--runtime-dir", str(self.runtime), "--target", "t", "--root", str(self.root),
                "--record-alerts", "--json", "--now"]

        def report(at, filed=False):
            item = mc.check(*docs(filed=filed), at)
            return dict(now=at.isoformat(), checks=[item], exit_code=ph.EXIT[item["state"]])

        ph.write_alerts(report(NOW), alerts)
        put, flock = ph._put, fcntl.flock
        for clear, offset, expected in ((True, 1, 1), (False, 3, 3)):
            first = NOW + timedelta(seconds=offset)
            second = first + timedelta(seconds=1)
            paused, resume, blocked_or_done, early = Event(), Event(), Event(), Event()

            def assess(*, now, **kwargs):
                if now == second and not resume.is_set():
                    early.set()
                return report(now, clear and now == first)

            def pause_write(directory, name, data):
                if name != ph.RUN_MARK and data.get("cleared_at", data["last_seen"]) == first.isoformat():
                    paused.set()  # Hold the old decision after the file snapshot.
                    self.assertTrue(resume.wait(10))
                put(directory, name, data)

            def observe_lock(fd, flags):
                if paused.is_set() and flags == fcntl.LOCK_EX:
                    blocked_or_done.set()
                flock(fd, flags)

            with mock.patch.object(ph, "assess", assess), mock.patch.object(ph, "_put", pause_write), \
                    mock.patch.object(fcntl, "flock", observe_lock), mock.patch("builtins.print"), \
                    ThreadPoolExecutor(2) as workers:
                older = workers.submit(ph.main, args + [first.isoformat()])
                try:
                    self.assertTrue(paused.wait(10))
                    newer = workers.submit(ph.main, args + [second.isoformat()])
                    newer.add_done_callback(lambda _: blocked_or_done.set())
                    self.assertTrue(blocked_or_done.wait(10))
                finally:
                    resume.set()
                self.assertEqual((older.result(), newer.result()), (0 if clear else 3, 3))
            self.assertTrue(late.exists(), "stale recovery erased the newer red alert")
            data = json.loads(late.read_text())
            self.assertEqual((data["count"], data["last_seen"]), (expected, second.isoformat()))
            self.assertFalse(early.is_set(), "new assessment ran before the previous write finished")

    def test_warning_escalates_and_clears_with_real_health_status(self):
        alerts = self.target_dir / "alerts"
        waiting = alerts / "health-agency_mail-agency_mail_waiting.json"
        late = alerts / "health-agency_mail-agency_mail_overdue.json"
        self.seed_history()
        for at, filed in ((NOW - timedelta(seconds=1), False), (NOW, False), (NOW, True)):
            with mock.patch.object(mc, "assess", return_value=mc.check(*docs(filed=filed), at)):
                result = self.assess(at)
            ph.write_alerts(result, alerts)
            line = ph.status_line(result)
            self.assertIn("unhandled agency mail %d" % (0 if filed else 1), line)
            self.assertLessEqual(len(line), ph.LINE_MAX)
            self.assertNotIn("needs an actionable agency reply", line.lower())
            self.assertNotIn(KEY, line)
            if filed:
                self.assertFalse(waiting.exists() or late.exists())
                self.assertEqual(json.loads(late.with_suffix(".cleared.json").read_text())["state"], "cleared")
            elif at == NOW:
                self.assertEqual(result["state"], "stop")
                self.assertFalse(waiting.exists())
                self.assertIn("(1 overdue)", line)
                data = json.loads(late.read_text())
                self.assertEqual((data["state"], data["unhandled"], data["overdue"]), ("stop", 1, 1))
                self.assertNotIn(KEY, late.read_text())
                self.assertIn("agency_mail", {r["check"] for r in page.read_open_alerts(alerts)["rows"]})
            else:
                self.assertTrue(waiting.exists())
                self.assertFalse(late.exists())
                self.assertEqual(json.loads(waiting.read_text())["escalate_at"], NOW.isoformat())

    def test_other_failures_do_not_hide_the_count_or_degraded_outputs(self):
        mail = mc.check(*docs(), NOW)
        other = [dict(check="other", state="stop", reason_code="problem_with_other_output")]*20
        named = dict(check="outputs", state="warn", reason_code="outputs_degraded", code="EXTRA", streak=3)
        report = dict(now=NOW.isoformat(), state="stop", checks=other+[mail, named])
        line = ph.status_line(report)
        self.assertLessEqual(len(line), ph.LINE_MAX)
        self.assertIn("unhandled agency mail 1 (1 overdue)", line)
        self.assertIn("outputs_degraded (EXTRA, 3 runs)", line)


class Sealed(panel.Panel):
    def write(self, dest, *, absent=False, disabled=False, legacy=False, filed=False, clock=True):
        inv, received, timeline = docs(panel.RUN, filed=filed)
        if clock:
            inv["synced_at"] = NOW.isoformat()
        directory = dest / "run-outputs" / panel.RUN / "outcomes"
        directory.mkdir(parents=True, exist_ok=True)
        if legacy:
            received.pop("mail_coverage_required")
        (directory/"received-items.json").write_text(json.dumps(received))
        (directory/"timeline.json").write_text(json.dumps(timeline))
        model = dest/ce.MODEL_DIR/mc.MODEL
        if absent:
            model.unlink()
        else:
            model.write_text(json.dumps(dict(json.loads(model.read_bytes()), **dict(inv, monitored=not disabled))))

    def test_pinned_health_no_live_reads_or_stale_zero(self):
        self.make_export(mutate=self.write)
        project = (self.root/"current").resolve()
        with mock.patch.object(mc, "model", side_effect=AssertionError("must read only this export")):
            got = mc.assess(self.live, panel.RUN, NOW, export_root=self.root)
            self.assertEqual(got["overdue"], 1)
            self.assertEqual(mc.assess(project, panel.RUN, NOW), got)
        target = self.tmp / "runtime" / "target"
        target.mkdir(parents=True)
        self.up(run_report_path=str(target / "run-report.json"), as_of="2026-11-12")
        with mock.patch("campaign_tool.records.console_oversight.datetime", wraps=type(NOW)) as clock:
            clock.now.return_value = NOW
            for path in ("/changes", "/golive", "/health", "/"):
                body = self.get(path)
                self.assertTrue("1 email from an agency is not on What happened yet; it came in over an hour ago."
                                in body, path)
                self.assertTrue('role="alert" class="diag overdue"' in body, path)
                self.assertNotIn("Nothing needs you", body)
                self.assertNotIn("Check the timeline", body)
        self.assertNotIn(KEY, mc.banner(got))

    def test_rehashes_each_input_even_on_a_warm_verified_export(self):
        from campaign_tool.records import console_snapshot
        self.make_export(mutate=lambda dest: self.write(dest, filed=True))
        project = (self.root / "current").resolve()
        original = console_snapshot._read_file
        for target in ("timeline.json", "received-items.json", mc.MODEL):
            def changed(fd, name, limit, target=target):
                return original(fd, name, limit) + (b" " if name == target else b"")

            with self.subTest(file=target):
                self.assertEqual(mc.assess(project, panel.RUN, NOW)["unhandled"], 0)
                with mock.patch.object(console_snapshot, "_read_file", changed):
                    self.assertEqual(mc.assess(project, panel.RUN, NOW), mc.unavailable())

    def test_absent_after_activation_is_a_stop(self):
        self.make_export(mutate=lambda dest: self.write(dest, absent=True))
        self.assertEqual(mc.assess(self.live, panel.RUN, NOW, export_root=self.root), mc.unavailable())

    def test_old_pinned_copy_says_its_age_not_when_mail_was_last_checked(self):
        # RETURN #2590: a pinned export can hold a mail check over an hour old even when a newer check has already
        # succeeded. The pages read that copy; they say the copy is old and never claim when mail was last checked.
        def old(dest):
            self.write(dest, filed=True)
            model = dest / ce.MODEL_DIR / mc.MODEL
            model.write_text(json.dumps(dict(json.loads(model.read_bytes()),
                                             synced_at=(NOW - timedelta(hours=2)).isoformat())))

        self.make_export(mutate=old)
        got = mc.assess(self.live, panel.RUN, NOW, export_root=self.root)
        self.assertEqual((got["reason_code"], got["stale"], got["unhandled"]), ("agency_mail_old_snapshot", True, 0))
        target = self.tmp / "runtime" / "target"
        target.mkdir(parents=True)
        self.up(run_report_path=str(target / "run-report.json"), as_of="2026-11-12")
        with mock.patch("campaign_tool.records.console_oversight.datetime", wraps=type(NOW)) as clock:
            clock.now.return_value = NOW
            body = self.get("/health")
        from tests.records.test_console_copy import visible_text
        shown = visible_text(body)
        self.assertIn("The copy of the mail check shown here is from", shown)  # the mail line at the top
        self.assertIn(page.SAYS["agency_mail_old_snapshot"], shown)  # the Agency mail row
        for claim in ("Mail checked", "Mail was last checked", "last checked"):
            self.assertNotIn(claim, shown)
        # the nearest allowed result (a fresh copy still says "Mail checked <time>.") is in Check above

    def test_disabled_after_activation_is_a_stop(self):
        self.make_export(mutate=lambda dest: self.write(dest, disabled=True))
        self.assertEqual(mc.assess(self.live, panel.RUN, NOW, export_root=self.root), mc.unavailable())

    def test_before_activation_legacy_seals_still_open(self):
        self.make_export(mutate=lambda dest: self.write(dest, absent=True, legacy=True))
        self.assertIsNone(mc.assess(self.live, panel.RUN, NOW, export_root=self.root))

    def test_inbox_without_a_last_check_cannot_claim_current_coverage(self):
        self.make_export(mutate=lambda dest: self.write(dest, filed=True, clock=False))
        self.assertEqual(mc.assess(self.live, panel.RUN, NOW, export_root=self.root), mc.unavailable())

    def test_mail_directory_but_missing_sync_status_is_not_a_project_without_mail(self):
        project = self.tmp / "with-mail"
        project.mkdir()
        self.assertEqual(mc.model(project), {"monitored": False})
        (project / "mail-history" / "receipts").mkdir(parents=True)
        self.assertEqual(mc.model(project).get("state"), "unavailable")
        self.assertEqual(mc.assess(project, panel.RUN, NOW), mc.unavailable())
        self.assertEqual(mc.assess(project, None, NOW), mc.unavailable())
