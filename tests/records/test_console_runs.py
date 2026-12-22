"""GET /runs: run history over a synthetic <runtime>/<target>/reports directory (DFCON17-02)."""
import http.client
import json
import os
import re
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from campaign_tool.records import admin_panel as ap, console_page_runs as page, console_runs_model as model
from tests.records.export_console import serve_export
from tests.records.test_console_copy import banned_words, visible_text
from tests.records.test_console_snapshot import RUN, Panel
from tests.records.test_pipeline_health import NOW, report_for

BASE = datetime(2026, 11, 1, 12, 0, tzinfo=timezone.utc)
STAGE_CODE = "OUTPUTS_APPROVAL_QUEUE_UNAVAILABLE"


def make(i, kind="ok"):
    """One finished report; i is its finish hour after BASE (and its sequence, so every run id is distinct)."""
    data = report_for(BASE + timedelta(hours=i), "fail" if kind == "fail" else "ok", seq=i)
    if kind == "warn":
        data["stages"][4].update(status="warn", error_code="EXTRACT_NOT_ACCEPTED")
        data["overall_status"] = "warn"
    if kind == "fail":
        data["stages"][0].update(error_code=STAGE_CODE)
        data["mode"], data["trigger"] = "arrival", "arrival"
    return data


def runs_list(html):
    """The plain-words run list, folded runs included (it ends where Technical details start)."""
    return html.split('<ul class="runs">', 1)[1].split('<details class="tech">', 1)[0]


