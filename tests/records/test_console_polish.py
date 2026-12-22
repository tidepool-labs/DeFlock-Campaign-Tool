"""DFGL-14: plain wording, refused review forms that keep the typed text, landmarks, 404s and small console fixes."""
import io
import json
import re
from contextlib import redirect_stderr
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import mock

from campaign_tool.records import approval_queue as aq, console_calendar as cc, console_layout as layout
from campaign_tool.records import console_pages
from tests.records import test_console_snapshot as snapshots
from tests.records.test_admin_panel import Http, ServerCase, journal, tree_state
from tests.records.test_console_layout import TASK_SHELL
from tests.records.test_pipeline_health import report_for

TYPED = '<b>typed</b> & "quoted"'


class RefusedReviewFormTests(ServerCase):
    on_project = "test"

    def post(self, action, **fields):
        base = {"csrf_token": self.tok, "id": self.draft_row["id"], "return": "review"}
        base.update(fields)
        if base["csrf_token"] is None:
            del base["csrf_token"]
        return self.http.post("/approvals/" + action, base)

    def refused(self, response, message, kept=None):
        status, headers, page = response
        self.assertEqual(status, 400)
        self.assertEqual(headers["cache-control"], "no-store")
        self.assertIn(message, page)
        self.assertIn('role="alert"', page)
        self.assertEqual(page.count("<main"), 1)
        self.assertIn("<form", page)  # the review page again, not a bare error
        if kept:
            self.assertIn(kept, page)
        self.assertNotIn("<b>typed</b>", page)  # echoed escaped only

    def tree(self):
        return {k: v for k, v in tree_state(self.project).items() if not k.endswith(("-shm", "-wal"))}

    def assert_untouched(self, before_tree, before_journal):
        self.assertEqual(self.tree(), before_tree)
        self.assertEqual(journal(self.project), before_journal)
        self.assertEqual(self.row()["status"], "pending")

    def test_empty_and_whitespace_reason_keep_typed_text_and_change_nothing(self):
        tree, log = self.tree(), journal(self.project)
        self.refused(self.post("reject", reason=""), "Say why you are turning it down")
        self.refused(self.post("reject", reason="   \r\n "), "Say why you are turning it down")
        self.assert_untouched(tree, log)

    def test_empty_edit_body_is_refused_and_current_draft_kept(self):
        tree, log = self.tree(), journal(self.project)
        self.refused(self.post("edit", body="  \n", expected_revision="0"), "The edited text is empty")
        self.assert_untouched(tree, log)

    def test_missing_csrf_gets_a_plain_message_and_no_echo(self):
        tree, log = self.tree(), journal(self.project)
        status, _, page = self.post("edit", csrf_token=None, body=TYPED, expected_revision="0")
        self.assertEqual(status, 400)
        self.assertIn("The form expired; reload the page and try again.", page)
        self.assertNotIn("&lt;b&gt;typed", page)
        self.assertNotIn("<b>typed", page)
        self.assert_untouched(tree, log)

    def test_stale_token_after_a_restart_keeps_typed_text_and_changes_nothing(self):
        # AGE-3184 P0: a restart rotates the token; the open page's Save/Approve/Reject must not lose the typed text
        tree, log = self.tree(), journal(self.project)
        for action, fields, kept in (("edit", {"body": TYPED, "expected_revision": "0"}, "&lt;b&gt;typed&lt;/b&gt;"),
                                     ("approve", {"body": TYPED, "signature": "G", "expected_revision": "0"},
                                      "&lt;b&gt;typed&lt;/b&gt;"),
                                     ("reject", {"reason": TYPED}, "&lt;b&gt;typed&lt;/b&gt;")):
            with self.subTest(action=action):
                response = self.post(action, csrf_token="from-before-the-restart", **fields)
                self.refused(response, "The console was updated while this page was open.", kept)
                self.assertIn(self.tok, response[2])  # the page again carries the current token: one more press works
        self.assert_untouched(tree, log)

    def test_stale_token_after_another_writer_saved_is_a_conflict_not_a_rebase(self):
        # Terra RETURN 8ccaa69e: G's page showed revision 0, another writer saved revision 1, then the console restarted.
        # G's stale-token Save/Approve must not re-render revision 1 with G's revision-0 text (one more press would
        # overwrite the other writer): 409, G's text shown escaped to copy, no form, nothing recorded.
        status, headers, _ = self.http.post("/approvals/edit", {"csrf_token": self.tok, "id": self.draft_row["id"],
                                                                "body": "Other writer text", "expected_revision": "0",
                                                                "return": "review"})
        self.assertEqual(status, 303)
        winner, tree, log = self.row(), self.tree(), journal(self.project)
        self.assertEqual((winner["revision"], winner["body"]), (1, "Other writer text"))
        for action, fields in (("edit", {"body": TYPED, "expected_revision": "0"}),
                               ("approve", {"body": TYPED, "signature": "G", "expected_revision": "0"})):
            with self.subTest(action=action):
                status, _, page = self.post(action, csrf_token="from-before-the-restart", **fields)
                self.assertEqual(status, 409)
                self.assertIn("Your edit was not saved", page)
                self.assertIn("<pre>&lt;b&gt;typed&lt;/b&gt; &amp; &quot;quoted&quot;</pre>", page)
                self.assertNotIn("<b>typed</b>", page)
                for leak in ("<form", self.tok, 'name="expected_revision"'):
                    self.assertNotIn(leak, page)
        self.assertEqual((self.tree(), journal(self.project), self.row()), (tree, log, winner))
        # the same stale token at the current revision is the page again, carrying revision 1 and G's text
        status, _, page = self.post("edit", csrf_token="from-before-the-restart", body=TYPED, expected_revision="1")
        self.assertEqual(status, 400)
        self.assertIn('name="expected_revision" value="1"', page)
        self.assertEqual((journal(self.project), self.row()), (log, winner))

    def test_stale_token_page_keeps_the_checked_revision_when_another_writer_saves_mid_request(self):
        # Terra RETURN c31abe73: the stale-form check and the page it renders must be the same queue read. Here the
        # other writer saves right after the check's read; the page must still carry the checked revision, so G's
        # next press (Save or Approve) is refused as stale instead of overwriting the other writer.
        from campaign_tool.records import console_snapshot
        real, project, ident = console_snapshot.LiveSource.queue_rows, self.project, self.draft_row["id"]
        for seen, (action, extra) in enumerate((("edit", {}), ("approve", {"signature": "G"}))):
            with self.subTest(action=action):
                reads, other = [], "Other writer text %d" % seen

                def queue_rows(source, reads=reads, other=other, seen=seen):
                    rows = real(source)
                    reads.append(rows)
                    if len(reads) == 1:
                        aq.edit(project, ident, "operator-2", other, expected_revision=seen)
                    return rows
                log = journal(self.project)
                with mock.patch.object(console_snapshot.LiveSource, "queue_rows", queue_rows):
                    status, _, page = self.post(action, csrf_token="from-before-the-restart", body=TYPED,
                                                expected_revision=str(seen), **extra)
                self.assertEqual((self.row()["revision"], self.row()["body"]), (seen + 1, other))  # the write happened
                self.assertEqual(status, 400)
                self.assertIn("&lt;b&gt;typed&lt;/b&gt;", page)
                self.assertIn('name="expected_revision" value="%d"' % seen, page)
                self.assertNotIn('name="expected_revision" value="%d"' % (seen + 1), page)
                after = journal(self.project)  # only the other writer's one save was recorded
                self.assertTrue(after.startswith(log))
                self.assertEqual(after[len(log):].count(b"\n"), 1)
                self.assertIn(b'"actor":"operator-2"', after[len(log):])
                status, _, page = self.post(action, body=TYPED, expected_revision=str(seen), **extra)  # G presses it
                self.assertEqual(status, 409)
                self.assertEqual((self.row()["revision"], self.row()["body"], self.row()["status"]),
                                 (seen + 1, other, "pending"))

    def test_stale_token_outside_the_review_page_is_still_refused_plainly(self):
        tree, log = self.tree(), journal(self.project)
        status, _, page = self.http.post("/approvals/reject", {"csrf_token": "from-before-the-restart",
                                                               "id": self.draft_row["id"], "reason": TYPED})
        self.assertEqual(status, 403)
        self.assertNotIn("&lt;b&gt;typed", page)
        self.assert_untouched(tree, log)

    def test_dashboard_forms_still_get_a_shared_layout_error(self):
        status, _, page = self.http.post("/approvals/reject", {"csrf_token": self.tok, "id": self.draft_row["id"],
                                                               "reason": " "})
        self.assertEqual(status, 400)
        self.assertEqual(page.count("<main"), 1)
        self.assertNotIn("role=\"alert\"", page)

    def test_typed_text_is_echoed_escaped_in_the_reason_field(self):
        # whitespace-only reasons are refused; the refused field carries the typed whitespace back, escaped
        status, _, page = self.post("reject", reason="  ")
        self.assertEqual(status, 400)
        self.assertRegex(page, r'<input id="reason" name="reason" required maxlength="2000" value="  ">')
        self.assertEqual(aq.load_queue(self.project)[0]["status"], "pending")


