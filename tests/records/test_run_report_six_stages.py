"""Every reader of a stored run report takes one with the six stages of a run, or with the eight it had until AGE-8517.

``answers`` asks each reader once. Without a line about delta or digest_gates, a run must read the same in both shapes."""
import copy
import io
import json
import re
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from pathlib import Path

from campaign_tool.records import console_automation, golive_ledger, golive_next, golive_stages, holds, notify_text
from campaign_tool.records import pipeline_health, run_coverage, run_orchestrator, run_report, schedule_snapshot
from campaign_tool.records.console_page_stages import NAMES
from tests.records.test_arrival_summary import load_notify
from tests.records.test_console_copy import visible_text
from tests.records.test_console_snapshot import Panel
from tools import run_report_backlog, run_report_check, run_report_review, stage_stale_check

ROOT = Path(__file__).resolve().parents[2]
EIGHT = ("sync", "delta", "adoption", "portal", "extract", "digest_gates", "outputs", "notify")
SIX = ("sync", "adoption", "portal", "extract", "outputs", "notify")
NOW = datetime(2026, 1, 2, tzinfo=timezone.utc)
COUNTS = {"sync": (3, 3, 0), "adoption": (4, 4, 0), "extract": (50, 40, 10), "outputs": (7, 7, 0), "notify": (1, 1, 0)}
PAGES = ("/", "/runs", "/automation", "/stages", "/golive", "/health", "/coverage", "/oversight", "/jobs")


def made(names, kind="ok", hour=6):
    """A made-up report. Only extract has 50 documents and ten refusals, so a reader that takes another stage shows."""
    data = json.loads((ROOT / "examples/run-report/records-run-report-v1.synthetic.json").read_text(encoding="utf-8"))
    data.update(run_id="run_20260101T%02d0000Z_0a1b2c3d" % hour, mode="scheduled", started_at="2026-01-01T%02d:00:00Z" % hour,
                finished_at="2026-01-01T%02d:07:30Z" % hour, needs_g=[], refusals={"not_accepted_coded": 10, "unlisted": 20})
    data["stages"] = [dict(name=name, status="ok", error_code=None, duration_seconds=1.5, counts=dict(
        zip(("input", "output", "failed", "skipped"), (*COUNTS.get(name, (0, 0, 0)), 0)))) for name in names]
    stage = {s["name"]: s for s in data["stages"]}
    stage["extract"]["outcomes"] = [{"code": "EXTRACTED", "count": 40}, {"code": "EXTRACT_NOT_ACCEPTED", "count": 10}]
    if kind == "needs":
        stage["extract"].update(status="warn", error_code="EXTRACT_DOCUMENT_FAILURES")
        data["needs_g"] = [{"code": "EXTRACT_NOT_ACCEPTED", "stage": "extract", "severity": "action", "count": 10},
                           {"code": "PORTAL_RETRY_EXHAUSTED", "stage": "portal", "severity": "info", "count": 1}]
    if kind == "failed":  # adoption fails, everything after it is skipped, the message still goes out
        stage["adoption"].update(status="fail", error_code="ADOPTION_FAILED")
        del stage["extract"]["outcomes"], data["refusals"]
        for name in names[names.index("adoption") + 1:-1]:
            stage[name].update(status="skipped", error_code="UPSTREAM_FAILED", duration_seconds=None,
                               counts=dict.fromkeys(stage[name]["counts"], 0))
    data["overall_status"] = {"ok": "ok", "needs": "warn", "failed": "fail"}[kind]
    return data


def said(main, *args):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = main([str(arg) for arg in args])
    return "exit %s\n%s%s" % (code, out.getvalue(), err.getvalue())