class RunHistory(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.target = Path(tmp.name) / "t"
        self.reports = self.target / "reports"
        self.reports.mkdir(parents=True)
        self.path = str(self.target / "run-report.json")

    def put(self, data, name=None):
        (self.reports / (name or data["run_id"] + ".json")).write_text(json.dumps(data))

    # Owner: the list boundary. Fails if the cap is applied before validation, a rejected file takes a slot or is
    # dropped uncounted, rows are not newest-first, a stage chip or code is lost, or the time is not Pacific.
    # AGE-3184: the same rows read in plain words (when, why it started, how it went, which steps had problems) with one
    # button to the newest run; run ids, stage codes and the full table sit under Technical details.
    def test_runs_keeps_thirty_valid_and_names_rejected_reports(self):
        for i in range(31):
            self.put(make(i, {5: "warn", 30: "fail"}.get(i, "ok")))
        self.put(make(40), name="run_20261101T000000Z_deadbeef.json")  # filename and report id disagree
        (self.reports / (make(41)["run_id"] + ".json")).write_text("{not json")  # invalid
        self.put(report_for(datetime(2099, 1, 1, tzinfo=timezone.utc), seq=99))  # future
        (self.reports / "notes.json").write_text("{}")  # not an archive name: ignored, not counted
        history = model.load_history(self.path, NOW)
        self.assertEqual((history["state"], len(history["reports"]), history["skipped"]), ("ok", 31, 3))
        html = page.render(history)
        self.assertEqual(banned_words(html), [])
        table = html.split("<summary>Technical details</summary>", 1)[1].split("</details>", 1)[0]
        rows = re.findall(r"<tbody>(.*)</tbody>", table)[0].split("</tr>")[:-1]
        self.assertEqual(len(rows), 30)
        newest_first = [make(i)["run_id"] for i in range(30, 0, -1)]  # newest first; the oldest is cut
        self.assertEqual(re.findall(r'/run\?id=(run_\w+)', table), newest_first)
        listed = runs_list(html)
        self.assertEqual(re.findall(r'/run\?id=(run_\w+)', listed), newest_first)
        self.assertNotIn("run_", visible_text(listed))  # the run id stays in the link
        self.assertIn("Older valid runs not listed: 1.", table)
        self.assertIn("Reports not shown: 3 (invalid", table)
        self.assertIn("<p>1 older update not listed. 3 reports could not be used and are not shown.</p>", html)
        fail = rows[0]  # the arrival run that failed: 2026-11-02 18:00Z finish, started 18:00-60s = 10:59 PST
        for fragment in ("<td>2026-11-02 09:59 PST</td><td>arrival</td><td>fail</td><td>1m 0s</td>", "sync: fail</span>",
                         "adoption: skipped</span>", "<br>".join(["sync " + STAGE_CODE] + ["%s UPSTREAM_FAILED" % n
                                                                                       for n in model.run_report.STAGE_ORDER[1:]])):
            self.assertIn(fragment, fail)
        self.assertIn('%s">Nov 2, 9:59 AM</a> · <strong>Failed at fetching mail and files.</strong><br>'
                      "<span>New mail arrived · took\u00a01\u00a0min</span></li>" % make(30)["run_id"], listed)
        self.assertIn('<section class="task"><h2>Last update: Nov 2, 9:59 AM</h2><p>Failed at fetching mail and '
                      'files.</p><a class="task-primary" href="/run?id=%s">See what happened</a></section>'
                      % make(30)["run_id"], html)
        self.assertEqual(html.count('class="task-primary"'), 1)
        warn = rows[30 - 5]
        self.assertIn("extract: warn</span>", warn)
        self.assertIn("extract EXTRACT_NOT_ACCEPTED</td>", warn)
        self.assertIn("<td>unknown</td><td>warn</td>", warn)  # legacy mode "scheduled" without a trigger is not guessed
        self.assertIn("<strong>Worked, with a warning in reading documents.</strong><br><span>took\u00a01\u00a0min</span>", listed)
        self.assertIn("<strong>Worked.</strong><br><span>took\u00a01\u00a0min</span></li>", listed)  # a clean run names no step
        self.assertNotIn(str(self.target), html)

    # AGE-3184 live census 12-15: every row repeated "Worked, with a warning in adding new records, checking records
    # portals and reading documents." Contract: a run that worked exactly like the run above it reads "Same as above.";
    # the newest row, a plain "Worked.", any failed run, and a run after a different result keep their own sentence.
    # Fails if a failure or a different warning is hidden behind "Same as above."
    def test_a_run_that_went_like_the_one_above_says_same_as_above(self):
        kinds = {10: "warn", 9: "warn", 8: "warn", 7: "fail", 6: "fail", 5: "warn", 4: "ok", 3: "ok", 2: "warn",
                 1: "other", 0: "ok"}
        for i, kind in kinds.items():
            data = make(i, "warn" if kind == "other" else kind)
            if kind == "other":  # a different warning: another step
                data["stages"][4].update(status="ok", error_code=None)
                data["stages"][6].update(status="warn", error_code="EXTRACT_NOT_ACCEPTED")
            self.put(data)
        html = page.render(model.load_history(self.path, NOW))
        listed = runs_list(html)
        warn, fail = "Worked, with a warning in reading documents.", "Failed at fetching mail and files."
        self.assertEqual(re.findall(r"<strong>([^<]*)</strong>", listed), [
            warn, page.SAME, page.SAME, fail, fail, warn, "Worked.", "Worked.", warn,
            "Worked, with a warning in updating lists and pages.", "Worked."])
        self.assertEqual(re.findall(r'/run\?id=(run_\w+)', listed), [make(i)["run_id"] for i in range(10, -1, -1)])
        self.assertIn("<h2>Last update: Nov 1, 1:59 PM</h2><p>%s</p>" % warn, html)  # the box says it in full
        # the two "Same as above." runs fold into one line; the lone second "Worked." keeps its own row
        self.assertEqual(html.count('<details class="same">'), 1)
        self.assertIn("<li>2 more updates went the same way, between Nov 1, 11:59\u00a0AM and Nov 1, 12:59\u00a0PM.", listed)
        self.assertEqual(banned_words(html), [])

    # AGE-3184 live census 12-15 06:45: 29 of the 30 listed runs read "Same as above." (one screen per update on a
    # phone). Contract: runs in a row that went like the one above fold into one open line with how many and when, and
    # each run (with its link) waits in a closed box; a failed run between them is never folded, ends the group and is
    # said in full. Believable bug: the fold swallows the failure, loses or reorders a run's link, or counts wrong.
    def test_runs_that_went_the_same_way_fold_into_one_line(self):
        for i in range(30):
            data = make(i, "fail" if i == 12 else "warn")
            if i == 20:
                data["mode"], data["trigger"] = "arrival", "arrival"  # why it started differs; how it went does not
            self.put(data)
        html = page.render(model.load_history(self.path, NOW))
        listed = runs_list(html)
        self.assertEqual(re.findall(r'/run\?id=(run_\w+)', listed), [make(i)["run_id"] for i in range(29, -1, -1)])
        open_part = re.sub(r'<details class="same">.*?</details>', "", listed)
        warn, fail = "Worked, with a warning in reading documents.", "Failed at fetching mail and files."
        self.assertEqual(re.findall(r"<strong>([^<]*)</strong>", open_part), [warn, fail, warn])
        self.assertEqual(re.findall(r"<li>(\d+) more updates went the same way", open_part), ["16", "11"])
        # each time keeps its AM/PM on the same line as the time (no-break space)
        self.assertIn("16 more updates went the same way, between Nov 1, 4:59\u00a0PM and Nov 2, 7:59\u00a0AM.", open_part)
        self.assertIn("11 more updates went the same way, between Nov 1, 3:59\u00a0AM and Nov 1, 1:59\u00a0PM.", open_part)
        self.assertEqual(open_part.count("/run?id="), 3)  # the folded runs are one tap away, not on the screen
        folded = re.findall(r'<details class="same"><summary>See each one</summary>(.*?)</details>', listed)
        self.assertEqual([f.count("<li>") for f in folded], [16, 11])
        self.assertIn("New mail arrived", folded[0])
        self.assertEqual(banned_words(html), [])
        self.assertNotIn("run_", visible_text(listed))

    # AGE-3184: the one-line summary. Fails if a failed run with no failed step reads as worked, a second failed step or
    # a warning beside a failure is dropped, or a duration over an hour reads in minutes only.
    def test_summary_names_every_failed_and_warned_step(self):
        run = make(2, "fail")
        self.assertEqual(page.summary(run), "Failed at fetching mail and files.")
        run["stages"][4].update(status="fail")
        run["stages"][6].update(status="warn")
        self.assertEqual(page.summary(run), "Failed at fetching mail and files and reading documents. "
                                            "Warning in updating lists and pages.")
        for stage in run["stages"]:
            stage["status"] = "ok"
        self.assertEqual(page.summary(run), "Failed.")  # the report's own verdict wins over clean steps
        self.assertEqual([page.took(s) for s in (0, 59.6, 90, 3600, 3900)], ["0\u00a0sec", "1\u00a0min", "2\u00a0min", "1\u00a0hr", "1\u00a0hr 5\u00a0min"])

    # Owner: location/status. Fails if "not configured", "unavailable" and "no runs" are ever confused.
    def test_runs_distinguishes_unconfigured_unavailable_and_empty(self):
        for path in (None, "", str(self.target / "other.json")):
            history = model.load_history(path, NOW)
            self.assertEqual(history["state"], "not_configured")
            self.assertIn("This console does not show the update history.", page.render(history))
            self.assertIn("Run history: not configured on this console", page.render(history))  # Technical details
            self.assertNotIn("No finished updates", page.render(history))
        empty = page.render(model.load_history(self.path, NOW))
        self.assertIn("<p>No finished updates yet.</p>", empty)
        self.assertNotIn("<table", empty)
        self.assertNotIn('class="task-primary"', empty)
        self.put(make(1), name="run_20261101T000000Z_deadbeef.json")  # only a rejected file: not "empty"
        rejected = page.render(model.load_history(self.path, NOW))
        self.assertNotIn("No finished updates", rejected)
        self.assertIn("1 report could not be used and is not shown.", rejected)
        elsewhere = self.reports.parent / "elsewhere"
        self.reports.rename(elsewhere)
        for code, setup in (("reports_missing", lambda: None), ("reports_unreadable", lambda: self.reports.symlink_to(elsewhere))):
            setup()
            history = model.load_history(self.path, NOW)
            self.assertEqual((history["state"], history["code"]), ("unavailable", code))
            self.assertIn("Run history: unavailable (%s)" % code, page.render(history))
            self.assertNotIn("unavailable (%s)" % code, visible_text(page.render(history)))
            self.assertIn("The update history could not be read. This does not mean nothing ran.", page.render(history))
            self.assertNotIn("No finished updates", page.render(history))

        self.reports.unlink()
        self.reports.mkdir()
        with mock.patch.object(os, "scandir", side_effect=PermissionError):
            self.assertEqual(model.load_history(self.path, NOW)["code"], "reports_unreadable")
        for i in range(3):
            self.put(make(i))
        with mock.patch.object(model, "FILE_LIMIT", 2):
            history = model.load_history(self.path, NOW)
        self.assertEqual((history["state"], history["code"], history["reports"]), ("unavailable", "history_limit", []))
        self.assertNotIn("<tr>", page.render(history))


    # Owner: the never-follow-a-symlinked-archive boundary under a race. Fails if the directory is checked by pathname
    # and then opened, listed or read by pathname again: swapping the directory for a symlink to an outside archive
    # after the check, after the listing, or between files then shows the outside reports instead of the configured ones.
    def test_directory_swapped_for_symlink_after_open_never_redirects_reads(self):
        inside = [make(1), make(2)]
        for data in inside:
            self.put(data)
        outside = self.target / "outside"
        outside.mkdir()
        evil = make(9)
        (outside / (evil["run_id"] + ".json")).write_text(json.dumps(evil))
        moved = self.target / "moved"
        real_open, real_names, real_usable = model._open_dir, model._names, model._usable
        calls = []

        def swap():
            if not moved.exists():
                self.reports.rename(moved)
                self.reports.symlink_to(outside)

        def after_open(directory):
            fd = real_open(directory)
            swap()  # between the check and the scan
            return fd

        def after_scan(dir_fd):
            names = real_names(dir_fd)
            swap()  # between the scan and the reads
            return names

        def after_first_read(dir_fd, name, now, schema):
            calls.append(name)
            result = real_usable(dir_fd, name, now, schema)
            swap()  # between two reads
            return result

        for hook, attr in ((after_open, "_open_dir"), (after_scan, "_names"), (after_first_read, "_usable")):
            with self.subTest(attr):
                if moved.exists():  # restore the configured archive for the next race point
                    self.reports.unlink()
                    moved.rename(self.reports)
                with mock.patch.object(model, attr, hook):
                    history = model.load_history(self.path, NOW)
                self.assertEqual(history["state"], "ok")
                self.assertEqual(sorted(r["run_id"] for r in history["reports"]), sorted(d["run_id"] for d in inside))
                self.assertNotIn(evil["run_id"], [r["run_id"] for r in history["reports"]])


def fetch(server, path):
    connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=10)
    try:
        connection.request("GET", path)
        response = connection.getresponse()
        return response.status, response.read().decode()
    finally:
        connection.close()


