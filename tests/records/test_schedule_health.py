"""Schedule-derived health and the rendered activation/rollback scripts.

Health is computed from the configured calendar (default: Mon..Fri 07:00 and
15:00 America/Los_Angeles) against ledger run rows; a weekend has no slot, so a
weekend without a run is never a miss. The activation and rollback scripts are
exercised against a fake ``systemctl`` on PATH so the exact command sequence,
state file and unit placement are verified without touching any real host.
"""
import contextlib
from datetime import datetime, timedelta
import io
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from zoneinfo import ZoneInfo

from campaign_tool.records import schedule
from campaign_tool.records.ledger import store
from campaign_tool.records.run import Pipeline
from tests.records.test_run_slice import synthetic_email

LA = ZoneInfo("America/Los_Angeles")
REPO = Path(__file__).resolve().parents[2]


def la(*parts):
    return datetime(*parts, tzinfo=LA)


class SlotMathTests(unittest.TestCase):
    def test_due_and_next_slots_follow_the_zone_across_dst_end(self):
        # 2026-11-01 (Sunday) is when PDT ends; use the daily calendar so the DST day has slots.
        spec = schedule.Schedule("daily", "07:00,15:00")
        now = la(2026, 11, 1, 7, 5)
        due = schedule.due_slots(now, 3, spec)
        self.assertEqual([s.isoformat() for s in due],
                         ["2026-11-01T07:00:00-08:00", "2026-10-31T15:00:00-07:00", "2026-10-31T07:00:00-07:00"])
        # Same-tzinfo subtraction is wall-clock in Python; compare instants instead.
        self.assertEqual(due[0].timestamp() - due[1].timestamp(), 17 * 3600)
        self.assertEqual(schedule.next_slot(now, spec).isoformat(), "2026-11-01T15:00:00-08:00")

    def test_default_calendar_is_weekdays_twice_a_day(self):
        self.assertEqual(schedule.DEFAULT_SCHEDULE.on_calendar(),
                         ["Mon..Fri *-*-* 07:00:00 America/Los_Angeles", "Mon..Fri *-*-* 15:00:00 America/Los_Angeles"])
        self.assertEqual(schedule.DEFAULT_SCHEDULE.runs_per_week(), 10)

    def test_weekend_has_no_slots_and_monday_reaches_back_to_friday(self):
        saturday = la(2026, 10, 3, 12, 0)
        self.assertEqual(schedule.due_slots(saturday, 1)[0], la(2026, 10, 2, 15, 0))
        self.assertEqual(schedule.next_slot(saturday), la(2026, 10, 5, 7, 0))
        self.assertEqual(schedule.next_slot(la(2026, 10, 2, 15, 0)), la(2026, 10, 5, 7, 0))
        self.assertEqual(schedule.due_slots(la(2026, 10, 5, 6, 59), 1)[0], la(2026, 10, 2, 15, 0))

    def test_due_slots_before_first_slot_of_day_reach_back_to_previous_day(self):
        now = la(2026, 10, 2, 6, 59)  # Friday
        self.assertEqual(schedule.due_slots(now, 1)[0], la(2026, 10, 1, 15, 0))
        self.assertEqual(schedule.next_slot(now), la(2026, 10, 2, 7, 0))

    def test_lookback_searches_until_the_requested_count_is_met(self):
        # Mon 07:00 only: on Thursday 2026-10-08 the two latest slots are Oct 5 and Sep 28 (>9 days back).
        spec = schedule.Schedule("Mon", "07:00")
        due = schedule.due_slots(la(2026, 10, 8, 12, 0), 2, spec)
        self.assertEqual(due, [la(2026, 10, 5, 7, 0), la(2026, 9, 28, 7, 0)])
        self.assertEqual(len(schedule.due_slots(la(2026, 10, 8, 12, 0), 6, spec)), 6)

    def test_dst_gap_wall_times_are_skipped_like_systemd(self):
        # 2026-03-08 02:30 does not exist in Los Angeles; systemd skips that day's slot.
        spec = schedule.Schedule("daily", "02:30")
        self.assertEqual(schedule.next_slot(la(2026, 3, 7, 12, 0), spec).isoformat(), "2026-03-09T02:30:00-07:00")
        due = schedule.due_slots(la(2026, 3, 9, 12, 0), 2, spec)
        self.assertEqual([s.isoformat() for s in due], ["2026-03-09T02:30:00-07:00", "2026-03-07T02:30:00-08:00"])
        weekly = schedule.Schedule("Sun", "02:30")
        self.assertEqual(schedule.next_slot(la(2026, 3, 1, 3, 0), weekly).isoformat(), "2026-03-15T02:30:00-07:00")

    def test_naive_datetimes_are_rejected(self):
        with self.assertRaises(ValueError):
            schedule.due_slots(datetime(2026, 10, 1, 8, 0))

    def test_custom_calendar_and_zone(self):
        spec = schedule.Schedule("Mon,Wed,Fri", "09:30", "America/New_York")
        self.assertEqual(spec.on_calendar(), ["Mon,Wed,Fri *-*-* 09:30:00 America/New_York"])
        ny = ZoneInfo("America/New_York")
        # Thursday 2026-10-01 12:00 New York: last slot was Wednesday, next is Friday.
        now = datetime(2026, 10, 1, 12, 0, tzinfo=ny)
        self.assertEqual(schedule.due_slots(now, 1, spec)[0], datetime(2026, 9, 30, 9, 30, tzinfo=ny))
        self.assertEqual(schedule.next_slot(now, spec), datetime(2026, 10, 2, 9, 30, tzinfo=ny))
        self.assertEqual(schedule.Schedule("daily", "06:00,18:00").on_calendar()[0], "*-*-* 06:00:00 America/Los_Angeles")

    def test_deployment_calendar_comes_from_the_environment(self):
        self.assertEqual(schedule.configured({}), schedule.DEFAULT_SCHEDULE)
        env = {"RECORDS_SCHEDULE_DAYS": "Tue..Thu", "RECORDS_SCHEDULE_TIMES": "10:00", "RECORDS_SCHEDULE_TIMEZONE": "Europe/Dublin"}
        self.assertEqual(schedule.configured(env).on_calendar(), ["Tue..Thu *-*-* 10:00:00 Europe/Dublin"])
        with self.assertRaises(schedule.ScheduleError):
            schedule.configured({"RECORDS_SCHEDULE_TIMES": "99:00"})
        old = {k: os.environ.get(k) for k in env}
        os.environ.update(env)
        self.addCleanup(lambda: [os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v) for k, v in old.items()])
        dublin = ZoneInfo("Europe/Dublin")
        self.assertEqual(schedule.next_slot(datetime(2026, 10, 5, 12, 0, tzinfo=dublin)), datetime(2026, 10, 6, 10, 0, tzinfo=dublin))

    def test_bad_calendar_specs_are_rejected(self):
        for days, times, zone in (("Fri..Mon", "07:00", "UTC"), ("Mon..Fri; rm", "07:00", "UTC"), ("Funday", "07:00", "UTC"),
                                  ("", "07:00", "UTC"), ("Mon..Fri", "7:00", "UTC"), ("Mon..Fri", "24:00", "UTC"),
                                  ("Mon..Fri", "15:00,07:00", "UTC"), ("Mon..Fri", "07:00,07:00", "UTC"),
                                  ("Mon..Fri", "07:00,07:30", "UTC"), ("Mon..Fri", "", "UTC"),
                                  ("Mon..Fri", "07:00,08:00,09:00,10:00,11:00,12:00,13:00", "UTC"),
                                  ("Mon..Fri", "07:00", "Not/AZone"), ("Mon..Fri", "07:00", "../etc/passwd"),
                                  ("Mon..Fri", "07:00", "America/Los_Angeles extra"), ("Mon..Fri", "07:00", ""), ("Mon..Fri", "07:00\n", "UTC"), ("Mon..Fri\n", "07:00", "UTC")):
            with self.subTest(days=days, times=times, zone=zone), self.assertRaises(schedule.ScheduleError):
                schedule.Schedule(days, times, zone)


