"""Host schedule evidence from synthetic run reports; no project access."""
from contextlib import redirect_stdout
from datetime import timedelta
import io
import json
from pathlib import Path
import subprocess
import sys
from unittest.mock import patch

from campaign_tool.records import native_extract, pipeline_health as ph, run_report, run_stages, schedule
from campaign_tool.records import schedule_snapshot as ss
from tests.records.test_pipeline_health import Base, NOW, REPO, report_for
from tests import test_records_runtime as rt


class SnapshotTests(Base):
    def snapshot(self):
        path = self.target_dir / "schedule-snapshot.json"
        path.write_text(json.dumps(ss.export(self.target_dir / "reports", NOW)))
        return path

    def test_readable_snapshot_without_access_to_project_and_missed_slot_cli_alert(self):
        path = self.snapshot()
        with patch.object(schedule, "_runs", side_effect=PermissionError):
            current = self.assess(records_root=self.root / "inaccessible", schedule_snapshot_path=path)
        self.assertEqual(self.check(current, "schedule")["state"], "ok")
        self.assertEqual([c for c in current["checks"] if c["check"] not in ("schedule", "disk", "release_links")],
                         [c for c in self.assess()["checks"] if c["check"] not in ("schedule", "disk", "release_links")])
        self.assertEqual(self.check(current, "release_links")["reason_code"], "release_links_unavailable")  # the register is not readable here
        # The inaccessible records root cannot be measured; that is unknown, never ok (and the roomy runtime volume does not hide it).
        disk = self.check(current, "disk")
        self.assertEqual((disk["state"], disk["reason_code"], disk["path_role"]), ("unknown", "disk_unreadable", "records_root"))
        out = io.StringIO()
        with redirect_stdout(out):
            code = ph.main(["--runtime-dir", str(self.runtime), "--target", "t", "--root", str(self.root / "inaccessible"),
                            "--schedule-snapshot", str(path), "--now", (NOW + timedelta(hours=2)).isoformat(),
                            "--record-alerts", "--json"])
        self.assertEqual(code, 3)
        self.assertEqual(self.check(json.loads(out.getvalue()), "schedule")["reason_code"], "missed_slot")
        alert = json.loads((self.target_dir / "alerts/health-schedule-missed_slot.json").read_text())
        self.assertEqual((alert["state"], alert["reason_code"]), ("stop", "missed_slot"))

    def test_missing_unreadable_invalid_and_future_snapshot_never_fall_back_to_ok_ledger(self):
        path = self.target_dir / "schedule-snapshot.json"
        def check_unknown():
            item = self.check(self.assess(schedule_snapshot_path=path), "schedule")
            self.assertEqual((item["state"], item["reason_code"]), ("unknown", "schedule_unreadable"))
        check_unknown()
        original_read = ph._read_json
        def denied(p):
            if Path(p) == path:
                raise PermissionError
            return original_read(p)
        with patch.object(ph, "_read_json", side_effect=denied):
            check_unknown()
        path.write_text('{"schema":')
        check_unknown()
        data = ss.export(self.target_dir / "reports", NOW)
        data["generated_at"] = (NOW + timedelta(seconds=1)).isoformat()
        path.write_text(json.dumps(data))
        check_unknown()
        data = ss.export(self.target_dir / "reports", NOW)
        data["runs"][0]["ended_at"] = (NOW + timedelta(days=1)).isoformat()
        path.write_text(json.dumps(data))
        check_unknown()

    def test_report_status_mapping_custom_calendar_and_test_mode_exclusion(self):
        spec = schedule.Schedule("daily", "07:00,13:00,20:30")
        for status, expected in (("ok", "ok"), ("warn", "gaps"), ("fail", "failed")):
            with self.subTest(status=status):
                report = report_for(NOW - timedelta(minutes=10), "fail" if status == "fail" else "ok")
                if status == "warn":
                    report["overall_status"] = "warn"
                    report["stages"][0]["status"] = "warn"
                    report["stages"][0]["error_code"] = "SYNTHETIC_GAP"
                source = self.target_dir / "reports" / (report["run_id"] + ".json")
                source.write_text(json.dumps(report))
                data = ss.export(self.target_dir / "reports", NOW)
                self.assertEqual(ss.health(data, NOW, spec)["status"], expected)
                self.assertEqual(ss.health(data, NOW + timedelta(days=3), spec)["status"], "missed")
                report["mode"] = "test"
                source.write_text(json.dumps(report))
                self.assertEqual(len(ss.export(self.target_dir / "reports", NOW)["runs"]), 1)

    def test_schedule_warn_is_limited_to_matching_completed_document_gaps(self):
        spec = schedule.Schedule("daily", "07:00,13:00,20:30")
        report = report_for(NOW - timedelta(minutes=10), "ok")
        report["overall_status"] = "warn"
        for name, code in (("adoption", "ADOPTION_CODED_GAPS"), ("extract", "EXTRACT_DOCUMENT_FAILURES")):
            next(s for s in report["stages"] if s["name"] == name).update(status="warn", error_code=code)
        source = self.target_dir / "reports" / (report["run_id"] + ".json")
        source.write_text(json.dumps(report))
        path = self.snapshot()
        def state(latest):
            return ph._schedule(self.root, NOW, spec, path, latest)["state"]
        self.assertEqual(state(report), "warn")
        other = dict(report, run_id=report_for(NOW - timedelta(minutes=10), seq=1)["run_id"])
        self.assertEqual(state(other), "stop")  # same seconds, different run
        row = dict(run_id=report["run_id"], started_at=report["started_at"], ended_at=report["finished_at"],
                   status="completed_with_gaps")
        with patch.object(schedule, "_runs", return_value=([row], 0, 0)):
            self.assertEqual(ph._schedule(self.root, NOW, spec, latest=report)["state"], "warn")
            self.assertEqual(ph._schedule(self.root, NOW, spec, latest=other)["state"], "stop")
        self.assertEqual(state(dict(report, finished_at="other")), "stop")
        data = json.loads(path.read_text())
        data["runs"][0]["status"] = "partial"
        path.write_text(json.dumps(data))
        self.assertEqual(state(report), "stop")
        data["runs"][0]["status"] = "completed_with_gaps"
        data["schema"] = ss.SCHEMA
        for run in data["runs"]:
            del run["fingerprint"]
        path.write_text(json.dumps(data))
        self.assertEqual(state(report), "stop")  # legacy snapshot has no identity
        path = self.snapshot()
        report["stages"][0].update(status="warn", error_code="SYNTHETIC_GAP")
        self.assertEqual(state(report), "stop")

    def test_blocked_portal_links_are_named_document_gaps_not_a_stop(self):
        # run_stages portal counts a blocked (e.g. expired) document link on every run until resolved and continues.
        spec = schedule.Schedule("daily", "07:00,13:00,20:30")
        report = report_for(NOW - timedelta(minutes=10), "ok")
        report["overall_status"] = "warn"
        if not any(s["name"] == "portal" for s in report["stages"]):
            report["stages"].append({"name": "portal", "status": "ok", "error_code": None})
        portal = next(s for s in report["stages"] if s["name"] == "portal")
        portal.update(status="warn", error_code="PORTAL_FETCH_BLOCKED")
        (self.target_dir / "reports" / (report["run_id"] + ".json")).write_text(json.dumps(report))
        path = self.snapshot()
        def state(code, needs):
            portal.update(status="warn", error_code=code)
            report["needs_g"] = [{"code": c, "stage": "portal", "severity": "action", "count": 2} for c in needs]
            return ph._schedule(self.root, NOW, spec, path, report)["state"]
        self.assertEqual(state("PORTAL_FETCH_BLOCKED", ["PORTAL_FETCH_BLOCKED"]), "warn")
        self.assertEqual(state("PORTAL_HTTP_404", ["PORTAL_HTTP_404", "PORTAL_FETCH_BLOCKED"]), "warn")
        # Any other portal action still stops, even when a blocked link names the stage.
        self.assertEqual(state("PORTAL_FETCH_BLOCKED", ["PORTAL_FETCH_BLOCKED", "PORTAL_HOST_NOT_ALLOWLISTED"]), "stop")
        self.assertEqual(state("PORTAL_HOST_REFUSED", []), "stop")
        self.assertEqual(state("PORTAL_INTAKE_FAILED", []), "stop")

    def test_arrival_run_in_the_slot_window_keeps_coded_gaps_a_warning(self):
        # An arrival-triggered run inside a slot's window becomes that slot's newest run. With only the same named
        # per-document gaps it is a warning like the scheduled run; a manual run, a new gap or a stale snapshot stops.
        spec = schedule.Schedule("daily", "07:00,13:00,20:30")
        reports = self.target_dir / "reports"
        path = self.target_dir / "schedule-snapshot.json"
        def state(mode, seq, code="EXTRACT_DOCUMENT_FAILURES", refresh=True):
            report = report_for(NOW - timedelta(minutes=30 - seq), "ok", seq)
            report.update(mode=mode, overall_status="warn")
            for name, error in (("adoption", "ADOPTION_CODED_GAPS"), ("extract", code)):
                next(s for s in report["stages"] if s["name"] == name).update(status="warn", error_code=error)
            if mode == "arrival":
                report["trigger"] = "arrival"
            for target in (reports / (report["run_id"] + ".json"), self.target_dir / "run-report.json"):
                target.write_text(json.dumps(report))
            if refresh:
                path.write_text(json.dumps(ss.export(reports, NOW)))
            item = self.check(self.assess(schedule_snapshot_path=path, spec=spec), "schedule")
            (reports / (report["run_id"] + ".json")).unlink()
            return item["state"], item["reason_code"]
        self.assertEqual(state("scheduled", 0), ("warn", "schedule_gaps"))
        self.assertEqual(state("arrival", 1), ("warn", "schedule_gaps"))
        self.assertEqual(state("arrival", 2, "SYNTHETIC_GAP"), ("stop", "schedule_gaps"))
        self.assertEqual(state("manual", 3), ("stop", "schedule_gaps"))
        self.assertEqual(state("arrival", 4, refresh=False), ("stop", "schedule_gaps"))  # snapshot names another run

    def test_counted_and_accepted_gaps_read_ok_but_anything_new_still_warns(self):
        # A standing warning hides a newly missed record. Only counts the operator accepted may read ok.
        spec = schedule.Schedule("daily", "07:00,13:00,20:30")
        report = report_for(NOW - timedelta(minutes=10), "ok")
        report.update(mode="scheduled", overall_status="warn")
        stages = {s["name"]: s for s in report["stages"]}
        stages["adoption"].update(status="warn", error_code="ADOPTION_CODED_GAPS")
        stages["extract"].update(status="warn", error_code="EXTRACT_DOCUMENT_FAILURES",
                                 counts={"input": 9, "output": 0, "skipped": 6, "failed": 3})

        def needs(adoption=5, corrupt=3, waiting=4, extra=()):
            rows = [("adoption", "ADOPTION_CODED_GAPS", "info", adoption),
                    ("extract", "EXTRACT_CORRUPT_DOCUMENT", "action", corrupt),
                    ("extract", "EXTRACT_PRESERVE_PENDING", "info", waiting),
                    ("adoption", "ADOPT_BACKUP_SKIPPED", "info", 1), *extra]
            return [dict(zip(("stage", "code", "severity", "count"), row)) for row in rows if row[3]]  # as the runner

        report["needs_g"] = needs()
        for target in (self.target_dir / "reports" / (report["run_id"] + ".json"), self.target_dir / "run-report.json"):
            target.write_text(json.dumps(report))
        snapshot = self.snapshot()
        accepted = self.target_dir / ph.ACCEPTED_GAPS_NAME
        good = {"schema": ph.ACCEPTED_GAPS_SCHEMA,
                "accepted": {"ADOPTION_CODED_GAPS": 5, "EXTRACT_CORRUPT_DOCUMENT": 3,
                             "EXTRACT_PRESERVE_PENDING": 4}}

        def check(body=good, latest=report):
            accepted.write_text(body if isinstance(body, str) else json.dumps(body))
            item = ph._schedule(self.root, NOW, spec, snapshot, latest, accepted)
            return item["state"], item["reason_code"]

        warn = ("warn", "schedule_gaps")
        self.assertEqual(check(), ("ok", "schedule_gaps_accepted"))
        item = self.check(self.assess(schedule_snapshot_path=snapshot, spec=spec), "schedule")
        self.assertEqual(item["reason_code"], "schedule_gaps_accepted")  # assess reads the file in the target folder
        # Only the named document gaps can be accepted. The report schema allows an action or a blocking item on a
        # stage that is ok; neither may read ok, even when someone listed its code.
        listed = dict(good, accepted=dict(good["accepted"], OUTPUTS_SYNTHETIC=9, EXTRACT_SYNTHETIC=9))
        for stage, code, severity in (("outputs", "OUTPUTS_SYNTHETIC", "action"),
                                      ("outputs", "OUTPUTS_SYNTHETIC", "blocking"),
                                      ("extract", "EXTRACT_SYNTHETIC", "action"),
                                      ("outputs", "EXTRACT_CORRUPT_DOCUMENT", "action"),
                                      ("adoption", "ADOPTION_CODED_GAPS", "blocking")):
            rows = [r for r in needs() if (r["stage"], r["code"]) != (stage, code)]
            aside = dict(report, needs_g=rows + [dict(stage=stage, code=code, severity=severity, count=1)])
            run_report.validate_run_report(aside)
            for body in (good, listed):
                with self.subTest(stage=stage, code=code, severity=severity, listed=body is listed):
                    self.assertEqual(check(body, aside), warn)
        for name, needed in (("more mail gaps", needs(adoption=6)), ("more bad documents", needs(corrupt=4)),
                             ("a new code", needs(extra=[("extract", "EXTRACT_DECODER_NEEDED", "action", 1)])),
                             ("failures nothing counts", needs(corrupt=2)), ("no counted item", needs()[1:]),
                             # A backlog beside accepted failures is a document not yet read.
                             ("more waiting documents", needs(waiting=5)), ("fewer than accepted", needs(waiting=3)),
                             ("none waiting any more", needs(waiting=0)),
                             ("deferred documents", needs(extra=[("extract", "EXTRACT_DEFERRED", "info", 1)])),
                             # A document waiting for a decoder is skipped, so it covers no failure.
                             ("a decoder wait covers no failure", needs(corrupt=2, extra=[
                                 ("extract", "EXTRACT_DECODER_NEEDED", "action", 1)]))):
            with self.subTest(name):
                self.assertEqual(check(latest=dict(report, needs_g=needed)), warn)
        for name, body in (("damaged", "{"), ("other schema", dict(good, schema="x")),
                           ("no table", {"schema": ph.ACCEPTED_GAPS_SCHEMA}), ("text count", dict(
                               good, accepted=dict(good["accepted"], EXTRACT_CORRUPT_DOCUMENT="3")))):
            with self.subTest(name):
                self.assertEqual(check(body), warn)
        outcomes = dict.fromkeys(native_extract.OUTCOMES, 0)
        outcomes.update({native_extract.CORRUPT: 3, native_extract.PRESERVE_PENDING: 4, native_extract.DEFERRED: 1})
        real = run_stages.extract_result(dict(outcomes=outcomes, new_units=0, new_pages=0, attempted=3,
                                              unexpected_failures=0))[0]
        self.assertEqual(real["error_code"], "EXTRACT_DOCUMENT_FAILURES")
        rows = [r for r in needs() if r["stage"] != "extract"]
        rows += [dict(item, stage="extract") for item in real["needs_g"]]
        listed = dict(good, accepted=dict(good["accepted"], EXTRACT_DEFERRED=9))
        self.assertEqual(check(listed, dict(report, needs_g=rows)), warn)
        # The standing backlog alone reads ok only when it was accepted, at exactly this count.
        rows = [r for r in rows if r["code"] != "EXTRACT_DEFERRED"]
        self.assertEqual(check(good, dict(report, needs_g=rows)), ("ok", "schedule_gaps_accepted"))
        unlisted = dict(good, accepted={k: v for k, v in good["accepted"].items() if k != "EXTRACT_PRESERVE_PENDING"})
        self.assertEqual(check(unlisted, dict(report, needs_g=rows)), warn)
        # The runner's own report of an emptied backlog carries no item for it; the accepted 4 must still notice.
        outcomes.update({native_extract.PRESERVE_PENDING: 0, native_extract.DEFERRED: 0})
        emptied = run_stages.extract_result(dict(outcomes=outcomes, new_units=0, new_pages=0, attempted=3,
                                                 unexpected_failures=0))[0]
        rows = [r for r in needs() if r["stage"] != "extract"]
        rows += [dict(item, stage="extract") for item in emptied["needs_g"]]
        self.assertEqual([r["code"] for r in rows if r["stage"] == "extract"], ["EXTRACT_CORRUPT_DOCUMENT"])
        self.assertEqual(check(good, dict(report, needs_g=rows)), warn)
        accepted.unlink()
        self.assertEqual(ph._schedule(self.root, NOW, spec, snapshot, report, accepted)["state"], "warn")
        stages["adoption"].update(error_code="SYNTHETIC_GAP")  # an unknown gap stops, whatever is accepted
        self.assertEqual(check(), ("stop", "schedule_gaps"))

    def test_export_and_atomic_import_cli_allow_only_metadata_and_reject_bad_input(self):
        exported = subprocess.run([sys.executable, "-B", "-m", "campaign_tool.records.schedule_snapshot", "--reports",
                                   str(self.target_dir / "reports")], cwd=REPO, capture_output=True, text=True)
        self.assertEqual(exported.returncode, 0, exported.stderr)
        data = json.loads(exported.stdout)
        self.assertEqual(set(data["runs"][0]), {"started_at", "ended_at", "status", "fingerprint"})
        self.assertRegex(data["runs"][0]["fingerprint"], r"^[0-9a-f]{64}$")
        self.assertNotIn(json.loads((self.target_dir / "run-report.json").read_text())["run_id"], exported.stdout)
        self.assertNotIn(str(self.root), exported.stdout)
        self.assertNotIn("run_id", exported.stdout)
        path = self.target_dir / "schedule-snapshot.json"
        command = [sys.executable, "-B", "-m", "campaign_tool.records.schedule_snapshot", "--out", str(path)]
        installed = subprocess.run(command, input=exported.stdout, cwd=REPO, capture_output=True, text=True)
        self.assertEqual(installed.returncode, 0, installed.stderr)
        self.assertEqual(json.loads(path.read_text()), data)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        before = path.read_bytes()
        for bad in ("", "{}", exported.stdout + "truncated", "x" * (ss.MAX_BYTES + 1)):
            result = subprocess.run(command, input=bad, cwd=REPO, capture_output=True, text=True)
            self.assertEqual(result.returncode, 2)
            self.assertEqual(path.read_bytes(), before)
        data["private_text"] = "synthetic forbidden field"
        with self.assertRaises(ValueError):
            ss.validate(data, NOW + timedelta(days=1))


