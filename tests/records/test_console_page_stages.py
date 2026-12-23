"""GET /stages through the actual console registry, using only synthetic archives."""
import json
import re
import threading
from pathlib import Path
from unittest import mock

from campaign_tool.records import console_pages, console_runs_model, golive_stages
from tests.records.export_console import serve_export
from tests.records.test_admin_panel import AS_OF, RUN, Base, Http
from tests.records.test_console_copy import banned_words, visible_text
from tests.records.test_golive_stages import APPROVAL, CLOCK, FIXTURE


class StagePage(Base):
    def setUp(self):
        super().setUp()
        self.archive = Path(self.tmp.name) / "target" / "reports"
        self.archive.mkdir(parents=True)
        self.outputs.mkdir(parents=True)
        self.server = server = serve_export(self.project, RUN, actor="operator", as_of=AS_OF, system=False,
                                            run_report_path=str(self.archive.parent / "run-report.json"))
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        self.addCleanup(lambda: (server.shutdown(), thread.join()))
        self.http = Http(server.server_port)

    def archive_report(self, hour, warning=None, *, mode="scheduled", stub=False):
        report = json.loads(FIXTURE.read_text(encoding="utf-8"))
        run_id = f"run_20260101T{hour:02}0000Z_0a1b2c3d"
        report.update(run_id=run_id, mode=mode, started_at=f"2026-01-01T{hour:02}:00:00Z",
                      finished_at=f"2026-01-01T{hour:02}:07:30Z")
        if stub:
            report["needs_g"].append(dict(code="STUB_STAGE_BACKEND", stage="sync", severity="info", count=1))
        if warning:
            next(stage for stage in report["stages"] if stage["name"] == "outputs").update(
                status="warn", error_code=warning)
        self.write(self.archive / f"{run_id}.json", report)
        return run_id

    def get(self, path="/stages"):
        status, _, html = self.http.send("GET", path)
        self.assertEqual(status, 200)
        return html

    def row(self, html, stage):
        rows = re.findall(rf"<tr><td>{stage}</td>.*?</tr>", html)
        self.assertEqual(len(rows), 1, stage)
        return rows[0]

    def assert_ledger_signpost(self, html, before):
        # A nav link alone does not explain the difference to someone opening an old bookmark.
        main = html.split("<main ", 1)[1].split("</main>", 1)[0]
        links = re.findall(r'<a href="/golive">([^<]+)</a>', main)
        self.assertEqual(links, ["All go-live progress", "Go-live ledger"])  # the plain link, then the old one
        self.assertIn("Archived run-report proof only.", main)
        self.assertIn("pipeline live count", main)
        self.assertLess(main.index('href="/golive"'), main.index(before))

    def test_registered_get_renders_ordered_evidence_only(self):
        # Protect navigation, deterministic table projection and the write-method boundary, not the proof rules.
        proof = self.archive_report(6)
        html = self.get()
        self.assertNotIn(("Go-live stages", "/stages"), console_pages.nav_links())
        self.assertIn('<title>Go-live stages</title>', html)
        self.assertEqual(re.findall(r"<tr><td>([^<]+)</td>", html), list(golive_stages.STAGES))
        self.assertIn(f'<a href="/run?id={proof}">{proof}</a>', self.row(html, "2"))
        self.assertIn("<td>external: not provable from run reports</td>", self.row(html, "A1"))
        self.assertNotIn("/run?id=", self.row(html, "A1"))
        self.assertIn("Read-only. Proven means the run report metadata qualifies; "
                      "it is machine-valid evidence, not semantic acceptance. "
                      "External stages are not provable from run reports.", html)
        self.assertEqual(self.get(), html)
        before = self.server.kept()
        self.assertEqual(self.http.post("/stages", {})[0], 404)
        self.assertEqual(self.server.kept(), before)
        self.assertEqual(self.http.send("PUT", "/stages")[0], 405)
        self.assert_ledger_signpost(html, "Warning codes from all eligible runs.")

    def test_since_narrows_warning_cells_without_losing_proof(self):
        # Catch an ignored cutoff, a cutoff applied to all evidence, or a 400 for an unknown run.
        proof = self.archive_report(6)
        cutoff = self.archive_report(7, APPROVAL)
        self.archive_report(8, CLOCK)
        self.assertIn(f"<td>{APPROVAL}</td><td>{CLOCK}</td>", self.row(self.get(), "14"))
        row = self.row(self.get(f"/stages?since={cutoff}"), "14")
        self.assertIn(f"/run?id={proof}", row)
        self.assertIn(f"<td>2</td><td>{CLOCK}</td><td>{CLOCK}</td>", row)
        html = self.get("/stages?since=%3Cscript%3E")
        self.assertIn('<p role="status">unknown run</p>', html)
        self.assertNotIn("<table", html)
        self.assertNotIn("<script>", html)

    def test_unavailable_archive_matches_runs(self):
        # Missing/non-directory/over-limit must be diagnoses, never a plausible empty proof table.
        for code, setup in (("reports_missing", self.archive.rmdir),
                            ("reports_unreadable", self.archive.touch)):
            setup()
            self.assert_unavailable(code)
        self.archive.unlink()
        self.archive.mkdir()
        self.archive_report(6)
        self.archive_report(7)
        with mock.patch.object(console_runs_model, "FILE_LIMIT", 1):
            self.assert_unavailable("history_limit")

    def assert_unavailable(self, code):
        expected = re.findall(rf"Run history: unavailable \({code}\)[^<]+", self.get("/runs"))
        self.assertEqual(len(expected), 1, code)
        html = self.get()
        self.assertIn(expected[0], html)
        self.assertNotIn("<table", html)
        self.assertNotIn(str(self.archive), html)
        self.assert_ledger_signpost(html, expected[0])

    def test_invalid_report_is_named_without_raw_details(self):
        # A bad sibling must not be skipped or leak JSON payload, traceback or absolute path.
        self.archive_report(6)
        self.write(self.archive / "bad<script>.json", '{"body": "SYNTHETIC-HIDDEN"}')
        html = self.get()
        self.assertIn("golive_stages: &#x27;bad&lt;script&gt;.json&#x27;: invalid report", html)
        for text in ("<script>", "<table", "Traceback", "SYNTHETIC-HIDDEN", str(self.archive)):
            self.assertNotIn(text, html)

    def test_strict_loader_reads_the_archive_that_was_checked(self):
        # Reopening the named directory after the limit check could read a replacement archive instead.
        proof = self.archive_report(6)
        load = golive_stages.load_reports

        def replace_then_load(directory):
            self.archive.rename(self.archive.with_name("previous"))
            self.archive.mkdir()
            self.archive_report(7)
            return load(directory)

        with mock.patch.object(golive_stages, "load_reports", side_effect=replace_then_load):
            self.assertIn(f"/run?id={proof}", self.row(self.get(), "2"))

    def test_dynamic_cells_escape_visible_text_and_quote_link(self):
        # The real v1 schema rejects this ID; exercise the renderer's defense if a later reader allows it.
        hostile = "fixture/<script>&id"
        rows = [{"stage": "2", "name": "Name <script>", "state": "proven", "last_proven_run": hostile,
                 "runs_since_last_proof": 0, "basis": "Basis <script>"}]
        with mock.patch.object(golive_stages, "summarize", return_value={"stages": rows}):
            html = self.get()
        self.assertIn('href="/run?id=fixture%2F%3Cscript%3E%26id">fixture/&lt;script&gt;&amp;id</a>', html)
        self.assertIn("Name &lt;script&gt;", html)
        self.assertIn("Basis &lt;script&gt;", html)
        self.assertIn("<td>0</td>", html)
        self.assertNotIn("<script>", html)

    def test_plain_words_first(self):
        # AGE-3184: G reads how many steps passed their check in the last real update, when that update was, and,
        # for each other step, why not in one sentence, with one button to that list. Fails if a stage number, proof
        # state, run id or warning code shows outside Technical details, if a step that updates cannot check counts as
        # not passed, if a passed check reads as proof that results are right, or if an unreadable archive or an
        # unknown update reads as proof.
        from campaign_tool.records import console_page_stages as page

        self.archive_report(6)
        self.archive_report(7, APPROVAL)
        html = self.get()
        shown = visible_text(html)
        self.assertEqual(banned_words(html), [])
        self.assertEqual(html.count('class="task-primary"'), 1)
        # 07:07:30Z is Dec 31 at 11:07 PM in Pacific time.
        self.assertRegex(shown, r"Go-live stages Which records steps passed their check in the last real update\. This "
                                r"page only shows checks; it starts nothing\. (\d+) of (\d+) passed In the last real "
                                r"update, on Dec 31 at 11:07 PM, \1 of \2 steps passed their check\. Passing means the "
                                r"update reported no problem, not that anyone checked the results\. The team looks at "
                                r"the rest\. See which did not pass Did not pass ")
        self.assertIn("Reply drafts for your approval Last passed 1 real update ago. Follow-up drafts when an agency is "
                      "late An earlier problem in the same update hid it.", shown)
        self.assertNotIn("did not pass its check", shown)
        for code in (APPROVAL, "masked", "external", "run_2026", "Stage evidence"):
            self.assertNotIn(code, shown)
        self.assertIn("Checked outside updates", shown)
        rows = [dict(stage="2", state="proven"), dict(stage="A1", state=golive_stages.EXTERNAL),
                dict(stage="14", state="not proven", last_proven_run="r", runs_since_last_proof=2)]
        plain = page._plain(rows, None)
        self.assertIn("<h2>1 of 2 passed</h2>", plain)
        self.assertIn("<strong>Follow-up drafts when an agency is late</strong><span>Last passed 2 real updates "
                      "ago.</span>", plain)
        self.assertIn("<h2>All passed</h2><p>In the last real update, on Jan 2 at 9:05 AM, every step that can be "
                      "checked passed. Passing means the update reported no problem, not that anyone checked the "
                      "results.</p></section>", page._plain(rows[:2], None, "Jan 2 at 9:05 AM"))
        self.assertNotIn('class="task-primary"', page._plain(rows[:2], None))
        self.assertIn("<h2>No real update yet</h2>", page._plain([dict(stage="2", state="not reported")], None))
        for path, box in (("/stages?since=nope", "<h2>Update not found</h2>"),):
            self.assertIn(box, self.get(path))
        self.archive.rename(self.archive.with_name("moved"))
        missing = self.get()
        self.assertIn("<h2>We cannot tell</h2><p>We could not read the updates. This does not mean that nothing "
                      "works.</p></section>", missing)
        self.assertNotIn('class="task-primary"', missing)

    def test_plain_words_name_the_last_real_update_not_a_newer_test(self):
        # AGE-3184 review: test and stub runs never count, so the page reads every step from the last real update.
        # Fails if the box names a newer test or stub run's time for those results, or if only test runs read as a
        # real update with results. An older test run (05:07Z, Dec 31 at 9:07 PM) comes first: order does not matter.
        self.archive_report(5, mode="test")
        self.archive_report(6)
        self.archive_report(7, APPROVAL)
        self.archive_report(8, mode="test")
        self.archive_report(9, stub=True)
        shown = visible_text(self.get())
        self.assertIn("In the last real update, on Dec 31 at 11:07 PM,", shown)
        for later in ("9:07 PM", "12:07 AM", "1:07 AM"):  # the test runs (05:07Z, 08:07Z) and the stub run (09:07Z)
            self.assertNotIn(later, shown)
        self.assertIn("Passing means the update reported no problem, not that anyone checked the results.", shown)
        for name in [path.name for path in self.archive.iterdir()]:
            if not name.startswith(("run_20260101T05", "run_20260101T08", "run_20260101T09")):
                (self.archive / name).unlink()
        shown = visible_text(self.get())
        self.assertIn("No real update yet Only test runs are recorded, so no step has passed its check.", shown)
        self.assertNotIn("passed their check", shown.split("Which records steps", 1)[1].split("it starts nothing", 1)[1])

    def test_did_not_pass_list_does_not_repeat_its_heading(self):
        # AGE-3184: under the 'Did not pass' heading, a step that failed its check in the last real update says when it
        # last passed, or that no real update has passed it, not 'It did not pass its check' again. Other reasons
        # keep their own words and still say when the step last passed. Fails if the heading's words come back, if a
        # never-passed step reads as passed once, or if one real update reads as plural.
        from campaign_tool.records import console_page_stages as page

        rows = [dict(stage="2", state="proven"),
                dict(stage="14", state="not proven"),
                dict(stage="2", state="not proven", last_proven_run="r", runs_since_last_proof=1),
                dict(stage="14", state="masked", last_proven_run="r", runs_since_last_proof=3)]
        listed = page._plain(rows, None).split('<section id="unproven">', 1)[1]
        self.assertEqual(re.findall(r"<span>(.*?)</span>", listed),
                         ["It has not passed in any real update yet.", "Last passed 1 real update ago.",
                          "An earlier problem in the same update hid it. Last passed 3 real updates ago."])
        self.assertNotIn("did not pass", listed.split("</h2>", 1)[1])
        # Reversed order: same words per step, the never-passed step does not borrow a neighbour's last pass.
        flipped = page._plain(rows[::-1], None).split('<section id="unproven">', 1)[1]
        self.assertEqual(re.findall(r"<span>(.*?)</span>", flipped),
                         ["An earlier problem in the same update hid it. Last passed 3 real updates ago.",
                          "Last passed 1 real update ago.", "It has not passed in any real update yet."])
        self.assertIn("<h2>1 of 4 passed</h2>", page._plain(rows[::-1], None))