class LandmarkAndNavTests(ServerCase):
    on_project = ("test_banner", "test_phone")

    def get(self, path):
        return self.http.send("GET", path, headers={"Content-Length": None, "Content-Type": None})

    def test_banner_is_inside_header_and_skip_link_is_first(self):
        for path in ("/", "/settings", "/dashboard", "/nope"):
            _, _, page = self.get(path)
            body = page.split("<body>", 1)[1]
            self.assertTrue(body.startswith('<a class="skip" href="#content">Skip to content</a><header>'), path)
            self.assertIn('<header><p class="notice">Private. Do not share or publish anything on this page.</p></header>', body)
            if path in TASK_SHELL:  # the task shell keeps the same strip inside Run details (AGE-3184)
                self.assertRegex(body, r'<summary>About this data</summary><div class="data-age"[^>]*>'
                                       r'Live project data</div>')
            else:
                self.assertRegex(body, r'</header><div class="data-age"[^>]*>Live project data</div>')
            self.assertEqual(body.count('class="data-age"'), 1, path)
            self.assertEqual(page.count("<main"), 1, path)

    def test_error_page_uses_the_shared_layout_with_main(self):
        status, _, page = self.get("/nope")
        self.assertEqual(status, 404)
        self.assertIn("<main", page)
        self.assertIn('aria-label="Sections"', page)

    def test_phone_nav_targets_are_44px_and_dashboard_tables_scroll(self):
        _, _, page = self.get("/")
        self.assertIn('.tabs>a,.tabs summary{display:flex;align-items:center;justify-content:center;min-height:64px', page)
        _, _, dash = self.get("/dashboard")
        self.assertIn(".scroll{overflow-x:auto", dash)
        self.assertRegex(dash, r'<div class="scroll"[^>]*><table>')
        self.assertEqual(dash.count("<table"), dash.count('<div class="scroll"'))

    def test_unknown_agency_is_404(self):
        status, _, page = self.get("/documents?agency=nope")
        self.assertEqual(status, 404)
        self.assertIn("Unknown agency", page)
        self.assertEqual(self.get("/documents")[0], 200)