class SnapshotWrapperTests(rt.RuntimeHarness):
    def test_wrapper_installs_host_evidence_without_container_exec_and_preserves_it_on_failure(self):
        self.target_dir.mkdir(parents=True, exist_ok=True)
        legacy = self.target_dir / "schedule-snapshot.json"
        legacy.write_text(json.dumps({"schema": ss.SCHEMA, "generated_at": NOW.isoformat(), "runs": []}))
        preimage = legacy.read_bytes()
        result = self.run_script()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(legacy.read_bytes(), preimage)
        path = self.target_dir / "schedule-snapshot-v2.json"
        self.assertEqual(json.loads(path.read_bytes())["schema"], ss.BOUND_SCHEMA)
        self.assertEqual(json.loads(path.read_text())["runs"], [])  # TEST runs cannot satisfy LIVE's calendar
        self.assertIn("schedule snapshot installed", self.log())
        self.assertFalse(any(call.startswith("exec ") for call in self.calls()))
        # Exercise the rendered post-step on the same target's synthetic non-test report.
        archived = next((self.target_dir / "reports").glob("run_*.json"))
        report = json.loads(archived.read_text())
        report["mode"] = "manual"
        archived.write_text(json.dumps(report))
        wrapper = self.script.read_text()
        function = wrapper.split("# SCHEDULE-SNAPSHOT-BEGIN", 1)[1].split("\n", 1)[1].split("# SCHEDULE-SNAPSHOT-END", 1)[0]
        script = self.tmp / "snapshot-step.sh"
        prefix = (f'#!/bin/sh\nset -eu\nENGINE_DIR={REPO}\nHOST_PYTHON={sys.executable}\n'
                  f'TIMEOUT={self.values["TIMEOUT"]}\nTARGET_DIR={self.target_dir}\n'
                  'SCHEDULED_TARGET=TEST\nTARGET=${1:-TEST}\nKILL_AFTER=2\nDOCKER_CMD_TIMEOUT=1\n'
                  'INVOCATION_DEADLINE_USE=$(( $(date +%s) + 10 ))\nlog() { printf "%s\\n" "$*"; }\n')
        script.write_text(prefix + function + '\nschedule_snapshot_step\n')
        subprocess.run(["sh", str(script)], check=True, capture_output=True)
        self.assertEqual(len(json.loads(path.read_text())["runs"]), 1)
        before = path.read_bytes()
        archived.write_text("truncated")
        result = subprocess.run(["sh", str(script)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0)
        self.assertIn("schedule snapshot FAILED", result.stdout)
        self.assertEqual(path.read_bytes(), before)
        result = subprocess.run(["sh", str(script), "OTHER"], check=True, capture_output=True)
        self.assertEqual(result.stdout, b"")
        self.assertEqual(path.read_bytes(), before)