class Readers(Panel):
    def answers(self, *reports):
        """{reader: its whole answer}; the last report is the newest run."""
        target = self.tmp / ("runtime%d" % len(list(self.tmp.glob("runtime*")))) / "t"
        archive, newest = target / "reports", reports[-1]
        for folder in (archive, target / "alerts", target / "golive-evidence"):
            folder.mkdir(parents=True, mode=0o700)
        for data in reports:
            (archive / (data["run_id"] + ".json")).write_text(json.dumps(data))
        latest = target / "run-report.json"
        latest.write_text(json.dumps(newest))
        baseline = self.tmp / "baseline.json"
        baseline.write_text(json.dumps({"schema_version": 1, "needs_g": []}))
        pending = copy.deepcopy(newest)
        pending["stages"][-1].update(status="skipped", error_code="NOTIFY_PENDING")
        ended = {}
        alert = ("--alerts-dir", target / "ended", "--exit-code", 0)
        for verb, main, args in (  # the address is refused before anything could be sent
                ("notify-suppressed", run_orchestrator.main, ("notify-suppressed",)),
                ("notify-fallback", run_orchestrator.main, ("notify-fallback", *alert, "--reason", "helper_failed", "--only-if-pending")),
                ("notify.py", load_notify().main, (*alert, "--api-base", "https://example.invalid"))):
            path = self.tmp / "pending.json"
            path.write_text(json.dumps(pending))
            code = said(main, *args, "--report", path).splitlines()[0]
            stages = json.loads(path.read_text())["stages"]
            ended[verb] = code + "\n" + "\n".join("%s %s %s" % (s["name"], s["status"], s["error_code"]) for s in stages)
        found = {
            "run_coverage": said(run_coverage.main, "--report", latest),
            "golive_stages": said(golive_stages.main, "--reports", archive),
            "golive_ledger": said(golive_ledger.main, "--reports", archive, "--evidence", target / "golive-evidence"),
            "golive_next": said(golive_next.main, "--reports", archive, "--evidence", target / "golive-evidence"),
            "schedule_snapshot": json.dumps(schedule_snapshot.export(archive, NOW)),
            "holds": repr(holds.parse_report(latest.read_bytes())),
            "pipeline_health": json.dumps(pipeline_health.assess(
                runtime_dir=str(target.parent), target="t", records_root=self.live / "processing-v1", now=NOW, check_disk=False)),
            "message": notify_text.compose(newest, "Records", 12),
            "arrival message": notify_text.compose(dict(newest, trigger="arrival", mode="arrival"), "Records", 12),
            "run_report_check": said(run_report_check.main, latest, "--baseline", baseline, "--prior", latest),
            "run_report_review": said(run_report_review.main, "summary", "--dir", archive),
            "run_report_backlog": said(run_report_backlog.main, latest),
            "stage_stale_check": said(stage_stale_check.main, "check", "--reports", archive, "--now", "2026-01-02T00:00:00Z"),
            **ended}
        if self.server is None:
            self.make_export()
            self.up(as_of="2026-01-02")
        self.server.options["run_report_path"] = str(latest)
        for page in (*PAGES, "/run?id=" + newest["run_id"]):
            found[page.partition("?")[0]] = self.get(page)
        return found

    def both(self, kind):
        """The answers to three runs of one kind, as eight stages and as six."""
        return [self.answers(*(made(names, kind, hour) for hour in (6, 9, 12))) for names in (EIGHT, SIX)]

    def assert_same(self, eight, six, *but):
        for reader in eight.keys() - set(but):
            with self.subTest(reader=reader):
                cut = [re.sub(r"Checked [^.]*\.|\d+ (hours?|days) ago", "", answer) for answer in (eight[reader], six[reader])]
                self.assertEqual(*cut)
                self.assertNotRegex(six[reader], "digest_gates|not valid|unreadable JSON")