class DataAgeTests(snapshots.Panel):
    now = datetime(2026, 11, 11, tzinfo=timezone.utc)

    def test_agency_keeps_the_export_identity_in_details_and_actionable_warnings_in_view(self):
        name = self.make_export()
        self.up(as_of=self.now.date().isoformat())
        for stamp, warn in (("2026-11-10T11:00:00Z", False), ("2026-11-10T10:59:59Z", True),
                            ("2026-11-11T00:00:01Z", True)):
            with self.subTest(stamp=stamp):
                self.stamp_export(stamp)
                html = self.get("/agency?agency=caltrans")
                main, extra = html.split('<details class="run-details"><summary>About this data</summary>')
                details, end = extra.split("</details>", 1)
                self.assertEqual('class="freshness" role="status"' in main, warn)
                self.assertEqual("Check the latest records before acting." in main, warn)
                self.assertEqual(details.count('class="data-age"'), 1)
                self.assertIn("export " + name, details)
                self.assertIn("exported " + stamp, details)
                self.assertNotIn(name, main + end)
                self.assertNotIn("<!--run-stamp-->", html)

    def stamp_export(self, value):
        path = self.root / "current" / "EXPORT.json"
        manifest = json.loads(path.read_text())
        manifest["exported_at"] = value
        path.chmod(0o600)
        path.write_text(json.dumps(manifest))
        path.chmod(0o400)

    def status_strip(self, page):
        self.assertEqual(page.count('class="data-age"'), 1)
        match = re.search(r'</header>(<div class="data-age"[^>]*>.*?</div>)', page)
        assert match is not None, "status strip must immediately follow the header"
        return match.group(1)

    def test_age_strip_uses_pinned_export_and_keeps_other_bytes(self):
        self.make_export()
        exported = "2026-11-10T20:00:00Z"
        self.stamp_export(exported)
        current = self.root / "current"
        target = current.readlink()
        base = layout.shell("Fixture", "<p>Registered page</p>")

        def serve(handler):
            current.unlink()  # simulate a broken selector after the request has pinned its data
            handler._send(200, base)
            return True

        test_page = SimpleNamespace(__name__="fixture", PATHS=("/age-fixture",), NAV=None, serve=serve)
        with mock.patch.object(console_pages, "_discover", return_value=[test_page]):
            routes, _ = console_pages._load()
        self.up(as_of=self.now.date().isoformat())
        assert self.server is not None
        http = Http(self.server.server_port)
        with mock.patch.object(console_pages, "_ROUTES", routes):
            status, headers, page = http.send("GET", "/age-fixture")
        self.assertEqual(status, 200)
        strip = self.status_strip(page)
        self.assertIn("Last updated Nov 10, 12:00 PM (4 hours ago)</div>", strip)  # plain words, no run id (AGE-3184)
        self.assertNotIn("Out of date", strip)
        footer = ('<footer class="muted"><details class="tech"><summary>Technical details</summary>'
                  f'<p>Run {snapshots.RUN}, export {target.name}, exported {exported}.</p></details></footer>')
        self.assertEqual(page.replace(strip, ""), base.replace("</main>", footer + "</main>"))
        self.assertEqual(int(headers["content-length"]), len(page.encode()))
        self.assertEqual(headers["content-security-policy"],
                         "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; "
                         "base-uri 'none'; frame-ancestors 'none'")
        with redirect_stderr(io.StringIO()):
            self.assertEqual(self.status_strip(self.get("/")), strip)  # the last-good export
        current.symlink_to(target)
        for path in ("/", "/board", "/documents", "/calendar", "/settings", "/next-steps"):
            page = self.get(path)
            if path in TASK_SHELL:  # a task-shell page keeps the same stamp inside Run details (AGE-3184)
                self.assertEqual(page.count('class="data-age"'), 1)
                self.assertIn("<summary>About this data</summary>" + strip, page)
                continue
            self.assertEqual(self.status_strip(page), strip, path)
        status, headers, calendar = http.send("GET", "/calendar.ics")
        self.assertEqual((status, headers["content-type"]), (200, "text/calendar; charset=utf-8"))
        self.assertTrue(calendar.startswith("BEGIN:VCALENDAR\r\n"))
        self.assertNotIn("data-age", calendar)

    def test_stale_when_a_newer_valid_completed_run_exists(self):
        self.make_export()
        self.stamp_export("2026-11-10T20:00:00Z")
        path = self.tmp / "run-report.json"
        recent = self.tmp / "reports"
        recent.mkdir()
        newer = report_for(self.now - timedelta(hours=5))  # newer run, even before the export was made
        same = report_for(self.now - timedelta(hours=1))
        same.update(run_id=snapshots.RUN, started_at="2026-11-10T15:00:00Z", duration_seconds=8 * 3600)
        future = report_for(self.now + timedelta(seconds=1))
        self.up(as_of=self.now.date().isoformat(), run_report_path=path, stale_hours=5)
        for doc, stale in ((same, False), (future, False), ({**newer, "stages": []}, False), (newer, True)):
            with self.subTest(report=doc["run_id"], stale=stale):
                path.write_text(json.dumps(doc))
                self.assertEqual('<strong style="color:#b00020">Out of date:' in self.status_strip(self.get("/nope", 404)), stale)
        path.write_text("{invalid")
        (recent / (future["run_id"] + ".json")).write_text(json.dumps(future))
        self.assertNotIn("Out of date", self.status_strip(self.get("/nope", 404)))
        history = recent / (newer["run_id"] + ".json")
        history.write_text(json.dumps(newer))
        self.assertIn("Out of date", self.status_strip(self.get("/nope", 404)))
        history.unlink()
        self.stamp_export("2026-11-10T18:59:59Z")  # over 5 h, but under the default 13 h
        self.assertIn("Out of date", self.status_strip(self.get("/nope", 404)))

    def test_default_age_cutoff_is_strict_and_independent_of_reports(self):
        self.make_export()
        self.up(as_of=self.now.date().isoformat())
        for exported, stale in (("2026-11-10T11:00:00Z", False), ("2026-11-10T10:59:59Z", True)):
            self.stamp_export(exported)
            self.assertEqual("Out of date" in self.status_strip(self.get("/nope", 404)), stale)

    def test_unavailable_exports_and_unadmitted_host_do_not_claim_live_data(self):
        self.up(as_of=self.now.date().isoformat())
        with redirect_stderr(io.StringIO()):
            self.assertIn("Last updated: unknown", self.status_strip(self.get("/", 503)))
            self.make_export()
            manifest = self.root / "current" / "EXPORT.json"
            original = manifest.read_text()
            manifest.chmod(0o600)
            manifest.write_text("{invalid")
            self.assertIn("Last updated: unknown", self.status_strip(self.get("/", 503)))
            manifest.write_text(original)
        for stamp in (None, "nonsense", "2026-11-11T00:00:01Z", "2026-11-10T20:00:00"):
            self.stamp_export(stamp)
            self.assertIn("Last updated: unknown", self.status_strip(self.get("/nope", 404)))
        self.stamp_export("2026-11-10T23:00:00Z")
        assert self.server is not None
        with mock.patch.object(snapshots.console_snapshot.Pinner, "pin", side_effect=AssertionError("Host refused before pin")):
            status, _, page = Http(self.server.server_port).send("GET", "/", host="other.invalid")
        self.assertEqual(status, 403)
        self.assertIn("Last updated: unknown", self.status_strip(page))


