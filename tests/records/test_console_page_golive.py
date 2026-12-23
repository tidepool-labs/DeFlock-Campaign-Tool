"""Numbered /golive checks through the real console, using synthetic inputs."""
import threading
from pathlib import Path
from unittest import mock
from xml.etree import ElementTree

from campaign_tool.records import console_page_golive, console_runs_model
from campaign_tool.records import golive_catalog, golive_evidence, golive_ledger, golive_stages
from tests.records.export_console import serve_export
from tests.records.test_admin_panel import AS_OF, RUN, Base, Http
from tests.records.test_console_copy import banned_words, visible_text
from tests.records.test_golive_ledger import LATER, NOW, STAMP, record, report, set_stage


class GoLivePageTests(Base):
    def setUp(self):
        super().setUp()
        self.target = Path(self.tmp.name).resolve() / "synthetic-target"
        self.reports = self.target / "reports"
        self.evidence = self.target / "golive-evidence"
        self.reports.mkdir(parents=True)
        self.evidence.mkdir()
        self.outputs.mkdir(parents=True)
        self.http = self.start(self.target / "run-report.json")
        clock = mock.patch.object(console_page_golive, "datetime", now=mock.Mock(return_value=NOW))
        clock.start()
        self.addCleanup(clock.stop)

    def start(self, report_path):
        self.server = server = serve_export(self.project, RUN, actor="operator", as_of=AS_OF, system=False,
                                            run_report_path=report_path)
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        self.addCleanup(lambda: (server.shutdown(), thread.join()))
        return Http(server.server_port)

    def get(self, path="/golive", client=None):
        status, _, html = (client or self.http).send("GET", path)
        self.assertEqual(status, 200)
        return html

    @staticmethod
    def main(html):
        return ElementTree.fromstring(html[html.index('<main '):html.index('</main>') + len('</main>')])

    @classmethod
    def tech(cls, html):
        """The old ledger page, kept whole under Technical details (AGE-3184)."""
        (tech,) = cls.main(html).findall("./details[@class='tech']")
        return tech

    def test_c1_ledger_projection(self):
        """C1: Registry GET projects every ledger cell and counts only pipeline LIVE rows."""
        # Catch a report-only view, dropped evidence details, or incorrect splitting/counting.
        archive = report()
        set_stage(archive, "sync")
        self.write(self.reports / (archive["run_id"] + ".json"), archive)
        for data in (
            record("1", "live"), record("A1", "live"), record("3", "rehearsal"), record("3", "gate"),
            record("4", "gate", "fail"), record("5", "rehearsal"), record("6", "live", "fail"),
            record("15", "rehearsal", stamp="2026-01-01T00:00:00Z"),
            record("16", "gate", engine="b" * 40),
        ):
            stamp = str(data["recorded_at"]).replace("-", "").replace(":", "")
            path = self.evidence / f"{stamp}-{data['stage']}-{data['kind']}-cccccccc.json"
            path.touch(mode=0o600)
            self.write(path, data)

        rows = golive_ledger.build(golive_stages.load_reports(self.reports, now=NOW),
                                   golive_evidence.load(self.evidence), NOW)
        self.assertEqual({row["state"] for row in rows}, {"LIVE", "BUILT", "REHEARSED", "GATED", "BLOCKED"})
        self.assertEqual({row["live"]["status"] for row in rows}, {"report", "evidence", "missing"})
        html = self.get("/golive?view=fixture")
        self.assertIn('<h1>Go-live</h1>', html)
        main = self.tech(html)
        self.assertEqual(main.findtext("./p[@role='status']"), "2 of 22 pipeline stages live")
        # Only stage 1 is LIVE with no remaining step; sync has no rehearsal.
        self.assertIn("1 pipeline stage machine-proven", html)
        self.assertEqual([heading.text for heading in main.findall("h2")], ["Pipeline stages", "Console stages"])
        tables = main.findall("./div/table")
        self.assertEqual(len(tables), 2)
        for pipeline, table in zip((True, False), tables):
            headings = ["Stage", "Name", "Rehearsed", "Gate", "Live", "State", "Next"]
            self.assertEqual([cell.text for cell in table.findall("./thead/tr/th[@role='columnheader']")], headings)
            self.assertEqual([caption.get("id") for caption in table.findall("caption")],
                             [table.attrib["aria-labelledby"]])
            expected = []
            for row in rows:
                if row["pipeline"] != pipeline:
                    continue
                stage = row["stage"]
                next_step = "—" if row["next"] is None else f"{row['next']} ({golive_catalog.STAGES[stage].owner})"
                evidence = [" ".join(filter(None, (column.get("status"), column.get("run_id"),
                                                   column.get("recorded_at"), column.get("reason"))))
                            for column in (row["rehearsed"], row["gate"], row["live"])]
                expected.append([stage, row["label"], *evidence, row["state"], next_step])
            self.assertEqual([[cell.text for cell in row] for row in table.findall("./tbody/tr")], expected)
            # A phone row must not lose its field names when the header is visually clipped.
            for row in table.findall("./tbody/tr"):
                self.assertEqual(row.attrib.get("role"), "row")
                self.assertEqual([cell.get("data-label") for cell in row.findall("td[@role='cell']")],
                                 [None, None, *headings[2:]])

    def assert_diagnostic(self, expected, client=None):
        html = self.get(client=client)
        main = self.tech(html)
        self.assertEqual([(node.tag, node.attrib, node.text) for node in main.findall("./*[@role='status']")],
                         [("p", {"class": "diag", "role": "status"}, expected)])
        # In plain words an unreadable source never reads as "nothing runs for real" and has no button.
        shown = visible_text(html)
        self.assertIn("Progress is not recorded on this console." if "not configured" in expected else
                      "We could not read the progress. This does not mean that nothing runs for real.", shown)
        self.assertNotIn('class="task-primary"', html)
        self.assertEqual(banned_words(html), [])
        self.assertNotIn("<table", html)
        for private in (str(self.target), "synthetic-target", "Traceback", "SECRET_PAYLOAD", "<script>"):
            self.assertNotIn(private, html)

    def test_c2_unconfigured(self):
        """C2: An unconfigured target does not masquerade as empty evidence."""
        self.assert_diagnostic("Go-live evidence is not configured on this console.", self.start(None))

    def test_c2_report_archive_unavailable(self):
        """C2: Report archive and inventory failures use fixed copy, without paths."""
        self.write(self.reports / "not-canonical.json", {})
        with mock.patch.object(console_runs_model, "FILE_LIMIT", 0):
            self.assert_diagnostic("Go-live reports unavailable.")
        self.reports.rename(self.target / "moved-reports")
        self.assert_diagnostic("Go-live reports unavailable.")
        self.reports.touch()
        self.assert_diagnostic("Go-live reports unavailable.")

    def test_c2_report_file_diagnostics(self):
        """C2: Invalid, unreadable and duplicate reports show only the escaped basename."""
        bad = self.reports / "z<script>.json"
        bad.symlink_to("SECRET_PAYLOAD")
        self.assert_diagnostic("Go-live reports unavailable (z<script>.json).")
        bad.rename(self.reports / "not-a-report")
        self.write(bad, {"body": "SECRET_PAYLOAD"})
        self.assert_diagnostic("Go-live reports unavailable (z<script>.json).")
        archive = report()
        self.write(self.reports / "a.json", archive)
        self.write(bad, archive)
        self.assert_diagnostic("Go-live reports unavailable (z<script>.json).")

    def test_c2_evidence_directory_unavailable(self):
        """C2: A missing or unusable evidence directory never becomes an all-missing ledger."""
        self.evidence.rename(self.target / "moved-evidence")
        self.assert_diagnostic("Go-live evidence unavailable.")
        self.evidence.touch()
        self.assert_diagnostic("Go-live evidence unavailable.")

    def test_c2_evidence_file_diagnostics(self):
        """C2: Evidence loader details never become markup or leak extra data."""
        self.write(self.evidence / "bad<script>.json", {"body": "SECRET_PAYLOAD"})
        self.assert_diagnostic("Go-live evidence unavailable (bad<script>.json).")
        # The file label now includes a repr-escaped control character, not a safe basename.
        (self.evidence / "bad<script>.json").rename(self.evidence / "bad\nname.json")
        self.assert_diagnostic("Go-live evidence unavailable.")

    def test_c2_unreadable_evidence_file(self):
        """C2: An I/O failure after evidence discovery stays a basename-only diagnostic."""
        name = "20260102T000000Z-1-live-cccccccc.json"
        (self.evidence / name).touch(mode=0o600)
        with mock.patch.object(golive_evidence, "_read_at", side_effect=PermissionError("SECRET_PAYLOAD")):
            self.assert_diagnostic(f"Go-live evidence unavailable ({name}).")

    def test_c3_get_only_and_scroll_regions(self):
        """C3: GET attaches its phone layout and does not write; mutating methods cannot dispatch."""
        def snapshot():
            return {p.relative_to(self.target): (p.stat().st_mtime_ns, None if p.is_dir() else p.read_bytes())
                    for p in (self.target, *self.target.rglob("*"))}

        (self.evidence / "untouched.txt").write_text("synthetic marker", encoding="utf-8")
        before = snapshot(), self.server.kept()
        html = self.get()
        self.assertIn('name="viewport" content="width=device-width, initial-scale=1"', html)
        self.assertIn('<style id="page-style">' + console_page_golive._STYLE + '</style>', html)
        main = self.tech(html)
        self.assertEqual(main.findtext("./p[@role='status']"), "0 of 22 pipeline stages live")
        regions = main.findall("./div[@role='region']")
        self.assertEqual([region.attrib for region in regions], [
            {"class": "scroll", "role": "region", "tabindex": "0", "aria-label": title}
            for title in ("Pipeline stages", "Console stages")
        ])
        self.assertEqual([len(region.findall("table[@class='golive-table'][@role='table']")) for region in regions],
                         [1, 1])
        self.assertEqual(self.main(html).findall(".//form"), [])
        self.assertEqual(self.http.post("/golive", {})[0], 404)
        self.assertEqual(self.http.send("PUT", "/golive")[0], 405)
        self.assertEqual(self.http.send("GET", "/golive/")[0], 404)
        unrelated = mock.Mock(path="/golive/")
        self.assertIs(console_page_golive.serve(unrelated), False)
        self.assertEqual(unrelated.mock_calls, [])
        self.assertEqual((snapshot(), self.server.kept()), before)

    def test_c4_plain_words_first(self):
        """C4 (AGE-3184): G reads how many records steps run for real and what waits for him, in words, with one
        button; stage numbers, states, run ids and evidence columns stay under Technical details. Fails if a code or
        state shows outside Technical details, a blocked step is listed after one that is not, a step owned by the
        team reads as waiting for G, or a finished ledger still shows a button."""
        for data in (record("1", "live"), record("A1", "live"), record("4", "gate", "fail"), record("3", "rehearsal")):
            stamp = str(data["recorded_at"]).replace("-", "").replace(":", "")
            path = self.evidence / f"{stamp}-{data['stage']}-{data['kind']}-cccccccc.json"
            path.touch(mode=0o600)
            self.write(path, data)
        html = self.get()
        self.assertIn('<section class="task"><h2>Needs you</h2><p>1 of 22 records steps run for real. 1 step waits for '
                      'you: console sign-in.</p><a class="task-primary" href="#left">See what is left</a></section>', html)
        self.assertEqual(html.count('class="task-primary"'), 1)
        self.assertEqual(html.count('id="left"'), 1)
        shown = visible_text(html)
        self.assertIn("What is left Downloading from agency portals Blocked: a practice run or check failed. Who: the "
                      "team. Reading incoming email Next: a practice run. Who: the system.", shown)
        self.assertIn("Running for real · 2 Sending requests This console", shown)
        self.assertEqual(banned_words(html), [])
        before_tech = html.split('<details class="tech">', 1)[0]
        for code in ("BLOCKED", "LIVE", "REHEARSED", "machine-proven", "(operator)", "Stage"):
            self.assertNotIn(code, before_tech.split("<main", 1)[1])
        rows = [dict(stage="1", label="Send", pipeline=True, state="LIVE", next=None),
                dict(stage="A1", label="Console", pipeline=False, state="LIVE", next=None)]
        self.assertIn("<h2>All done</h2><p>Every step runs for real.</p></section>", console_page_golive._plain(rows))
        rows.append(dict(stage="2", label="Mail", pipeline=True, state="BUILT", next="live"))
        team = console_page_golive._plain(rows)
        self.assertIn("<h2>Nothing needs you</h2><p>1 of 2 records steps run for real. The team and the system handle "
                      "the rest.</p></section>", team)
        self.assertNotIn('class="task-primary"', team)
        # AGE-3184 census 12-17: with agency email not checked, the box said "check the inbox and timeline" and
        # "Check the timeline". Same box, plain words, same link.
        for state in ("warn", "stop"):
            mail = console_page_golive._plain(rows, mail=dict(check="agency_mail", state=state))
            self.assertIn("<h2>Check incoming mail</h2><p>1 of 2 records steps run for real. The team needs to check "
                          'that agency email reaches What happened.</p><a class="task-primary" href="/timeline">Open '
                          "What happened</a>", mail)
            self.assertNotIn("timeline<", mail)
            self.assertNotIn("inbox", mail)
        self.assertIn("Nothing needs you", console_page_golive._plain(rows, mail=dict(check="agency_mail", state="ok")))

    def test_c5_live_step_with_open_check_still_needs_you(self):
        """C5 (AGE-3184 review): the ledger lets live proof stand ahead of a missing or failed practice run or check,
        so a step can run for real and still need its check. Fails if the page hides that open part under "Running
        for real" and says nothing needs G, or lists a failed check after a step that has not failed."""
        def add(data, stamp=STAMP):
            path = self.evidence / f"{stamp.replace('-', '').replace(':', '')}-{data['stage']}-{data['kind']}-cccccccc.json"
            path.touch(mode=0o600)
            self.write(path, data)

        add(record("A4", "live"))
        add(record("A4", "rehearsal"))
        html = self.get()
        self.assertIn('<section class="task"><h2>Needs you</h2><p>0 of 22 records steps run for real. 2 steps wait for '
                      'you: sending requests, console sign-in.</p><a class="task-primary" href="#left">See what is left</a></section>', html)
        shown = visible_text(html)
        self.assertIn("Console sign-in Runs for real, but its check is still to do. Who: you.", shown)
        self.assertIn("Running for real · 1 Console sign-in", shown)
        self.assertEqual(banned_words(html), [])

        add(record("A4", "gate", "fail", stamp=LATER), LATER)
        shown = visible_text(self.get())
        self.assertIn("What is left Console sign-in Runs for real, but its check failed. Who: you. Sending requests "
                      "Next: its first real run. Who: you.", shown)
        rows = [dict(stage="A4", label="Access", pipeline=False, state="LIVE", next="gate",
                     rehearsed=dict(status="pass"), gate=dict(status="missing"))]
        self.assertNotIn("Nothing needs you", console_page_golive._plain(rows))
        self.assertNotIn("All done", console_page_golive._plain(rows))
        # The same for a practice run, owned by the team: listed, but G is not asked for it.
        rows = [dict(stage="2", label="Mail", pipeline=True, state="LIVE", next="rehearsal",
                     rehearsed=dict(status="missing"), gate=dict(status="not needed"))]
        team = console_page_golive._plain(rows)
        self.assertIn("<h2>Nothing needs you</h2><p>1 of 1 records steps run for real.", team)
        self.assertIn("<strong>Reading incoming email</strong><span>Runs for real, but its practice run is still to do. "
                      "Who: the system.</span>", team)

    def test_step_waiting_for_its_check_says_which_check(self):
        """AGE-3184 live census 12-17: /golive listed "Console sign-in Next: its check. Who: you." without saying
        which check. Fails if a step whose next part is its check reads "its check" again, or if /golive and Home's
        "Not working yet" list word that next part differently. A step that runs for real keeps its own words."""
        from campaign_tool.records import console_not_working

        rows = [dict(stage="A4", label="Access", pipeline=False, state="REHEARSED", next="gate",
                     rehearsed=dict(status="pass"), gate=dict(status="missing")),
                dict(stage="2", label="Mail", pipeline=True, state="LIVE", next="gate",
                     rehearsed=dict(status="pass"), gate=dict(status="missing"))]
        for order in (rows, rows[::-1]):
            html = console_page_golive._plain(order)
            self.assertIn("<strong>Console sign-in</strong><span>Next: a check before it goes live. Who: you.</span>",
                          html)
            self.assertIn("<strong>Reading incoming email</strong><span>Runs for real, but its check is still to do.",
                          html)
            self.assertNotIn("Next: its check", html)
        self.assertEqual(console_page_golive.NEXT["gate"], console_not_working.REASONS["gate"])
        self.assertEqual(console_not_working.reason(dict(state="REHEARSED", next="gate", live={})),
                         "Next: a check before it goes live.")