class HealthTests(unittest.TestCase):
    def setUp(self):
        os.umask(0o077)
        self.tmp = tempfile.TemporaryDirectory(prefix="records-health-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "root"
        self.root.mkdir(mode=0o700)
        store.initialize(self.root / "ledger.sqlite")

    def add_run(self, run_id, started, ended, status="completed", kind="stage-runner"):
        with store.ledger(self.root / "ledger.sqlite") as con:
            con.execute("INSERT INTO runs(run_id,kind,started_at,ended_at,engine_version,image_digest,config_sha256,"
                        "coverage_cutoff,status,summary) VALUES(?,?,?,?,?,?,?,?,?,?)",
                        (run_id, kind, started.isoformat(), ended.isoformat() if ended else None, "t", None, None, None,
                         status, "{}"))
            con.commit()

    def statuses(self, now):
        report = schedule.health(self.root, now=now)
        return report["status"], [s["status"] for s in report["slots"]], report

    def test_only_known_terminal_statuses_count_as_a_run(self):
        slot = la(2026, 10, 1, 7, 0)
        for status, expected in {"completed": "ok", "completed_with_gaps": "gaps", "partial": "gaps", "held": "held",
                                 "failed": "failed", "interrupted": "failed", "unknown": "failed"}.items():
            with self.subTest(status=status):
                rows = [{"run_id": "r1", "started_at": (slot + timedelta(minutes=1)).isoformat(),
                         "ended_at": (slot + timedelta(minutes=2)).isoformat(), "status": status}]
                self.assertEqual(schedule.classify_slot(slot, rows, slot + timedelta(minutes=5)), (expected, "r1"))

    def test_never_and_missing_ledger(self):
        status, slots, report = self.statuses(la(2026, 10, 1, 9, 0))
        self.assertEqual((status, slots, report["exit_code"]), ("never", [], 1))
        missing = schedule.health(self.root / "nope", now=la(2026, 10, 1, 9, 0))
        self.assertEqual((missing["status"], missing["exit_code"]), ("never", 2))

    def test_ok_late_missed_failed_and_stalled(self):
        self.add_run("r1", la(2026, 10, 1, 7, 1), la(2026, 10, 1, 7, 9))
        self.assertEqual(self.statuses(la(2026, 10, 1, 8, 0))[0], "ok")
        # 15:00 slot due, inside grace, no run yet -> late (exit 0), the 07:00 slot still ok.
        status, slots, report = self.statuses(la(2026, 10, 1, 15, 20))
        self.assertEqual((status, slots[:2], report["exit_code"]), ("late", ["late", "ok"], 0))
        # Grace passed -> missed (exit 1).
        status, slots, report = self.statuses(la(2026, 10, 1, 16, 0))
        self.assertEqual((status, slots[:2], report["exit_code"]), ("missed", ["missed", "ok"], 1))
        # A failed run for the 15:00 slot.
        self.add_run("r2", la(2026, 10, 1, 15, 2), la(2026, 10, 1, 15, 3), status="failed")
        self.assertEqual(self.statuses(la(2026, 10, 1, 16, 0))[0], "failed")
        # Friday's 07:00 run started and never finalised: running inside grace, stalled after.
        self.add_run("r3", la(2026, 10, 2, 7, 1), None, status="running")
        status, slots, report = self.statuses(la(2026, 10, 2, 7, 20))
        self.assertEqual((status, slots[0]), ("degraded", "running"))  # degraded: Thursday 15:00 failed in lookback
        status, slots, report = self.statuses(la(2026, 10, 2, 9, 0))
        self.assertEqual((status, slots[0], report["exit_code"]), ("stalled", "stalled", 1))
        self.assertEqual(report["missed_in_lookback"], 2)

    def test_weekend_without_runs_is_not_late_missed_or_stalled(self):
        self.add_run("fri-am", la(2026, 10, 2, 7, 1), la(2026, 10, 2, 7, 9))
        self.add_run("fri-pm", la(2026, 10, 2, 15, 1), la(2026, 10, 2, 15, 9))
        for now in (la(2026, 10, 2, 15, 50), la(2026, 10, 3, 3, 0), la(2026, 10, 3, 15, 30), la(2026, 10, 4, 20, 30),
                    la(2026, 10, 5, 6, 59)):
            with self.subTest(now=now.isoformat()):
                status, slots, report = self.statuses(now)
                self.assertEqual((status, report["exit_code"], report["missed_in_lookback"]), ("ok", 0, 0), report)
                self.assertEqual(slots[0], "ok")
        report = schedule.health(self.root, now=la(2026, 10, 3, 12, 0))
        self.assertEqual(report["next_slot"], la(2026, 10, 5, 7, 0).isoformat())
        # Monday: the 07:00 slot is genuinely due, so no run is late and then missed.
        self.assertEqual(self.statuses(la(2026, 10, 5, 7, 10))[0], "late")
        self.assertEqual(self.statuses(la(2026, 10, 5, 8, 0))[0], "missed")

    def test_dropped_afternoon_style_slot_is_not_judged_under_a_custom_calendar(self):
        # One slot a day on Mon/Wed: a Tuesday with no run is not a miss, a Wednesday without one is.
        spec = schedule.Schedule("Mon,Wed", "07:00")
        self.add_run("mon", la(2026, 10, 5, 7, 1), la(2026, 10, 5, 7, 9))
        tuesday = schedule.health(self.root, now=la(2026, 10, 6, 15, 0), spec=spec)
        self.assertEqual((tuesday["status"], tuesday["days"], tuesday["schedule"]), ("ok", "Mon,Wed", ["07:00"]))
        self.assertEqual(schedule.health(self.root, now=la(2026, 10, 7, 9, 0), spec=spec)["status"], "missed")

    def test_run_finishing_after_slot_counts_for_that_slot(self):
        # Started 06:50 (before the 07:00 slot, e.g. Persistent catch-up after a reboot) and ended 07:10.
        self.add_run("r1", la(2026, 10, 1, 6, 50), la(2026, 10, 1, 7, 10))
        self.assertEqual(self.statuses(la(2026, 10, 1, 7, 30))[1][0], "ok")

    def test_record_writes_keyed_alerts_once_per_slot(self):
        self.add_run("r1", la(2026, 10, 1, 7, 1), la(2026, 10, 1, 7, 9))
        report = schedule.health(self.root, now=la(2026, 10, 1, 16, 0))
        self.assertEqual(schedule.record_health(self.root, report), 1)
        self.assertEqual(schedule.record_health(self.root, report), 1)
        con = sqlite3.connect(self.root / "ledger.sqlite")
        rows = con.execute("SELECT key,count,state FROM alerts").fetchall()
        con.close()
        self.assertEqual(rows, [("schedule:missed:2026-10-01T15:00:00-07:00", 2, "open")])

    def test_health_after_automated_review_reports_gaps_and_cli_exit_codes_agree(self):
        inbox = Path(self.tmp.name) / "inbox"
        inbox.mkdir(mode=0o700)
        (inbox / "m.eml").write_bytes(synthetic_email())
        Pipeline(self.root).run(inbox)
        now = datetime.now(ZoneInfo("UTC"))
        report = schedule.health(self.root, now=now)
        self.assertEqual(report["slots"][0]["status"], "gaps", report)
        self.assertEqual(report["status"], "gaps")
        result = subprocess.run([sys.executable, "-B", "-m", "campaign_tool.records", "health", "--root", str(self.root),
                                 "--days", "daily", "--now", now.isoformat(), "--json"], cwd=REPO, capture_output=True, text=True)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(json.loads(result.stdout)["status"], "gaps")
        # The same ledger two days later with no further runs is missed (daily calendar: no weekend gap).
        later = subprocess.run([sys.executable, "-B", "-m", "campaign_tool.records", "health", "--root", str(self.root),
                                "--days", "daily", "--now", (now + timedelta(days=2)).isoformat()], cwd=REPO, capture_output=True, text=True)
        self.assertEqual(later.returncode, 1)
        self.assertIn("missed", later.stdout)

    def anchor_cli(self, state, *extra, root=None):
        """Run health_main in-process; the export-root read is stubbed (the adapter is tested on real exports)."""
        out = io.StringIO()
        args = ["--root", str(root or self.root), "--now", la(2026, 10, 1, 7, 30).isoformat(), *extra]
        with mock.patch("campaign_tool.records.approval_anchor_status.from_export_root", return_value=state) as read, \
                contextlib.redirect_stdout(out):
            code = schedule.health_main(args)
        return code, out.getvalue(), read

    def test_approval_anchor_alert_is_content_free_report_only_and_raises_the_exit_code(self):
        self.add_run("r1", la(2026, 10, 1, 7, 1), la(2026, 10, 1, 7, 9))
        code, out, _ = self.anchor_cli("ok", "--console-export-root", "/x", "--json")
        report = json.loads(out)
        self.assertEqual((code, report["approval_anchor"], report["alerts"], report["status"]), (0, {"state": "ok"}, [], "ok"))
        for state in ("unavailable", "unknown"):
            code, out, read = self.anchor_cli(state, "--console-export-root", "/x", "--json")
            report = json.loads(out)
            self.assertEqual((code, report["status"], report["approval_anchor"], report["alerts"]),
                             (1, "ok", {"state": state}, [{"code": "APPROVAL_ANCHOR_UNAVAILABLE"}]))
            read.assert_called_once_with("/x")
        code, out, _ = self.anchor_cli("unavailable", "--console-export-root", "/x")
        self.assertEqual(code, 1)
        self.assertIn("  approval anchor: unavailable\n  alert: APPROVAL_ANCHOR_UNAVAILABLE\n", out)
        code, out, _ = self.anchor_cli("ok", "--console-export-root", "/x")
        self.assertIn("  approval anchor: ok\n", out)
        self.assertNotIn("APPROVAL_ANCHOR_UNAVAILABLE", out)

    def test_omitted_flag_is_unknown_and_never_reads_an_export(self):
        self.add_run("r1", la(2026, 10, 1, 7, 1), la(2026, 10, 1, 7, 9))
        code, out, read = self.anchor_cli("ok", "--json")
        self.assertEqual((code, json.loads(out)["approval_anchor"]), (1, {"state": "unknown"}))
        read.assert_not_called()

    def test_stronger_calendar_exit_code_is_kept_and_record_never_persists_the_anchor_alert(self):
        empty = Path(self.tmp.name) / "no-ledger"
        empty.mkdir(mode=0o700)
        code, _, _ = self.anchor_cli("unavailable", "--console-export-root", "/x", "--json", root=empty)
        self.assertEqual(code, 2)
        code, out, _ = self.anchor_cli("unavailable", "--console-export-root", "/x", "--json", "--record")
        self.assertEqual(code, 1)
        con = sqlite3.connect(self.root / "ledger.sqlite")
        keys = [row[0] for row in con.execute("SELECT key FROM alerts")]
        con.close()
        self.assertFalse([k for k in keys if "APPROVAL" in k.upper() or "anchor" in k], keys)
        self.assertEqual(json.loads(out)["alerts"], [{"code": "APPROVAL_ANCHOR_UNAVAILABLE"}])


class RenderAndActivationTests(unittest.TestCase):
    def setUp(self):
        os.umask(0o077)
        self.tmp = tempfile.TemporaryDirectory(prefix="records-sched-")
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.root = self.base / "root"
        self.root.mkdir(mode=0o700)
        self.mail = self.base / "mail.json"
        self.mail.write_text("{}")
        self.home = self.base / "home"
        self.home.mkdir(mode=0o700)
        self.bin = self.base / "bin"
        self.bin.mkdir(mode=0o700)
        self.calls = self.base / "systemctl.log"
        # Fake systemctl: logs every call; reports a legacy timer as enabled+active.
        shim = self.bin / "systemctl"
        shim.write_text("#!/bin/sh\n"
                        f"echo \"$@\" >> {self.calls}\n"
                        "case \"$*\" in\n"
                        "  *is-enabled*legacy-mail.timer*) echo enabled ;;\n"
                        "  *is-active*legacy-mail.timer*) echo active ;;\n"
                        "  *is-enabled*) echo disabled; exit 1 ;;\n"
                        "  *is-active*) echo inactive; exit 3 ;;\n"
                        "esac\n")
        os.chmod(shim, 0o700)
        self.env = {**os.environ, "PATH": f"{self.bin}:{os.environ['PATH']}", "HOME": str(self.home)}
        self.env.pop("XDG_CONFIG_HOME", None)

    def run_script(self, name, *args):
        return subprocess.run(["sh", str(self.root / "ops" / name), *args], env=self.env, capture_output=True, text=True)

    def test_render_writes_resolved_units_with_the_approved_calendar(self):
        written = schedule.render(self.root, engine_root=REPO, python="/opt/py/bin/python3", mail_config=self.mail, ocr=True)
        self.assertEqual(sorted(written), ["activate.sh", "records-run.service", "records-run.timer", "rollback.sh"])
        timer = (self.root / "ops/records-run.timer").read_text()
        for line in ("OnCalendar=Mon..Fri *-*-* 07:00:00 America/Los_Angeles",
                     "OnCalendar=Mon..Fri *-*-* 15:00:00 America/Los_Angeles", "Persistent=true", "Unit=records-run.service"):
            self.assertIn(line, timer)
        self.assertEqual(timer.count("OnCalendar="), 2)
        service = (self.root / "ops/records-run.service").read_text()
        self.assertIn("ExecStart=/opt/py/bin/python3 -m campaign_tool.records run --unattended --max-originals-per-run 200 --root", service)
        self.assertIn("--mail-config", service)
        self.assertIn(" --ocr --json", service)
        self.assertIn("ExecStartPost=/opt/py/bin/python3 -m campaign_tool.records health --root", service)
        self.assertNotIn("--days", service)  # the default calendar needs no flags
        self.assertIn("UMask=0077", service)
        self.assertNotIn("@", service.split("[Service]")[1])  # no unresolved placeholders
        for name in ("activate.sh", "rollback.sh"):
            self.assertEqual(oct(os.stat(self.root / "ops" / name).st_mode & 0o777), "0o700")
        for name in ("records-run.service", "records-run.timer"):
            self.assertEqual(oct(os.stat(self.root / "ops" / name).st_mode & 0o777), "0o600")

    def test_custom_calendar_renders_into_timer_and_health_command(self):
        spec = schedule.Schedule("Mon,Wed,Fri", "09:30,16:00", "America/New_York")
        schedule.render(self.root, engine_root=REPO, spec=spec)
        timer = (self.root / "ops/records-run.timer").read_text()
        self.assertIn("OnCalendar=Mon,Wed,Fri *-*-* 09:30:00 America/New_York\n", timer)
        self.assertIn("OnCalendar=Mon,Wed,Fri *-*-* 16:00:00 America/New_York\n", timer)
        self.assertNotIn("Los_Angeles", timer)
        self.assertIn("Persistent=true", timer)
        service = (self.root / "ops/records-run.service").read_text()
        self.assertIn("health --root", service)
        self.assertIn("--days Mon,Wed,Fri --times 09:30,16:00 --timezone America/New_York --record", service)

    def test_schedule_cli_rejects_a_bad_calendar_before_writing_anything(self):
        result = subprocess.run([sys.executable, "-B", "-m", "campaign_tool.records", "schedule", "render", "--root",
                                 str(self.root), "--engine-root", str(REPO), "--times", "07:00;reboot"],
                                cwd=REPO, capture_output=True, text=True)
        self.assertEqual(result.returncode, 2)
        self.assertFalse((self.root / "ops").exists())

    @unittest.skipUnless(shutil.which("systemd-analyze"), "systemd-analyze not installed")
    def test_calendar_lines_are_accepted_by_systemd_and_elapse_at_the_zone_instant(self):
        schedule.render(self.root, engine_root=REPO)
        timer = (self.root / "ops/records-run.timer").read_text()
        specs = [line.split("=", 1)[1] for line in timer.splitlines() if line.startswith("OnCalendar=")]
        self.assertEqual(len(specs), 2)
        # Saturday 2026-10-31 20:00 UTC: the next weekday slots are Monday 2026-11-02, after DST ended
        # (07:00 and 15:00 PST are 15:00 and 23:00 UTC); nothing elapses over the weekend.
        elapses = []
        for spec in specs:
            result = subprocess.run(["systemd-analyze", "calendar", "--base-time=2026-10-31 20:00:00 UTC", spec],
                                    capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            # systemd prints the elapse in the host zone and, when that differs, an "(in UTC)" line.
            utc_line = next((l for l in result.stdout.splitlines() if "(in UTC)" in l), None)
            line = utc_line or next(l for l in result.stdout.splitlines() if "Next elapse" in l)
            parts = line.split(":", 1)[1].strip().split()  # e.g. "Mon 2026-11-02 15:00:00 UTC"
            self.assertEqual(parts[-1], "UTC", line)
            elapses.append(datetime.fromisoformat(parts[1] + "T" + parts[2]))
        self.assertEqual([(e.month, e.day, e.hour, e.minute) for e in sorted(elapses)], [(11, 2, 15, 0), (11, 2, 23, 0)])

    def test_activate_dry_run_changes_nothing(self):
        schedule.render(self.root, engine_root=REPO)
        result = self.run_script("activate.sh", "--dry-run", "--retire", "legacy-mail.timer")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("+ systemctl --user disable --now legacy-mail.timer", result.stdout)
        self.assertIn("+ systemctl --user enable --now records-run.timer", result.stdout)
        self.assertFalse((self.home / ".config/systemd/user/records-run.timer").exists())
        self.assertFalse((self.root / "ops/activation-state.txt").exists())
        # Only the is-enabled/is-active probes ran against systemctl.
        calls = self.calls.read_text().splitlines() if self.calls.exists() else []
        self.assertTrue(all(c.split()[1] in ("is-enabled", "is-active") for c in calls), calls)

    def test_activate_then_rollback_restores_the_legacy_timer(self):
        schedule.render(self.root, engine_root=REPO)
        result = self.run_script("activate.sh", "--retire", "legacy-mail.timer")
        self.assertEqual(result.returncode, 0, result.stderr)
        units = self.home / ".config/systemd/user"
        self.assertTrue((units / "records-run.timer").exists())
        self.assertTrue((units / "records-run.service").exists())
        calls = self.calls.read_text().splitlines()
        self.assertIn("--user disable --now legacy-mail.timer", calls)
        self.assertIn("--user daemon-reload", calls)
        self.assertIn("--user enable --now records-run.timer", calls)
        self.assertLess(calls.index("--user disable --now legacy-mail.timer"), calls.index("--user enable --now records-run.timer"))
        state = (self.root / "ops/activation-state.txt").read_text()
        self.assertIn("legacy-mail.timer enabled=enabled active=active", state)
        self.calls.unlink()
        result = self.run_script("rollback.sh")
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.calls.read_text().splitlines()
        self.assertEqual(calls[0], "--user disable --now records-run.timer")
        self.assertIn("--user enable --now legacy-mail.timer", calls)
        self.assertFalse((units / "records-run.timer").exists())
        self.assertFalse((units / "records-run.service").exists())
        self.assertIn("untouched", result.stdout)

    def test_rollback_without_retired_timers_does_not_enable_anything(self):
        schedule.render(self.root, engine_root=REPO)
        self.run_script("activate.sh")
        self.calls.unlink()
        self.run_script("rollback.sh")
        calls = self.calls.read_text().splitlines()
        self.assertFalse(any("enable" in c for c in calls), calls)

    def test_schedule_cli_render_and_show(self):
        result = subprocess.run([sys.executable, "-B", "-m", "campaign_tool.records", "schedule", "render", "--root",
                                 str(self.root), "--engine-root", str(REPO)], cwd=REPO, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("activate.sh --dry-run first", result.stdout)
        shown = subprocess.run([sys.executable, "-B", "-m", "campaign_tool.records", "schedule", "show", "--now",
                                "2026-10-03T12:00:00-07:00"], cwd=REPO, capture_output=True, text=True)
        self.assertEqual(json.loads(shown.stdout)["next"], "2026-10-05T07:00:00-07:00")  # Saturday -> Monday


if __name__ == "__main__":
    unittest.main()