class SourceWordingTests(ServerCase):
    def test_codes_have_plain_sentences_and_unknown_codes_fall_back(self):
        # AGE-3184 (G 12-12, system messages too): every "could not be read" sentence and source name passes the
        # console copy check, and an unknown code is never put in the words. The believable bug: a sentence such as
        # "export again (send_io)" or "the approval queue" on Home when a file fails to load.
        from tests.records.test_console_copy import banned_words

        for code, sentence in layout.UNAVAILABLE.items():
            self.assertEqual(banned_words("<p>%s</p>" % sentence), [], code)
            self.assertNotIn("operator", sentence)
        for key, name in layout.PLAIN.items():
            self.assertEqual(banned_words("<p>%s</p>" % layout.unavailable_note(name, "missing")), [], key)
        self.assertEqual(layout.reason("never_heard_of_it"), "It could not be read. Ask the team to check it.")
        self.assertEqual(layout.reason(None), layout.reason("never_heard_of_it"))
        note = layout.unavailable_note("received documents", "missing")
        self.assertNotIn("(missing)", note)
        self.assertIn("not been made yet", note)


class CalendarSummaryTests(ServerCase):
    def test_drafting_off_agencies_are_one_summary_line_plus_details(self):
        notes = ["follow-up drafting is off for this agency: %s" % n for n in ("ALPHA", "BETA", "GAMMA")]
        with mock.patch.object(cc, "build", return_value=([], notes + ["something else"])):
            page = cc.render({"run_id": "r"}, date(2026, 11, 5), date(2026, 11, 1))
        self.assertNotIn("follow-up drafting is off for this agency", page)
        self.assertEqual(page.count("Reminders are off for 3 agencies"), 1)
        # Calendar redesign (AGE-3184): the names sit on that one line inside Run details, not in their own list.
        self.assertIn("<p>Reminders are off for 3 agencies: ALPHA, BETA, GAMMA.</p>",
                      page.split('class="run-details"', 1)[1])
        self.assertIn("something else", page)


class StatusLineRowTests(ServerCase):
    def test_two_status_lines_show_what_and_date_in_words(self):
        from campaign_tool.records import console_home as ch
        model = {"now": datetime(2026, 11, 5, tzinfo=timezone.utc),
                 "queue": {"rows": []}, "sends": {"rows": []}, "packets": {"rows": []},
                 "public": {"switch": "OFF", "lines": [
                     {"id": "a", "state": "proposed", "agency_key": "x", "request_id": "R1", "template": "t-ack",
                      "event": {"type": "ack", "date": "2026-11-01"}, "proposed_at": None},
                     {"id": "b", "state": "proposed", "agency_key": "x", "request_id": "R1", "template": "t-closed",
                      "event": {"type": "closed", "date": "2026-11-03"}, "proposed_at": None}]}}
        with mock.patch.object(ch, "_overdue", return_value=(None, None, None)):
            rows = ch.decision_rows(model, date(2026, 11, 5))
        what = sorted(r["what"] for r in rows)
        self.assertEqual(what, ["Public update, Nov 1, 2026", "Public update: Closed, Nov 3, 2026"])  # AGE-3184: no template code