class RunHistoryPages(Panel):
    # Owner: both console modes share one reader. Fails if the export (pinned) and live panels render different rows,
    # the page is not registered in More, or it answers a query string.
    def test_export_and_live_modes_render_the_same_rows(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        reports = Path(tmp.name) / "t" / "reports"
        reports.mkdir(parents=True)
        for i, kind in enumerate(("ok", "warn", "fail")):
            data = make(i, kind)
            (reports / (data["run_id"] + ".json")).write_text(json.dumps(data))
        (reports / "run_20261101T000000Z_deadbeef.json").write_text("[]")
        report = str(reports.parent / "run-report.json")
        live = ap.build_server(str(self.live), "run_1", actor="operator", system=False, run_report_path=report)
        thread = threading.Thread(target=live.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(lambda: (live.shutdown(), live.server_close(), thread.join()))
        self.make_export()
        self.up(run_report_path=report)
        pages = []
        for server in (live, self.server):
            status, html = fetch(server, "/runs")
            self.assertEqual(status, 200)
            self.assertEqual(fetch(server, "/runs?x=1")[0], 404)
            self.assertIn('<a href="/runs" aria-current="page">Run history</a>', html)
            pages.append(re.findall(r"<table.*?</table>|Reports not shown: \d+", html, re.S))
        self.assertEqual(pages[0][0].count("<tr>"), 4)  # header row + 3 valid rows
        self.assertEqual(pages[0], pages[1])
        self.assertIn("Reports not shown: 1", pages[0])
        unconfigured = serve_export(self.live, RUN, actor="operator", system=False)
        thread = threading.Thread(target=unconfigured.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(lambda: (unconfigured.shutdown(), unconfigured.server_close(), thread.join()))
        self.assertIn("Run history: not configured on this console", fetch(unconfigured, "/runs")[1])
