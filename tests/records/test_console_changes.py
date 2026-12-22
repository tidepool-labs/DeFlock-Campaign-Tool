"""GET /changes (DF1117L-14): the selected run against its predecessor, through DF1117L-13's diff. Synthetic trees only."""
import hashlib
import html
import json
import os
import re
import tempfile
import unittest
from html.parser import HTMLParser
from pathlib import Path
from unittest import mock

from campaign_tool.records import console_export as ce, console_layout as layout, console_page_changes as page, console_pages
from campaign_tool.records import console_snapshot as snap
from campaign_tool.records.outcomes import analysis_ready
from tests.records.test_console_copy import banned_words, visible_text
from tests.records.test_outcome_changes import NEW_ID, OLD_ID, write_files

PID = "0123456789abcdef"
OLDER_ID = "run_20290101T000000Z_dddddddd"
OLD_NAME, NEW_NAME = "20300103T000000Z-" + OLD_ID, "20300104T000000Z-" + NEW_ID


class Server:
    def __init__(self, pinner):
        self.pinner = pinner


class Handler:
    def __init__(self, path="/changes", pin=None, pinner=None, project=None, run_id=None):
        self.path, self.pin, self.server, self.sent = path, pin, Server(pinner), []
        self.options = {"project": project, "run_id": run_id}

    def _send(self, status, body, *rest):
        self.sent.append((status, body))


class Hrefs(HTMLParser):
    def __init__(self):
        super().__init__()
        self.found = []

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            self.found.append(dict(attrs)["href"])