class SixStages(Readers):
    SHOW_STAGES = ("golive_stages", "arrival message", "run_report_check", "run_report_review", "notify-suppressed",
                   "notify-fallback", "notify.py", "stage_stale_check", "/runs", "/run", "/automation", "/stages")

    def test_only_the_two_lists_pass_each_in_its_order(self):
        self.assertEqual(run_report.STAGE_ORDERS, (EIGHT, SIX))
        self.assertEqual(run_report.STAGE_ORDER, SIX)  # what a run writes
        forms = run_report.load_schema()["properties"]["stages"]["oneOf"]
        self.assertEqual([tuple(entry["properties"]["name"]["const"] for entry in form["prefixItems"]) for form in forms],
                         [EIGHT, SIX])
        self.assertEqual([(form["minItems"], form["maxItems"]) for form in forms], [(8, 8), (6, 6)])
        for names in (EIGHT, SIX):
            run_report.validate_run_report(made(names))
        short, order = r"^\$\.stages: fewer than minItems 8 entries$", r"^\$\.stages: expected stage order \['sync', 'delta', "
        for names, words in (
                (tuple(n for n in EIGHT if n != "delta"), short), (tuple(n for n in EIGHT if n != "digest_gates"), short),
                (("sync", "adoption", "adoption", "extract", "outputs", "notify"), short),
                (("sync", "portal", "adoption", "extract", "outputs", "notify"), short), (tuple(reversed(SIX)), short),
                (("sync", "delta", "portal", "extract", "outputs", "notify"), short), (SIX[:-1], short), (SIX + ("notify",), short),
                (("sync", "adoption", "delta", *EIGHT[3:]), order), (EIGHT[:-1] + ("outputs",), order),
                (SIX + ("outputs", "notify"), order), (EIGHT + ("notify",), order)):
            report = made(SIX)
            kept = {s["name"]: s for s in made(EIGHT)["stages"]}
            report["stages"] = [copy.deepcopy(kept[name]) for name in names]
            with self.subTest(names=names), self.assertRaisesRegex(ValueError, words):
                run_report.validate_run_report(report)
        for names in (EIGHT, SIX):
            report = made(names)
            report["stages"][1]["name"] = "catalog"
            with self.subTest(renamed=len(names)), self.assertRaisesRegex(ValueError, "'catalog' is not one of"):
                run_report.validate_run_report(report)

    def test_the_rules_of_extract_and_notify_find_their_stage(self):
        for names in (EIGHT, SIX):
            for block in ({"not_accepted_coded": 11, "unlisted": 0}, {"not_accepted_coded": 0, "unlisted": 51}):
                with self.subTest(names=len(names), block=block), self.assertRaisesRegex(ValueError, "refusal count exceeds"):
                    run_report.validate_run_report(dict(made(names), refusals=block))
            with self.subTest(names=len(names)), self.assertRaisesRegex(ValueError, "requires the notify stage"):
                run_report.validate_run_report(dict(made(names), notify_failed=True))

    def test_a_run_that_worked(self):
        eight, six = self.both("ok")
        self.assert_same(eight, six, *self.SHOW_STAGES)
        self.assertIn("P17 PASS refusal coverage; unlisted=20", six["run_report_check"])
        self.assertIn("CHECK extract PASS input=50 output=40", six["run_report_check"])
        self.assertIn("WORK | sync=ok out=3 adoption=ok out=4 portal=ok out=0 extract=ok out=40 outputs=ok out=7\n",
                      six["run_report_review"])
        self.assertIn("WORK | counts | EXTRACTED=40 EXTRACT_NOT_ACCEPTED=10 unmapped=0", six["run_report_review"])
        self.assertIn("Done: sync ok 3/3, adoption ok 4/4, portal ok, extract ok 40/50, outputs ok 7/7.", six["arrival message"])
        self.assertIn("All 6 steps worked.", visible_text(six["/run"]))
        self.assertIn("<h2>4. extract: ok</h2>", six["/run"])
        self.assertIn("<h2>Last update: Jan 1, 4:00 AM</h2><p>Worked.</p>", six["/runs"])
        # The two stages that left are no row "UNKNOWN: no stage evidence", which reads as a gap.
        self.assertEqual([name for name in EIGHT if "<td>%s</td>" % name in six["/automation"]], list(SIX))
        self.assertNotIn("no stage evidence", six["/automation"])
        self.assertRegex(six["golive_stages"], r"\n5 \| Save \+ extract text \| proven \| run_20260101T120000Z")
        self.assertRegex(six["golive_stages"], r"\n8 \| Digest gates \| not reported \| - ")
        self.assertIn(" stages=5 alerts=0 ", six["stage_stale_check"])
        self.assertIn(" stages=7 alerts=0 ", eight["stage_stale_check"])
        for verb, end in (("notify-suppressed", "skipped NOTIFY_SUPPRESSED_ATTENDED"), ("notify-fallback", "fail NOTIFY_HELPER_FAILED"),
                          ("notify.py", "fail NOTIFY_API_BASE_NOT_ALLOWED")):
            self.assertEqual(six[verb].splitlines()[0], "exit 0")
            self.assertEqual(six[verb].splitlines()[1:], ["%s ok None" % name for name in SIX[:-1]] + ["notify " + end])

    def test_a_run_with_items_that_wait(self):
        eight, six = self.both("needs")
        self.assert_same(eight, six, *self.SHOW_STAGES)
        self.assertIn("completed with warnings (extract EXTRACT_DOCUMENT_FAILURES)", six["message"])
        self.assertIn("Needs G: 2 item(s).", six["message"])
        self.assertIn("EXTRACT_NOT_ACCEPTED x10", six["run_report_backlog"])
        self.assertIn("outcome match", six["run_report_backlog"])
        self.assertIn('<a href="#stage-4">4. extract: warn</a>', six["/run"])
        self.assertIn("Worked, with a warning in reading documents.", six["/runs"])
        self.assertIn("10 waiting for you in reading documents", visible_text(six["/automation"]))

    def test_a_run_that_failed_with_a_skipped_tail(self):
        eight, six = self.both("failed")
        self.assert_same(eight, six, *self.SHOW_STAGES)
        self.assertIn("failed at stage adoption (ADOPTION_FAILED, exit 12)", six["message"])
        self.assertIn("repeated_failures", six["pipeline_health"])
        shown = visible_text(six["/run"])
        self.assertIn("Failed at adding new records.", shown)
        self.assertIn("3 later steps were skipped because of this.", shown)  # portal, extract, outputs
        self.assertIn("4 later steps were skipped because of this.", visible_text(eight["/run"]))
        self.assertIn("In the last update, 3 later steps did not run.", visible_text(six["/automation"]))
        self.assertEqual(re.findall(r"stale:(\w+)", six["stage_stale_check"]), ["adoption", "extract", "outputs", "portal"])

    def test_a_stage_that_left_keeps_its_history(self):
        gone, never = "The last real update did not check it. ", "It has not passed in any real update yet."
        for status, words in (("ok", gone + "Last passed 1 real update ago."), ("fail", gone + never), (None, gone + never)):
            runs = [made(EIGHT if status else SIX, hour=6), made(EIGHT if status else SIX, hour=9), made(SIX, hour=12)]
            for run in runs[:2] if status else ():
                run["stages"][5].update(status=status, error_code="GATES_FAILED" if status == "fail" else None)
                if status == "ok":
                    run["stages"][5].update(counts=dict(input=1, output=1, failed=0, skipped=0),
                                            outcomes=[{"code": "GATE_COMPLETED_THIS_RUN", "count": 1}])
                run["overall_status"] = status
            with self.subTest(status=status):
                found = self.answers(*runs)
                listed = dict(re.findall(r"<li><strong>(.*?)</strong><span>(.*?)</span></li>", found["/stages"]))
                self.assertEqual(listed[NAMES["8"]], words)
                self.assertEqual(listed[NAMES["16"]], "No real update has checked it yet.")  # no report ever has this step
                if status == "ok":
                    for reader in ("golive_stages", "golive_ledger"):
                        self.assertRegex(found[reader], r"(?m)^8 .*run_20260101T090000Z")

    def test_without_a_report_the_automation_page_lists_the_stages_of_the_run(self):
        page = "".join(console_automation._technical(dict(console_automation.load(None, units=()), now=NOW.isoformat())))
        self.assertEqual(page.count("no stage evidence"), len(run_report.STAGE_ORDER))