class Base(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "root"
        (self.root / "exports").mkdir(parents=True, mode=0o700)
        os.chmod(self.root, 0o700)

    def export(self, name, new, exported_at, mutate=None):
        top = self.root / "exports" / name
        top.mkdir(mode=0o700)
        write_files(top / "run-outputs" / name[17:], new)
        if mutate:
            mutate(top / "run-outputs" / name[17:])
        files = {str(p.relative_to(top)): hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(top.rglob("*")) if p.is_file()}
        (top / ce.MANIFEST).write_text(json.dumps({"schema": ce.SCHEMA, "run_id": name[17:], "source_project_id": PID,
                                                   "files": files, "exported_at": exported_at}))
        return top

    def get(self, current=NEW_NAME):
        link = self.root / "current"
        if link.is_symlink():
            link.unlink()
        link.symlink_to("exports/" + current)
        pinner = snap.Pinner(str(self.root))
        handler = Handler(pin=pinner.pin(), pinner=pinner)
        self.assertTrue(page.serve(handler))
        self.assertEqual(handler.sent[0][0], 200)
        return html.unescape(handler.sent[0][1])


class Hosted(Base):
    def test_two_installed_exports_show_each_change(self):
        self.export(OLD_NAME, False, "2030-01-09T20:30:00Z")  # exported later than the newer one: install order wins
        self.export(NEW_NAME, True, "2030-01-02T08:05:00Z")
        self.export("20300105T000000Z-" + OLD_ID, False, "2030-01-10T00:00:00Z")  # installed after the pinned one: never chosen
        self.export("20300102T000000Z-" + NEW_ID, True, "2030-01-02T00:00:00Z")  # a re-export of the same run: not older
        before = {str(p): p.read_bytes() for p in self.root.rglob("*") if p.is_file()}
        text = self.get()
        self.assertEqual(before, {str(p): p.read_bytes() for p in self.root.rglob("*") if p.is_file()})
        for line in ("New statements: 2", "Statements no longer present: 1", "Comparison rows changed: 4", "Requests changed: 3",
                     "New received items: 2", "Gap proposals added: 1", "Gap proposals removed: 2"):
            self.assertIn("<li>" + line + "</li>", text)
        self.assertIn("(exported 00:05 PT, 2030-01-02)", text)  # 08:05Z in January is PST
        self.assertIn("(exported 12:30 PT, 2030-01-09)", text)
        self.assertLess(text.index(NEW_ID), text.index(OLD_ID))  # newest first
        # AGE-3184: plain lines for G, each section's raw rows in its collapsed technical box
        for line in ('<a href="/agency?agency=a1">A1</a>: a request is now past due (was waiting for their answer).',
                     '<a href="/agency?agency=a1">A1</a>: a request is now answered (was waiting for their answer).',
                     "No agency on record: a request is now past due (was waiting for their answer).",
                     "A2: a new document arrived.",
                     '<a href="/facts?agency=a1">A1</a>: a new statement about vendor on page 4 of a document.',
                     "A1: the statement about vendor on page 2 of a document is no longer in the records.",  # not linked
                     '<a href="/comparison?agency=a1">A1</a>: the Retention check changed from not known to gap found.',
                     '<a href="/comparison?agency=a1">A1</a>: the Audits check has new reasons.',
                     "A1: a suggested follow-up for a request was added.", "A1: a suggested follow-up is gone."):
            self.assertIn("<li>%s</li>" % line, text)
        # this export has no request list, so no request gets a number and none shows its reference (RETURN #2281)
        self.assertNotRegex(visible_text(text), r"request (R|T)\d")
        self.assertIn('<section class="task"><h2>Since the last update</h2><p>15 changes to check.</p>'
                      '<a class="task-primary" href="/agency?agency=a1">Open A1</a></section>', text)
        self.assertEqual(text.count('class="task-primary"'), 1)
        self.assertIn("<li>New a1: vendor, document aaaaaaaaaaaa page 4</li>", text)
        self.assertIn("<li>Previous run only a1: vendor, document aaaaaaaaaaaa page 2</li>", text)
        self.assertIn("<li>Changed a1: retention: unknown (missing_or_unqualified_evidence) now gap", text)
        self.assertIn("<li>Changed a1: request R1: state: running due: 2030-01-10 determination_at: - now state: "
                      "past_due_reminder", text)
        self.assertIn("<li>Changed unassigned: request T1", text)
        self.assertNotIn('agency=unassigned', text)
        self.assertIn("<li>New a2: item ", text)
        self.assertIn("<li>New a1: request R1 proposal ", text)
        self.assertEqual(banned_words(text), [])
        self.assertIn(layout.TASK_STYLE, text)  # the redesigned page keeps the task shell
        for tag in ("<form", "<button", "SECRET", "QUOTE"):
            self.assertNotIn(tag, text)

    def test_first_export_has_no_older_run(self):
        self.export(NEW_NAME, True, "2030-01-02T08:05:00Z")
        (self.root / "exports" / ".staging-x").mkdir()
        text = self.get()
        self.assertIn("This is the first records update, so there is nothing to compare yet.", text)
        self.assertIn("first export: nothing to compare", text.split('<details class="tech">', 1)[1])
        self.assertNotIn("<li>", text)
        self.assertNotIn("New statements", text)
        self.assertEqual(banned_words(text), [])

    def test_broken_older_export_is_unavailable_and_never_skipped(self):
        self.export("20300101T000000Z-" + OLDER_ID, False, "2030-01-01T00:00:00Z")  # a valid, earlier export
        top = self.export(OLD_NAME, False, "2030-01-03T00:00:00Z")
        self.export(NEW_NAME, True, "2030-01-02T08:05:00Z")
        (top / "run-outputs" / OLD_ID / "comparison.json").write_text("{}")  # corrupted after install
        text = self.get()
        self.assertIn("The previous records update could not be read, so nothing is compared.", text)
        self.assertIn("Changes: unavailable: previous_export_invalid", text.split('<details class="tech">', 1)[1])
        self.assertNotIn("New statements", text)
        self.assertNotIn("first export", text)
        self.assertEqual(banned_words(text), [])

    def test_missing_artifact_makes_only_that_section_unavailable(self):
        self.export(OLD_NAME, False, "2030-01-03T00:00:00Z", mutate=lambda run: (run / "comparison.json").unlink())
        self.export(NEW_NAME, True, "2030-01-02T08:05:00Z")
        text = self.get()
        self.assertIn('<p role="status" class="diag">Not compared this time: Policy checks.</p>', text)
        self.assertNotIn("<summary>Policy checks", text)  # never shown as zero changes
        self.assertNotIn("No changes to: Policy checks", text)
        self.assertIn("<li>Comparison rows changed: unavailable: previous_missing</li>", text)
        self.assertIn("<li>New statements: 2</li>", text)
        # the unavailable section adds nothing to the count, and the box says it was not compared
        self.assertIn("<p>11 changes to check. Some parts were not compared.</p>", text)
        self.assertEqual(banned_words(text), [])

    def test_unlistable_or_foreign_history_is_unavailable(self):
        self.export(NEW_NAME, True, "2030-01-02T08:05:00Z")
        for n in range(page.SCAN_CAP + 1):
            (self.root / "exports" / ("x%d" % n)).touch()
        self.assertIn("unavailable: history_unavailable", self.get())


class Live(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.project = Path(self.temp.name)
        self.old, self.new = (self.project / "run-outputs" / r for r in (OLD_ID, NEW_ID))
        write_files(self.old, False)
        write_files(self.new, True)
        self.marker = self.new / "outcomes" / "analysis-ready.json"
        self.marker.write_text(json.dumps({"schema": analysis_ready.SCHEMA, "run_id": NEW_ID}))

    def get(self, run_id=NEW_ID):
        handler = Handler(project=str(self.project), run_id=run_id)
        self.assertTrue(page.serve(handler))
        self.assertEqual(handler.sent[0][0], 200)
        return html.unescape(handler.sent[0][1])

    def test_live_compares_selected_run_to_previous_settled_directory(self):
        os.utime(self.old, (9e9, 9e9))  # a misleading mtime does not change chronology
        before = {str(p): p.read_bytes() for p in self.project.rglob("*") if p.is_file()}
        text = self.get()
        self.assertEqual(before, {str(p): p.read_bytes() for p in self.project.rglob("*") if p.is_file()})
        self.assertIn("<li>New statements: 2</li>", text)
        self.assertIn("(started 16:00 PT, 2029-12-31; live run, not exported)", text)
        self.assertIn("(started 16:00 PT, 2030-01-01; live run, not exported)", text)
        self.assertNotIn("exported 0", text)

    def test_unsettled_selected_run_is_unavailable_and_junk_does_not_settle_it(self):
        self.marker.unlink()
        self.assertIn("unavailable: run_unsettled", self.get())
        (self.project / "run-outputs" / "staging-x").mkdir()
        (self.project / "run-outputs" / "run_20300109T000000Z_cccccccc").symlink_to(self.new)
        self.assertIn("unavailable: run_unsettled", self.get())
        self.marker.write_text(json.dumps({"schema": analysis_ready.SCHEMA, "run_id": OLD_ID}))
        self.assertIn("unavailable: run_unsettled", self.get())

    def test_older_selected_run_needs_no_marker_and_first_run_says_so(self):
        self.marker.unlink()
        (self.project / "run-outputs" / "run_20300109T000000Z_cccccccc").mkdir()
        self.assertIn("first run: nothing to compare", self.get(OLD_ID))
        self.assertIn("unavailable: run_unavailable", self.get("run_20300103T000000Z_eeeeeeee"))

    def test_requests_read_as_the_agency_page_numbers_them(self):
        """RETURN #2281: the served page names each request by the number the Agency page of this same run gives it."""
        asked = []
        def numbers(project, run, source):
            asked.append((project, run))
            return {"a1": {"R1": 3, "R2": 1}}
        with mock.patch.object(page.console_documents, "agency_page_numbers", numbers):
            text = self.get()
        self.assertEqual(asked, [(str(self.project), NEW_ID)])
        for line in ('<a href="/agency?agency=a1">A1</a>: request 3 is now past due (was waiting for their answer).',
                     '<a href="/agency?agency=a1">A1</a>: request 1 is now answered (was waiting for their answer).',
                     "No agency on record: a request is now past due (was waiting for their answer).",
                     "A1: a suggested follow-up for request 3 was added."):
            self.assertIn("<li>%s</li>" % line, text)
        self.assertIn("<li>Changed a1: request R1: state: running", text)  # the reference stays in the technical box


class Links(unittest.TestCase):
    def test_change_links_quote_query_values_and_escape_markup(self):
        agency = 'a&b"<i>?x=1#y'
        facts = {"added": [{"agency_id": agency, "field": "<b>f</b>", "document_prefix": "a" * 12, "page": 1}], "removed": []}
        comparison = {"changed": [{"agency_id": agency, "field": "f", "request_id": None,
                                   "before": {"status": "gap", "reason": "r"}, "after": {"status": "meets", "reason": "r"}}]}
        register = {"changed": [{"agency_id": agency, "request_id": "R", "before": {"state": "a", "due": None, "determination_at": None},
                                 "after": {"state": "b", "due": None, "determination_at": None}},
                                {"agency_id": None, "request_id": "T", "before": {"state": "a", "due": None, "determination_at": None},
                                 "after": {"state": "b", "due": None, "determination_at": None}}]}
        result = {"facts": facts, "comparison": comparison, "register": register, "received": {"added": []},
                  "proposals": {"added": [], "removed": []}}
        sides = (("/x/o", OLD_ID, "old"), ("/x/n", NEW_ID, "new"))
        body = page.render_pair(result, sides)
        parser = Hrefs()
        parser.feed(body)
        quoted = "a%26b%22%3Ci%3E%3Fx%3D1%23y"
        # the task button, then the plain lines' own links: Requests, Statements, Policy checks (AGE-3184 order)
        self.assertEqual(parser.found, ["/agency?agency=" + quoted, "/agency?agency=" + quoted, "/facts?agency=" + quoted,
                                        "/comparison?agency=" + quoted])
        self.assertNotIn("<i>", body)
        self.assertNotIn("<b>f", body)
        # AGE-3184 self-review: with nothing changed, a part that was not compared keeps "Nothing new" from reading
        # as complete; with no part compared the box says so.
        quiet = {"facts": {"added": [], "removed": []}, "comparison": "previous_missing", "register": {"changed": []},
                 "received": {"added": []}, "proposals": {"added": [], "removed": []}}
        self.assertIn("<h2>Nothing new</h2><p>No changes in the parts we could compare. Some parts were not compared.",
                      page.render_pair(quiet, sides))
        self.assertIn("<p>No changes since the last records update.</p>",
                      page.render_pair(dict(quiet, comparison={"changed": []}), sides))
        broken = dict.fromkeys(quiet, "previous_missing")
        self.assertIn("<h2>Could not compare</h2><p>We could not compare this update with the last one.</p>",
                      page.render_pair(broken, sides))
        self.assertEqual(len(re.findall(r"<a ", body)), 4)  # the unbound tracker row has no link


class Plain(unittest.TestCase):
    def test_every_register_state_reads_as_words_and_an_unknown_code_falls_back_to_the_dates(self):
        def row(before, after, due="2030-01-10", new_due="2030-01-10"):
            return {"before": {"state": before, "due": due, "determination_at": None},
                    "after": {"state": after, "due": new_due, "determination_at": None}}
        self.assertEqual(page._clock(row("unknown", "not_started")), "is now not started yet (was due date not known)")
        self.assertEqual(page._clock(row("running", "determined")), "is now answered (was waiting for their answer)")
        # a state code this page does not know never shows raw: the date change, else "changed"
        self.assertEqual(page._clock(row("running", "on_hold", new_due="2030-02-01")), "has a new answer date: Feb 1, 2030")
        self.assertEqual(page._clock(row("running", "on_hold")), "changed")

    def test_real_shaped_request_references_never_show_outside_the_technical_box(self):
        """RETURN #2281: requests, policy checks and suggested follow-ups name a request by its agency-page number, else
        'a request'; real-shaped references (R-1, EMAIL-...) stay in Technical details and pass the copy check."""
        state = {"state": "running", "due": None, "determination_at": None}
        sides = (("/x/o", OLD_ID, "old"), ("/x/n", NEW_ID, "new"))
        for refs, numbers in ((("R-1", "EMAIL-20260824-ATASCADERO"), {"a1": {"R-1": 2}}),  # numbered one first,
                              (("EMAIL-20260824-ATASCADERO", "R-1"), {"a1": {"R-1": 2}}),  # then second
                              (("R-1", "EMAIL-20260824-ATASCADERO"), None)):  # request list unread
            register = {"changed": [{"agency_id": "a1", "request_id": ref, "before": state,
                                     "after": dict(state, state="past_due_reminder")} for ref in refs]}
            comparison = {"changed": [{"agency_id": "a1", "field": "retention", "request_id": ref,
                                       "before": {"status": "gap", "reason": "r"},
                                       "after": {"status": "meets", "reason": "r"}} for ref in refs]}
            proposals = {"added": [{"agency_id": "a1", "request_id": ref, "proposal_prefix": "b" * 12} for ref in refs],
                         "removed": []}
            result = {"facts": {"added": [], "removed": []}, "comparison": comparison, "register": register,
                      "received": {"added": []}, "proposals": proposals}
            body = html.unescape(page.render_pair(result, sides, numbers))
            shown = visible_text(body)
            self.assertEqual(banned_words(body), [])
            for ref in refs:
                self.assertNotIn(ref, shown)
                self.assertIn(ref, body)  # kept for debugging, inside Technical details
            first = "request 2" if numbers else "a request"
            for line in ("A1: %s is now past due (was waiting for their answer)." % first,
                         "A1: a request is now past due (was waiting for their answer).",
                         "A1: the Retention check for %s changed from gap found to matches." % first,
                         "A1: the Retention check for a request changed from gap found to matches.",
                         "A1: a suggested follow-up for %s was added." % first,
                         "A1: a suggested follow-up for a request was added."):
                self.assertIn(line, shown)


class Registered(unittest.TestCase):
    def test_route_is_a_registered_get_page_with_a_nav_entry(self):
        self.assertIn(("Changes", "/changes"), console_pages.nav_links())
        self.assertFalse(page.serve(Handler(path="/changes?x=1")))

    def test_a_late_email_already_filed_is_a_plain_line_not_a_red_alert(self):
        """AGE-3184 census of main af90c9b8 (12-17): What changed opened with a red alert, "Every email from an agency
        is on What happened. In the last day, 1 email reached What happened more than an hour after it came in.",
        though that email was filed and nothing was left to do. Home already says it plainly (#2599). An email not
        filed yet, or a failed check, stays red; a clear check stays a plain line."""
        from campaign_tool.records import mail_coverage
        base = dict(check="agency_mail", total=3, synced_at=None, stale=False, since=None)
        cases = {"late, filed": (dict(base, state="warn", unhandled=0, overdue=0, late_intake=1), False),
                 "clear": (dict(base, state="ok", unhandled=0, overdue=0, late_intake=0), False),
                 "old copy": (dict(base, state="warn", unhandled=0, overdue=0, late_intake=0, stale=True,
                                   synced_at="2026-11-04T21:30:00+00:00"), False),
                 "overdue": (dict(base, state="stop", unhandled=2, overdue=2, late_intake=1), True),
                 "failed": (dict(check="agency_mail", state="stop", unhandled=None, since=None), True)}
        for name, (check, red) in cases.items():
            with self.subTest(name), mock.patch.object(page, "build", return_value=(200, "<h1>What changed</h1>")), \
                    mock.patch.object(mail_coverage, "for_page", return_value=check):
                handler = Handler()
                self.assertTrue(page.serve(handler))
                body = handler.sent[0][1]
                words = mail_coverage.words(check)
                self.assertEqual(body.count(words), 1)
                para = body[body.rindex("<p ", 0, body.index(words)):body.index(words)]
                self.assertEqual(para, '<p role="alert" class="diag overdue"><strong>' if red
                                 else '<p role="status"><strong>')
                self.assertLess(body.index(words), body.index("<h1>What changed</h1>"))


if __name__ == "__main__":
    unittest.main()
