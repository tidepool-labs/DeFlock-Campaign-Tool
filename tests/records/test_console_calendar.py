"""Console calendar (CON-CAL-1) on synthetic run outputs: invented agencies, example.test hosts."""
import copy
import io
import json
import os
import re
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from campaign_tool.records import console_calendar as cc
from campaign_tool.records import approval_queue, console_snapshot, followup_clock as fc, mail_send, public_packets
from campaign_tool.records.outcomes import timeline as tl
from tests.records.export_console import exported, serve_export
from tests.records.test_console_copy import banned_words, visible_text

RUN = "run_1"
TODAY = date(2026, 11, 5)
NOW = datetime(2026, 11, 5, 18, 30, 5, tzinfo=timezone.utc)
SENTINEL = "SENTINEL-BODY-TEXT"
LONG = "Beta Sheriff and Coroner Département of Invented Services for Calendar Folding"


def clock(**kw):
    return {"state": "running", "basis": "recorded_receipt", "base_due": "2026-11-09", "extended_due": "2026-11-23",
            "due": "2026-11-09", "recorded_due": None, "determination_at": None, "extension_recorded": False, **kw}


def row(agency, request, deadline=None, name=None, promised=None, **kw):
    return {"agency": name or agency.upper(), "agency_key": agency, "request_id": request, "ledger_request_id": "L-" + request,
            "deadline": deadline or clock(), "promised": promised or {"state": "none", "date": None}, "next_action": "wait",
            "status": "open", "issues": [], "production_at": None, "asked": "x", "request_date": "2026-10-30",
            "sources": [], **kw}


def put(path, doc, raw=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(raw if raw is not None else json.dumps(doc))
    os.chmod(path, 0o600)


def register(rows):
    return {"schema": "records-request-register-v1", "as_of": TODAY.isoformat(), "requests": rows, "limits": []}


def settings_doc(**agencies):
    return {"schema": fc.SETTINGS_SCHEMA, "agencies": {k: {"autonomy": v} for k, v in agencies.items()}}


def build(project, rows, manual=(), links=(), drop=()):
    out = project / "run-outputs" / RUN
    docs = {"outcomes/timeline.json": tl.build_timeline(register(rows), {"items": []}, [], [], list(manual), run_id=RUN),
            "outcomes/release-links.json": {"schema": "records-release-links-v1", "run_id": RUN, "links": list(links)},
            fc.REGISTER_NAME: register(rows)}
    for name, doc in docs.items():
        if name not in drop:
            put(out / name, doc)
    put(project / fc.SETTINGS_FILE, settings_doc(**{"alpha-pd": "draft", "beta-so": "off"}))


def link(day, basis="stated_date", inferred=False, host="files.example.test"):
    expiry = {"date": day, "basis": basis, "year_inferred": inferred} if day else {}
    return {"link_id": "L" * 64, "host": host, "platform": "x", "url_redacted": "https://files.example.test/" + SENTINEL,
            "agency_ids": ["alpha-pd"], "sources": [], "expiry": expiry, "expiry_state": "stated" if day else "none"}


def manual(event, request, kind, day, new, agency="alpha-pd"):
    return {"event_id": event, "agency_id": agency, "request_id": request, "type": kind, "date": day, "actor": "G",
            "summary": SENTINEL, "new_date": new}


def stub(reg, rows=(), settings=None):
    return {"run_id": RUN, "now": NOW, "timeline": {"state": "ok", "doc": {"requests": []}},
            "links": {"state": "ok", "doc": {"links": []}}, "public": {"state": "ok", "lines": []},
            "packets": {"state": "ok", "rows": []}, "queue": {"state": "ok", "rows": list(rows)},
            "followup": {"state": "ok", "register": reg, "settings": settings or fc.load_settings(Path("/nonexistent-x"))}}


def with_settings(project):
    """The reminder settings are never in a copy. This patch gives them to the Calendar's model, for the pages and dates that need them."""
    real = cc.load

    def load(*args, **kw):
        model = real(*args, **kw)
        if model["followup"].get("code") == "settings_not_known":
            model["followup"] = {"state": "ok", "register": model["followup"]["register"], "settings": fc.load_settings(project)}
        return model
    return mock.patch.object(cc, "load", load)


def snapshot(root):
    return {str(p): p.read_bytes() for p in sorted(Path(root).rglob("*")) if p.is_file() and not p.name.endswith(".lock")}


class Calendar(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.project = Path(tmp.name)
        self.enterContext(with_settings(self.project))

    def model(self, rows, **kw):
        build(self.project, rows, **kw)
        return cc.load(**exported(self, self.project, RUN, NOW))

    def test_computed_dates_citation_start_ics_and_home(self):
        from campaign_tool import law
        from campaign_tool.records import console_home
        import hashlib
        rows = [row("alpha-pd", "R-1"), row("alpha-pd", "R-2", clock(basis="submission_proxy"))]
        model = self.model(rows, manual=[manual("m1", "R-1", "promised date", "2026-11-01", "2026-11-12")])
        digest = hashlib.sha256(law.package_path("us-ca").read_bytes()).hexdigest()[:12]
        dates = [e for e in cc.entries(model, TODAY) if e["kind"] in ("statutory_due", "extension_limit")]
        self.assertEqual(len(dates), 4)
        for e in dates:
            self.assertEqual(e["basis"], "COMPUTED")
            self.assertEqual(e["source"], "Gov. Code § 7922.535 via law package " + digest)
            self.assertIn("from recorded receipt" if e["request"] == "R-1" else
                          "from send date; receipt not recorded", e["label"])
        self.assertEqual(next(e["basis"] for e in cc.entries(model, TODAY) if e["kind"] == "expected_window"), "DATED")
        text = cc.to_ics(dates, NOW).replace("\r\n ", "")
        self.assertEqual(text.count("(COMPUTED)"), 4)
        self.assertNotRegex(text, r"http|package.json|/home/|jurisdictions/")
        self.assertIn("COMPUTED = date arithmetic from the law package", cc.render(model, TODAY, TODAY.replace(day=1)))
        home = console_home.load(**exported(self, self.project, RUN, NOW))
        page = console_home.render_home(home, "synthetic-token")
        week = page.split('<section id="week">')[1].split("</section>")[0]
        self.assertIn("Answer due · request 1 · worked out from the law", week)  # Home in plain words (AGE-3184)
        self.assertNotIn(digest, page)  # the law package's name stays on the calendar's own details

    def test_a_month_day_says_each_kind_once_with_a_count(self):
        # AGE-3184 census of main 12-17 (throwaway copy, GET only): the month grid's Dec 28 read "Answer due Answer
        # due" for two offices' answer dates. Contract: a day names each kind once, with how many when there are
        # several; a day with one date keeps its plain kind; the list of dates above still has one row per date; every
        # kind has a counted form. Fails if a kind repeats in one day, a lone date gains a count, or a kind is missing.
        rows = [row("alpha-pd", "R-1"), row("beta-so", "R-2"), row("gamma-pd", "R-3", clock(due="2026-11-12",
                                                                                         base_due="2026-11-12"))]
        html = cc.render(self.model(rows), TODAY, date(2026, 11, 1))
        month = html.split('<section id="calendar-month"', 1)[1]
        self.assertIn("<td>9<span>2 answers due</span></td>", month)
        self.assertIn("<td>23<span>3 latest dates if they take more time</span></td>", month)
        self.assertIn("<td>12<span>Answer due</span></td>", month)
        self.assertNotIn("Answer due</span><span>Answer due", month)
        agenda = html.split('<section id="calendar-month"', 1)[0]
        self.assertEqual(agenda.count('<span class="when">Nov 9</span>'), 2)
        self.assertEqual(set(cc.PLURAL_KINDS), set(cc.PLAIN_KINDS))
        self.assertEqual(banned_words(html), [])

    def test_mismatch_missing_package_and_stale_timeline_are_unverified(self):
        from campaign_tool import law
        for failure in ("package", "missing", "stale"):
            with self.subTest(failure=failure):
                model = self.model([row("alpha-pd", "R-1")])
                if failure == "package":
                    package = copy.deepcopy(law.load_package("us-ca"))
                    package["records_law"]["determination_days"] = 11
                    with mock.patch.object(law, "load_package", return_value=package):
                        model = cc.load(**exported(self, self.project, RUN, NOW))
                elif failure == "missing":
                    with mock.patch.object(law, "load_package", side_effect=OSError("missing")):
                        model = cc.load(**exported(self, self.project, RUN, NOW))
                else:
                    model["timeline"]["doc"]["requests"][0]["clocks"]["base_due"] = "2026-11-10"
                dates = [e for e in cc.entries(model, TODAY) if e["kind"] == "statutory_due"]
                self.assertEqual([e["basis"] for e in dates], ["UNVERIFIED"])
                if failure == "missing":
                    self.assertIn("from recorded receipt", dates[0]["label"])
                self.assertIn("(UNVERIFIED)", cc.to_ics(dates, NOW))

    def test_computed_dates_closed_expired_and_duplicate(self):
        rows = [row("alpha-pd", "R-1"), row("alpha-pd", "R-1"),
                row("alpha-pd", "closed", status="closed"),
                row("alpha-pd", "expired", clock(base_due="2026-10-01", extended_due="2026-10-15", due="2026-10-01"))]
        model = self.model(rows)
        dates = [e for e in cc.entries(model, TODAY) if e["kind"] in ("statutory_due", "extension_limit")]
        self.assertEqual([(e["request"], e["basis"]) for e in dates], [("R-1", "COMPUTED"), ("R-1", "COMPUTED")])

    def test_running_request_with_only_due_is_shown_not_dropped(self):
        """A running open request with a valid ``due`` but no base_due/extended_due must not vanish from the calendar or Home."""
        from campaign_tool.records import console_home as home
        due = TODAY + timedelta(days=3)
        rows = [row("beta-so", "R-only-due", clock(base_due=None, extended_due=None, due=due.isoformat()))]
        model = self.model(rows)
        items, notes = cc.build(model, TODAY)
        got = [(e["kind"], e["date"], e["request"]) for e in items if e["request"] == "R-only-due"]
        self.assertEqual(got, [("statutory_due", due, "R-only-due")])
        self.assertFalse([n for n in notes if n.startswith("no clock")])
        page = home.render_home(home.load(**exported(self, self.project, RUN, NOW)), "")
        self.assertNotIn("Nothing due in the next 7 days", page)
        self.assertIn("1 due in the next 7 days", page)
        week = page.split('<section id="week">')[1].split("</section>")[0]
        self.assertIn("Sun, Nov 8 · BETA-SO · Answer due · not yet checked against the law", week)
        self.assertNotIn("R-only-due", week)  # never by its code (AGE-3184), and BETA-SO's only request needs no number
        self.assertNotIn("request 1", week)

    def test_a_request_number_only_when_the_agency_has_more_than_one(self):
        # AGE-3184 live census 12-15: Calendar listed "Aug 10 California Highway Patrol · request 1" for agencies with
        # one request. Fails if an agency's only request gets a number, or one of two loses it. Nearest allowed: two
        # requests at one agency keep "request 1" / "request 2", in either order.
        for rows in ([row("alpha-pd", "R-1"), row("alpha-pd", "R-2"), row("beta-so", "R-9")],
                     [row("beta-so", "R-9"), row("alpha-pd", "R-2"), row("alpha-pd", "R-1")]):
            numbers = cc._request_numbers(self.model(rows))
            self.assertEqual(sorted(set(numbers.values())), [1, 2], numbers)  # each request may have two references
            self.assertEqual({agency for agency, _ in numbers}, {"alpha-pd"})
            page = cc.render(self.model(rows), TODAY, TODAY.replace(day=1))
            self.assertIn("BETA-SO · Answer due", visible_text(page))
            self.assertNotRegex(visible_text(page), r"BETA-SO · [^·]*· request \d")
            self.assertRegex(visible_text(page), r"ALPHA-PD · [^·]*· request [12]")

    def test_each_kind_with_basis_source_and_month_day(self):
        rows = [row("alpha-pd", "R-1"),
                row("beta-so", "R-2", clock(basis="submission_proxy", base_due="2026-11-12", extended_due="2026-11-26",
                                            due="2026-11-12"), name=LONG, request_date="2026-11-02"),
                row("beta-so", "R-3", clock(state="unknown", basis="unknown", base_due=None, extended_due=None, due=None)),
                row("alpha-pd", "R-4", clock(state="past_due_reminder", due="2026-10-20", base_due="2026-10-20",
                                             extended_due="2026-11-03"))]
        notices = [manual("m1", "R-1", "promised date", "2026-11-01", "2026-11-20"),
                   manual("m2", "R-2", "extension notice", "2026-11-02", "2026-11-18", "beta-so"),
                   manual("m3", "R-2", "extension notice", "2026-11-03", "2026-11-25", "beta-so")]
        model = self.model(rows, manual=notices, links=[link("2026-11-17"), link("2026-11-27", inferred=True), link(None)])
        model["public"] = {"state": "ok", "lines": [{"state": "holding", "hold_until": int(datetime(2026, 11, 8, 9, tzinfo=timezone.utc).timestamp()),
                                                     "agency_key": "alpha-pd"}]}
        model["packets"] = {"state": "ok", "rows": [{"kind": "documents", "status": "proposed", "agency_key": "alpha-pd",
                                                      "request_id": "R-1", "expires_at": "2026-11-15T10:00:00Z"}]}
        before = snapshot(self.project)
        with mock.patch.object(fc, "queue_followups", side_effect=AssertionError("must not queue")):
            items, notes = cc.build(model, TODAY)
            html = cc.render(model, TODAY, date(2026, 11, 1))
        self.assertEqual(snapshot(self.project), before)
        got = {(e["kind"], e["date"].isoformat(), e["request"]): e for e in items}
        want = {("statutory_due", "2026-11-09", "R-1"): "COMPUTED", ("extension_limit", "2026-11-23", "R-1"): "COMPUTED",
                ("statutory_due", "2026-11-12", "R-2"): "COMPUTED", ("expected_window", "2026-11-20", "R-1"): "DATED",
                ("expected_window", "2026-11-18", "R-2"): "DATED", ("expected_window", "2026-11-25", "R-2"): "DATED",
                ("overdue", "2026-10-20", "R-4"): "DATED", ("link_expiry", "2026-11-17", ""): "DATED",
                ("link_expiry", "2026-11-27", ""): "INFERRED", ("publication_pending", "2026-11-08", ""): "DATED",
                ("publication_pending", "2026-11-15", "R-1"): "INFERRED", ("followup_draft_due", "2026-11-10", "R-1"): "INFERRED"}
        for key, basis in want.items():
            self.assertIn(key, got)
            self.assertEqual(got[key]["basis"], basis, key)
            self.assertTrue(got[key]["source"], key)
        self.assertFalse([k for k in got if k[2] == "R-3"], "unknown clock yields no entry")
        self.assertIn("no clock: 1 open requests", " ".join(notes))
        # AGE-3184 census 12-16: "no usable date" in plain words, as Home says it.
        self.assertIn('<p role="status" class="diag">We cannot work out when 1 open request is due, so it is not on '
                      'this calendar.</p>', html)
        self.assertNotIn("usable", html.split("<summary>About this data</summary>", 1)[0])
        self.assertNotIn("could not load", html)
        self.assertIn("no stated expiry for 1 release links", " ".join(notes))
        self.assertIn("follow-up drafting is off for this agency", " ".join(notes))
        self.assertRegex(html, r'<td>17<span>Download link expires</span>')
        self.assertRegex(html, r'<td>8<span>Public update decision due</span>')
        self.assertIn("<span>Only a draft. Nothing goes out without your approval.</span>", html)
        self.assertNotIn("draft only, sends after your approval", html)  # the planner's note: said by the line above
        # The one task: the past-due request, with one button to its agency (AGE-3184).
        self.assertIn('<section class="task"><h2>Past due</h2><p>1 date has passed.</p>'
                      '<a class="task-primary" href="/agency?agency=alpha-pd">Open ALPHA-PD</a></section>', html)
        self.assertEqual(html.count('class="task-primary"'), 1)
        self.assertEqual(banned_words(html), [])
        # A request is named by its number on the agency page; its reference code stays in Details (AGE-3184).
        numbers = cc._request_numbers(model)
        # AGE-3184 live census 12-15: under the "Past due" heading a row does not say "Past due" again; the other
        # groups keep each row's kind (the nearest allowed result: a "Today" reminder still says what it is).
        past_due = html.split("<h3>Past due</h3><ul>", 1)[1].split("</ul>", 1)[0]
        self.assertIn('<span>ALPHA-PD · request %d</span>' % numbers[("alpha-pd", "R-4")], past_due)
        self.assertNotIn(cc.PLAIN_KINDS["overdue"], past_due.split("<details", 1)[0])
        self.assertIn('<h3>Today</h3><ul><li><span class="when">Nov 5</span><span>ALPHA-PD · %s · request %d</span>'
                      % (cc.PLAIN_KINDS["followup_draft_due"], numbers[("alpha-pd", "R-4")]), html)
        self.assertIn("<p>Request reference R-4.</p>", html)
        self.assertEqual(cc._request_numbers({**model, "timeline": {"state": "unavailable"}}), {})
        self.model_ics(model)
        agenda = self.assert_calendar_jumps(html)
        self.assertLess(agenda.index("<h3>Past due</h3>"), agenda.index('<span class="when">Oct 20</span>'))
        self.assertLess(agenda.index('<span class="when">Oct 20</span>'), agenda.index("<h3>Coming up</h3>"))
        self.assertLess(agenda.index("<h3>Coming up</h3>"), agenda.index('<span class="when">Nov 9</span>'))
        expiry_rows = re.findall(r'<span class="when">(\w+ \d+)</span><span>[^<]*Download link expires</span>'
                                 r'<details class="tech"><summary>Details</summary>'
                                 r'<p>The download link from files\.example\.test stops working\.</p>'
                                 r'<p>This date is ([^<]*)\.</p></details>', agenda)
        self.assertEqual(expiry_rows, [("Nov 17", "on our records"), ("Nov 27", "an estimate")])
        # AGE-3184 census 12-16: each row's Details box is in words: why the date is there, how sure we are, and the
        # request's reference. No engine notes, capitals codes or where the engine read it.
        boxes = re.findall(r'<details class="tech"><summary>Details</summary>(.*?)</details>', agenda)
        self.assertTrue(boxes)
        for box in boxes:
            for code in ("DATED", "INFERRED", "COMPUTED", "UNVERIFIED", "_date_passed", "Source:", "Date type",
                         "law package", "timeline overdue mark", "register", "journal", "projection"):
                self.assertNotIn(code, box)
        self.assertIn("<p>The date the law sets for their answer has passed.</p><p>This date is on our records.</p>"
                      "<p>Request reference R-4.</p>", agenda)
        self.assertIn("<p>Counted from the day they got our request.</p><p>This date is worked out from the public "
                      "records law (Gov. Code § 7922.535).</p><p>Request reference R-1.</p>", agenda)
        self.assertIn("<p>This is the latest day if they take the 14 extra days the law allows.</p><p>Counted from "
                      "the day they got our request.</p>", agenda)
        self.assertIn("<p>We have no record of the day they got our request.</p><p>This date is worked out from the "
                      "public records law (Gov. Code § 7922.535).</p><p>Request reference R-2.</p>", agenda)
        self.assertIn("<p>This date is an estimate.</p><p>Request reference R-1.</p>", agenda)  # reminder draft

    def test_row_details_say_which_date_passed_and_never_show_an_unknown_note(self):
        """AGE-3184 census 12-16: a passed date the agency gave us read "promised_date_passed: past the statutory date
        on our records" in its Details. Contract: a promised date says it was theirs, the law's date says it was the
        law's; a note this page does not know is left out (never shown as a code); nothing to say means no box."""
        def entry(label, basis, request="R-9", kind="overdue"):
            return {"date": date(2026, 10, 30), "kind": kind, "agency_key": "alpha-pd", "agency": "Alpha PD",
                    "request": request, "label": label, "basis": basis, "source": "timeline overdue mark"}
        promised = cc._agenda_item(entry("promised_date_passed: past the statutory date on our records", "DATED"), {})
        self.assertIn("<details class=\"tech\"><summary>Details</summary><p>The date they gave us has passed.</p>"
                      "<p>This date is on our records.</p><p>Request reference R-9.</p></details>", promised)
        self.assertNotIn("statutory", promised)
        law = cc._agenda_item(entry("statutory_date_passed: past the statutory date on our records", "INFERRED"), {})
        self.assertIn("<p>The date the law sets for their answer has passed.</p><p>This date is an estimate.</p>", law)
        odd = cc._agenda_item(entry("new_mark_kind: something new", "SOMETHING"), {})
        self.assertIn("<summary>Details</summary><p>Request reference R-9.</p></details>", odd)
        for text in (promised, law, odd):
            for code in ("_passed", "new_mark", "SOMETHING", "DATED", "INFERRED", "overdue mark"):
                self.assertNotIn(code, text)
            self.assertEqual(banned_words(text), [])
        bare = cc._agenda_item(entry("status line hold ends (veto window)", "OTHER", request="",
                                     kind="publication_pending"), {})
        self.assertNotIn("<details", bare)
        self.assertNotIn("veto", bare)

    def test_one_request_with_two_passed_dates_says_which_is_which(self):
        """AGE-3184 census of main 12-16: one request whose law date and promised date had both passed was two "Past
        due" rows that read the same ("Oct 16 Sheriff-Coroner · request 2", "Oct 30 Sheriff-Coroner · request 2").
        Contract: those rows each say which date it is; a request with one passed date keeps its short row; a mark
        this page does not know adds nothing. Both mark orders."""
        law = {"kind": "statutory_date_passed", "label": "past the statutory date on our records", "date": "2026-10-16",
               "basis": "inferred"}
        promised = {"kind": "promised_date_passed", "label": "past the statutory date on our records",
                    "date": "2026-10-30", "basis": "recorded"}
        odd = {"kind": "new_mark_kind", "label": "something new", "date": "2026-10-31", "basis": "recorded"}
        for marks in ([law, promised, odd], [odd, promised, law]):
            with self.subTest(order=[m["kind"] for m in marks]):
                model = self.model([row("alpha-pd", "R-1"), row("alpha-pd", "R-2"), row("beta-so", "R-9")])
                for r in model["timeline"]["doc"]["requests"]:
                    r["overdue_marks"] = {"R-1": marks, "R-2": [], "R-9": [dict(law, date="2026-10-20")]}[r["request_id"]]
                numbers = cc._request_numbers(model)
                html = cc.render(model, TODAY, TODAY.replace(day=1))
                past = visible_text(html.split("<h3>Past due</h3>", 1)[1].split("</ul>", 1)[0])
                one = numbers[("alpha-pd", "R-1")]
                self.assertIn("Oct 16 ALPHA-PD · Answer date set by law · request %d" % one, past)
                self.assertIn("Oct 30 ALPHA-PD · Date they gave us · request %d" % one, past)
                self.assertIn("Oct 31 ALPHA-PD · request %d" % one, past)  # unknown mark: no guess, no code
                self.assertIn("Oct 20 BETA-SO Oct 30", past)  # its only passed date: nothing to tell apart
                self.assertNotIn("new_mark", html.split('class="run-details"', 1)[0])
                self.assertEqual(banned_words(html), [])

    def assert_calendar_jumps(self, html):
        # C1: a phone user can reach the month grid and get back to the dates without scrolling,
        # even if an empty list would otherwise omit its destination. The list of dates now comes first.
        self.assertIn('<a href="#calendar-month">Month view</a>', html)
        self.assertIn('<a href="#calendar-agenda">Back to the list of dates</a>', html)
        for target in ("calendar-month", "calendar-agenda"):
            self.assertEqual(html.count(f'id="{target}"'), 1, target)
        agenda, month = html.split('<section id="calendar-month"', 1)
        self.assertRegex(agenda, r'<section id="calendar-agenda"[^>]* aria-label="Calendar agenda"')
        self.assertRegex(month, r'^[^>]* aria-label="Month grid"')
        self.assertRegex(agenda, r'/calendar\?month=[^\n]*\n<section id="calendar-agenda"')
        self.assertIn("<table", month)
        self.assertRegex(agenda, r'<h2>Dates</h2><p><a href="#calendar-month">')
        self.assertRegex(month, r'<h2>Month view</h2><p><a href="#calendar-agenda">')
        return agenda.split('<section id="calendar-agenda"', 1)[1]

    def test_agenda_jumps_in_empty_month(self):
        html = cc.render(self.model([]), TODAY, date(2026, 12, 1))
        self.assertIn("<caption>December 2026</caption>", html)
        self.assertIn("Nothing dated in this window.", html)
        self.assertIn('<section class="task"><h2>Nothing coming up</h2>', html)
        self.assertNotIn('class="task-primary"', html)
        self.assertEqual(banned_words(html), [])
        self.assert_calendar_jumps(html)

    def test_reminder_plan_that_fails_mid_read_is_shown_and_never_complete(self):
        """RETURN #2280 at 3fde5c60: the follow-up projection staged a date, then raised; its source still said ok, so
        the failure note sat in the folded Run details and the task box said "Nothing coming up"."""
        model = self.model([])
        model["followup"] = dict(model.get("followup") or {}, state="ok")

        def fails_after_staging(model, today, add, notes):
            add(TODAY + timedelta(days=3), "followup_draft_due", "alpha-pd", "ALPHA-PD", "R-1", "staged", "INFERRED",
                "planner")
            raise ValueError("register_invalid")
        with mock.patch.object(cc, "_projection", fails_after_staging):
            html = cc.render(model, TODAY, TODAY.replace(day=1))
        shown = visible_text(html.split('class="run-details"', 1)[0])
        self.assertIn("We could not load the reminder plans, so some dates may be missing.", shown)
        self.assertIn("Nothing we could load No dates ahead among the ones we could load.", shown)
        self.assertNotIn("Nothing coming up", html)
        self.assertNotIn("Reminder draft due", shown)  # the half-read plan adds no date
        self.assertEqual(banned_words(html), [])

    def model_ics(self, model):
        items = cc.entries(model, TODAY)
        text = cc.to_ics(items, NOW)
        self.assertTrue(text.endswith("\r\n") and "\n" not in text.replace("\r\n", ""))
        physical = text.split("\r\n")[:-1]
        self.assertTrue(all(len(p.encode()) <= 75 for p in physical))
        lines = []
        for p in physical:
            lines.append(lines.pop() + p[1:] if p.startswith(" ") else p)
        self.assertEqual([lines.count(x) for x in ("BEGIN:VCALENDAR", "VERSION:2.0")], [1, 1])
        self.assertEqual(sum(1 for x in lines if x.startswith("PRODID:")), 1)
        events = [[] for x in lines if x == "BEGIN:VEVENT"]
        self.assertEqual(len(events), len(items))
        idx = -1
        for x in lines:
            idx += x == "BEGIN:VEVENT"
            if idx >= 0 and ":" in x and x not in ("BEGIN:VEVENT", "END:VEVENT", "END:VCALENDAR"):
                events[idx].append(x)
        for ev in events:
            names = [x.split(":", 1)[0] for x in ev]
            self.assertEqual(sorted(names), sorted(["UID", "DTSTAMP", "DTSTART;VALUE=DATE", "SUMMARY", "DESCRIPTION"]))
            value = {x.split(":", 1)[0]: x.split(":", 1)[1] for x in ev}
            self.assertRegex(value["UID"], r"^[0-9a-f]{32}@calendar\.deflock\.invalid$")
            self.assertEqual(value["DTSTAMP"], "20261105T183005Z")
            self.assertRegex(value["DTSTART;VALUE=DATE"], r"^\d{8}$")
            for field in ("SUMMARY", "DESCRIPTION"):
                self.assertNotRegex(value[field], r"@|http|[0-9a-f]{32}")
                self.assertNotIn(SENTINEL, value[field])
        self.assertEqual(len({e[0] for e in events}), len(events), "UIDs are unique")
        self.assertNotRegex(text, r"http|[0-9a-f]{64}")
        self.assertNotIn(SENTINEL, text)
        self.assertEqual(text.count("@"), len(items))
        self.assertIn("é", text.replace("\r\n ", ""))

    def test_followup_projection_matches_planner(self):
        d = lambda n: (TODAY + timedelta(days=n)).isoformat()
        e = row("alpha-pd", "E", clock(due=d(5)))
        e2 = row("alpha-pd", "E2", clock(state="determined", determination_at="2026-11-01", due=d(5)),
                 promised={"state": "upcoming", "date": d(7)})
        c = row("alpha-pd", "C", clock(due=d(5)), status="closed")
        dd = row("alpha-pd", "D", clock(state="determined", determination_at="2026-10-30", due="2026-10-20"))
        i = row("alpha-pd", "I", clock(due=d(5)), issues=["determination_date_inconsistent"])
        o = row("beta-so", "O", clock(due=d(5)))
        n = row("alpha-pd", "N", clock(state="past_due_reminder", due="2026-10-20"))
        reg = register([e, e2, c, dd, i, o, n])
        settings = {"invalid": False, "default": {"autonomy": "off", "notice_after_days": 10, "silence_after_days": 0},
                    "agencies": {"alpha-pd": {"autonomy": "draft", "notice_after_days": 10, "silence_after_days": 0}}}
        approved = {"id": "q1", "item_id": fc.item_id("alpha-pd", "N", "determination", "2026-10-20"), "kind": "reminder-no-response",
                    "agency_id": "alpha-pd", "request_id": "N", "status": "approved", "updated_at": d(-3) + "T12:00:00Z"}
        items, notes = cc.build(stub(reg, [approved], settings), TODAY)
        got = sorted((x["request"], x["date"].isoformat(), x["label"].split(" ")[0]) for x in items if x["kind"] == "followup_draft_due")
        probe = copy.deepcopy(e)
        probe["deadline"]["state"], probe["promised"] = "past_due_reminder", {"state": "none", "date": None}
        direct = fc.plan({**reg, "requests": [probe]}, settings, [], as_of=d(6))
        self.assertEqual([c["kind"] for c in direct], ["reminder-no-response"])
        probe2 = copy.deepcopy(e2)
        probe2["promised"]["state"], probe2["deadline"]["state"] = "passed", "running"
        direct2 = fc.plan({**reg, "requests": [probe2]}, settings, [], as_of=d(8))
        self.assertEqual([c["kind"] for c in direct2], ["reminder-promised-date"])
        self.assertEqual(got, [("E", d(6), "reminder-no-response"), ("E2", d(8), "reminder-promised-date"),
                               ("N", d(7), fc.NOTICE)])
        text = " ".join(notes)
        self.assertIn("no follow-up projected for 3 requests", text)
        self.assertIn("follow-up drafting is off for this agency: BETA-SO", text)
        self.assertNotRegex(json.dumps([x["label"] for x in items], default=str), r"\bsent\b|goes out")

    def test_projected_reminders_keep_the_planners_full_register_identity(self):
        settings = fc._off()
        settings["default"]["autonomy"] = "draft"
        for day, state, due in ((TODAY, "past_due_reminder", "2026-11-02"),
                                (date(2026, 11, 10), "running", "2026-11-09")):
            deadline = clock(state=state, due=due)
            one, two, other_office = ("alpha-pd", "R-1"), ("alpha-pd", "R-2"), ("beta-so", "R-1")
            first, second, separate = (row(*key, deadline) for key in (one, two, other_office))
            cases = (
                ("lone", [first], [one]),
                ("distinct", [first, second], [one, two]),
                ("duplicate", [first, dict(first)], []),
                ("crossed", [first, dict(second, request_id="L-R-1")], []),
                ("other office", [first, separate], [one, other_office]),
                ("identical aliases on one row", [dict(first, ledger_request_id="R-1")], [one]),
                ("independent third row", [first, dict(first), second], [two]),
                ("independent row first", [second, dict(first), first], [two]),
                ("unlinked in another office", [first, dict(separate, ledger_request_id=None)], [one]),
                ("unlinked row first", [dict(separate, ledger_request_id=None), first], [one]),
                ("closed neighbour still conflicts", [first, dict(second, ledger_request_id="L-R-1", status="closed")], []),
            )
            for name, requests, expected in cases:
                with self.subTest(name=name, day=day):
                    reg = register(requests)
                    model = stub(reg, settings=settings)
                    model["timeline"]["doc"] = tl.build_timeline(reg, None, [], [], [], run_id=RUN)
                    model["links"]["doc"]["links"] = [link("2026-11-17")]
                    before = copy.deepcopy(model)
                    passed = [dict(r, deadline=dict(r["deadline"], state="past_due_reminder")) for r in requests]
                    planned = fc.plan(dict(reg, requests=passed), settings, [], as_of=day.isoformat())
                    self.assertCountEqual([(c["agency_key"], c["request_id"]) for c in planned], expected)
                    items, notes = cc.build(model, TODAY)
                    self.assertEqual(model, before)
                    self.assertFalse(any(n.startswith("follow-up projection: unavailable") for n in notes))
                    reminders = [e for e in items if e["kind"] == "followup_draft_due"]
                    self.assertCountEqual([(e["agency_key"], e["request"], e["date"]) for e in reminders],
                                          [(agency, req, day) for agency, req in expected])
                    without = dict(model, followup={"state": "unavailable"})
                    self.assertEqual([e for e in items if e["kind"] != "followup_draft_due"], cc.entries(without, TODAY))

    def test_projection_uses_effective_manual_closure_for_the_same_request(self):
        today = date(2030, 1, 27)
        due = clock(base_due="2030-02-02", extended_due="2030-02-16", due="2030-02-02")
        target = row("alpha-pd", "R-1", due)
        others = [row("alpha-pd", "R-2", due), row("beta-so", "R-1", due)]
        settings = {"invalid": False, "default": {"autonomy": "draft", "notice_after_days": 10,
                                                 "silence_after_days": 0}, "agencies": {}}
        closure = manual("close", "L-R-1", "closed", "2030-01-22", None)
        correction = dict(manual("correction", "R-1", "determination", "2030-01-23", None), corrects="close")
        cases = (
            ("open", [], "open", None),
            ("registered closure", [], "closed", ("alpha-pd", "R-1")),
            ("ledger ID", [closure], "open", ("alpha-pd", "R-1")),
            ("external reference", [dict(closure, request_id="R-1")], "open", ("alpha-pd", "R-1")),
            ("same day", [dict(closure, date=today.isoformat())], "open", ("alpha-pd", "R-1")),
            ("another request", [dict(closure, request_id="R-2")], "open", ("alpha-pd", "R-2")),
            ("another office", [dict(closure, agency_id="beta-so")], "open", ("beta-so", "R-1")),
            ("corrected across references", [closure, correction], "open", None),
            ("future correction", [closure, dict(correction, date="2030-02-01")], "open", ("alpha-pd", "R-1")),
            ("future closure before reminder", [dict(closure, date="2030-02-01")], "open", None),
        )
        identities = {(r["agency_key"], r["request_id"]) for r in [target, *others]}
        for name, events, status, hidden in cases:
            with self.subTest(name=name):
                # The cached timeline's closed flag can lag today's dated manual event.
                reg = dict(register([dict(target, status=status), *others]), as_of="2030-01-26")
                model = stub(reg, settings=settings)
                model["timeline"]["doc"] = tl.build_timeline(reg, None, [], [], events, run_id=RUN)
                model["links"]["doc"]["links"] = [link("2030-02-05")]
                before = copy.deepcopy(model)
                with mock.patch.object(fc, "queue_followups", side_effect=AssertionError("must not queue")):
                    items, _ = cc.build(model, today)
                self.assertEqual(model, before)
                self.assertEqual([e["date"] for e in items if e["kind"] == "link_expiry"], [date(2030, 2, 5)])
                reminders = [(e["agency_key"], e["request"], e["date"]) for e in items if e["kind"] == "followup_draft_due"]
                self.assertCountEqual(reminders, [(agency, req, date(2030, 2, 3)) for agency, req in identities - {hidden}])

    def test_pending_draft_is_awaiting_approval(self):
        e = row("alpha-pd", "E", clock(state="past_due_reminder", due="2026-10-20"))
        ident = fc.item_id("alpha-pd", "E", "determination", "2026-10-20")
        queue = [{"id": "q", "item_id": ident, "kind": "reminder-no-response", "agency_id": "alpha-pd", "request_id": "E",
                  "status": "pending", "updated_at": "2026-11-05T00:00:00Z"}]
        settings = {"invalid": False, "default": {"autonomy": "draft", "notice_after_days": 10, "silence_after_days": 0}, "agencies": {}}
        items = cc.entries(stub(register([e]), queue, settings), TODAY)
        self.assertEqual([(x["date"], "awaiting your approval (Home)" in x["label"]) for x in items], [(TODAY, True)])

    def test_a_signed_packet_is_not_a_decision_due(self):
        # AGE-3184 (sibling of the Public updates fix): the packet reader also lists packets G already signed. The
        # calendar showed each one as "Public update decision due" on its expiry day. Fails if a signed packet, or
        # one whose decision is saved, gets a date. Nearest allowed: a proposed packet and one whose saved decision
        # was refused still get theirs, mixed with the others in both orders.
        def packet(ident, status, day, note=None):
            row = {"id": ident, "status": status, "kind": "site_update", "agency_key": "alpha-pd",
                   "request_id": "R-%s" % ident, "expires_at": "2026-11-%02dT10:00:00Z" % day}
            return row | ({"pending_apply": note} if note else {})

        signed, saved = packet("1", "approved", 10), packet("2", "proposed", 11, "saved for the next update")
        waiting = [packet("3", "proposed", 12), packet("4", "proposed", 13, "not applied: stale revision")]
        for rows in ([signed, saved] + waiting, waiting[::-1] + [saved, signed]):
            model = stub(register([]))
            model["packets"] = {"state": "ok", "rows": rows}
            got = sorted((e["date"].day, e["request"]) for e in cc.entries(model, TODAY)
                         if e["kind"] == "publication_pending")
            self.assertEqual(got, [(12, "R-3"), (13, "R-4")])

    def test_unavailable_sources_are_named_and_others_listed(self):
        rows = [row("alpha-pd", "R-1")]
        model = self.model(rows, links=[link("2026-11-17")], drop=("outcomes/timeline.json", "outcomes/release-links.json"))
        items, notes = cc.build(model, TODAY)
        text = " ".join(notes)
        self.assertIn("timeline: unavailable", text)
        self.assertIn("release links: unavailable", text)
        self.assertEqual([x["kind"] for x in items], ["followup_draft_due"])
        model = self.model(rows, links=[link("2026-11-17")])
        put(self.project / "run-outputs" / RUN / fc.REGISTER_NAME, None, raw="{broken")
        items, notes = cc.build(cc.load(**exported(self, self.project, RUN, NOW)), TODAY)
        self.assertIn("follow-up projection: unavailable (register_unreadable)", notes)
        self.assertIn("link_expiry", [x["kind"] for x in items])
        model = self.model(rows)
        project = {"project": str(self.project), "run_id": RUN, "now": NOW, "source": cc._project_source(str(self.project))}  # as `records calendar`
        self.assertEqual(cc.load(**project)["followup"], model["followup"])
        put(self.project / fc.SETTINGS_FILE, None, raw="{broken")
        self.assertIn("follow-up projection: unavailable (settings_invalid)", cc.build(cc.load(**project), TODAY)[1])
        # packets: an absent journal is empty, a corrupt one is unavailable
        self.assertEqual(model["packets"], {"state": "ok", "rows": []})
        self.assertFalse([n for n in cc.build(model, TODAY)[1] if n.startswith("public packets")])
        (self.project / "public-packets.jsonl").write_text("not json\n")
        bad = cc.load(**exported(self, self.project, RUN, NOW))
        self.assertEqual(bad["packets"]["state"], "unavailable")
        self.assertTrue([n for n in cc.build(bad, TODAY)[1] if n.startswith("public packets: unavailable")])

    def test_month_parameter_and_cli_ics(self):
        self.assertEqual(cc._month("2026-12", TODAY), date(2026, 12, 1))
        for bad in ("2026-13", "26-1", "x", "2026-1"):
            self.assertIsNone(cc._month(bad, TODAY))
        self.model([row("alpha-pd", "R-1")])
        out = self.project / "cal.ics"
        with mock.patch("sys.argv", ["records calendar", "--project", str(self.project), "--run-id", RUN, "--ics", str(out)]):
            self.assertEqual(cc.main(), 0)
        self.assertTrue(out.read_bytes().startswith(b"BEGIN:VCALENDAR\r\n"))
        self.assertEqual(oct(out.stat().st_mode & 0o777), "0o600")


    def test_malformed_register_rows_degrade_only_followup(self):
        rows = [row("alpha-pd", "R-1")]
        self.model(rows, links=[link("2026-11-17")])
        for bad in ("junk", {"agency_key": "alpha-pd"}, {**rows[0], "deadline": "oops"}, {**rows[0], "request_id": 7}):
            put(self.project / "run-outputs" / RUN / fc.REGISTER_NAME, register(rows + [bad]))
            items, notes = cc.build(cc.load(**exported(self, self.project, RUN, NOW)), TODAY)
            self.assertIn("follow-up projection: unavailable (register_invalid)", notes)
            self.assertIn("link_expiry", [x["kind"] for x in items])
        # a row that passes the shape check but still breaks the planner must not crash or leak partial entries
        broken = {**rows[0], "deadline": {"state": "running", "due": "9999-12-31"}}
        put(self.project / "run-outputs" / RUN / fc.REGISTER_NAME, register([rows[0], broken]))
        items, notes = cc.build(cc.load(**exported(self, self.project, RUN, NOW)), TODAY)
        self.assertIn("link_expiry", [x["kind"] for x in items])

    def test_ics_has_no_paths_and_folds_to_75_octets(self):
        e = {"date": TODAY, "kind": "overdue", "agency_key": "k", "request": "R-1 /home/u/records/x.pdf C:\\data\\a.txt ~/p",
             "agency": "City/County PD ./rel/file.csv private/report.parquet private.docs/report.csv", "label": "l", "basis": "DATED",
             "source": "see /var/lib/deflock/run/out.json and ../up/x.tsv data/report.markdown archive.v2/notes.txt " + "é" * 120}
        text = cc.to_ics([e], NOW)
        for frag in ("/home", "/var", "C:", "x.pdf", "out.json", "report.parquet", "report.markdown", "../", "~/", "file.csv", "private.docs", "archive.v2", "notes.txt"):
            self.assertNotIn(frag, text)
        self.assertIn("City/County PD", text.replace("\r\n ", ""))
        for line in text.split("\r\n"):
            self.assertLessEqual(len(line.encode("utf-8")), 75, line)
        self.assertEqual(cc._fold("a" * 74 + "é" * 40).split("\r\n ")[-1].encode().__len__() <= 74, True)
        for n in range(70, 240):
            for ch in ("a", "é", "€"):
                for ln in cc._fold("X" + ch * n).split("\r\n"):
                    self.assertLessEqual(len(ln.encode("utf-8")), 75)

    def engine_row(self, status="pending", **kw):
        return {"id": "engine-1", "item_id": "route:synthetic", "kind": "followup-playbook",
                "agency_id": "alpha-pd", "request_id": "R-1", "status": status, "revision": 2,
                "source_run_id": "route_run", "body": SENTINEL,
                "evidence": {"pattern": "partial", "planned_send_date": "2026-11-12",
                             "private_body": SENTINEL, "url": "https://example.test/" + SENTINEL}, **kw}

    def test_engine_planned_dates_labels_privacy_and_queue_preserved(self):
        from campaign_tool.records import approval_queue as aq
        self.model([])
        for status, day in (("pending", "2026-11-12"), ("approved", "2026-11-13"), ("rejected", "2026-11-14")):
            q = self.engine_row(status)
            aq.add_draft(self.project, **{k: q[k] for k in
                         ("kind", "agency_id", "request_id", "body", "source_run_id")},
                         item_id="route:" + status, evidence={**q["evidence"], "planned_send_date": day})
        model = cc.load(**exported(self, self.project, RUN, NOW))
        for q in model["queue"]["rows"]:
            q["status"] = q["item_id"].split(":")[1]
        before = snapshot(self.project)
        items = cc.entries(model, TODAY)
        self.assertEqual([(e["date"].isoformat(), e["label"]) for e in items], [
            ("2026-11-12", "partial follow-up: awaiting your approval (Home)"),
            ("2026-11-13", "partial follow-up: approved; sending is yours (send not tracked)")])
        self.assertTrue(all(e["basis"] == "INFERRED" and
                            e["source"] == "follow-up engine route (run route_run)" for e in items))
        html, ics = cc.render(model, TODAY, TODAY.replace(day=1)), cc.to_ics(items, NOW)
        self.assertNotIn("awaiting your approval (Home)", html)  # the engine's note: the lines below say it in words
        self.assertNotIn("approved; sending is yours", html)
        self.assertIn("<span>Waiting for your approval.</span>", html)
        # RETURN #2530: sends are not tracked here, so the approved one says an earlier send cannot be seen.
        self.assertIn("<span>Approved. You send it yourself. We cannot tell here if it already went out. Check before "
                      "you send.</span>", html)
        self.assertNotIn("<span>Approved. You send it yourself.</span>", html)
        self.assertEqual(banned_words(html), [])
        self.assertEqual(ics.count("BEGIN:VEVENT"), 2)
        self.assertIn("DTSTART;VALUE=DATE:20261112", ics)
        self.assertIn("DTSTART;VALUE=DATE:20261113", ics)
        for text in (html, ics):
            self.assertNotIn(SENTINEL, text)
            self.assertNotIn("https://example.test/", text)
        self.assertEqual(snapshot(self.project), before)

    def test_engine_exclusions_duplicates_stale_revisions_and_delivery_states(self):
        q = self.engine_row("approved")
        model = stub(register([]), [q, copy.deepcopy(q)])
        for revision, state, count in ((2, "sent", 0), (1, "sent", 1), (2, "failed", 1),
                                       (2, "unknown", 1), (2, "attempt", 1)):
            with self.subTest(revision=revision, state=state):
                model["sends"] = {"state": "ok", "rows": [{"queue_id": q["id"], "revision": revision, "state": state}]}
                items = cc.entries(model, TODAY)
                self.assertEqual(len(items), count)
                if items:
                    self.assertIn("approved; sending is yours (%s)" % (
                        "delivery unresolved; reconcile in the outbox before any retry" if state in ("unknown", "attempt")
                        else "send not tracked"), items[0]["label"])
                self.assertEqual(cc.to_ics(items, NOW).count("BEGIN:VEVENT"), count)
        for status in ("rejected", "cancelled", "expired"):
            self.assertEqual(cc.entries(stub(register([]), [self.engine_row(status)]), TODAY), [])
        for day in (None, "bad", "2026-02-30", "2026-11-04", "2027-11-12"):
            bad = self.engine_row(evidence={"pattern": "partial", "planned_send_date": day})
            self.assertEqual(cc.entries(stub(register([]), [bad]), TODAY), [])
        self.assertEqual(cc.entries(stub(register([]), [self.engine_row(kind="first-request")]), TODAY), [])

    def test_unresolved_delivery_is_said_not_a_plain_send_prompt(self):
        # AGE-3184 self-review: an approved follow-up whose earlier send is unknown or mid-attempt must not read as
        # "You send it yourself"; the planner's do-not-retry warning has to be visible, not only in Details.
        # RETURN #2530: with no such record there is still a doubt (G's own sends are not in it), said on the row.
        q = self.engine_row("approved")
        untracked = "Approved. You send it yourself. We cannot tell here if it already went out. Check before you send."
        for state, unresolved in (("unknown", True), ("attempt", True), ("failed", False)):
            with self.subTest(state=state):
                model = stub(register([]), [q])
                model["sends"] = {"state": "ok", "rows": [{"queue_id": q["id"], "revision": 2, "state": state}]}
                shown = visible_text(cc.render(model, TODAY, TODAY.replace(day=1)))
                warning = ("Approved, but we cannot tell if it already went out. Do not send it again until someone "
                           "checks what happened.")
                self.assertEqual(warning in shown, unresolved)
                self.assertNotIn("sent mail", shown.lower())  # our sends leave no copy there: never point at it
                self.assertEqual(untracked in shown, not unresolved)
                self.assertEqual("Approved. You send it yourself." in shown, not unresolved)

    def test_next_date_button_opens_the_named_entry_only(self):
        # AGE-3184 self-review: the box names the next date; its button must open that entry's agency, never a later
        # one. A meeting has no agency page, so a meeting first means no button.
        def entry(day, kind, key, name):
            return {"date": day, "kind": kind, "agency_key": key, "agency": name, "request": "", "label": "",
                    "basis": "DATED", "source": ""}

        meeting = entry(date(2026, 12, 14), "meeting", "council", "City Council")
        due = entry(date(2026, 12, 15), "statutory_due", "sheriff", "County Sheriff")
        box = cc._task(([], [], [meeting, due], []), {"sheriff"})
        self.assertIn("Dec 14: Meeting, City Council.", box)
        self.assertNotIn("task-primary", box)
        box = cc._task(([], [], [due, meeting], []), {"sheriff"})
        self.assertIn('<a class="task-primary" href="/agency?agency=sheriff">Open County Sheriff</a>', box)

    def test_engine_send_source_loading_and_fail_closed(self):
        self.model([])
        with mock.patch.object(console_snapshot.SnapshotSource, "send_results", return_value=[]) as results:
            cc.load(**exported(self, self.project, RUN, NOW))
            results.assert_called_with()
        with mock.patch.object(console_snapshot.SnapshotSource, "send_results", side_effect=cc.mail_send.MailSendError("send_io")):
            self.assertEqual(cc.load(**exported(self, self.project, RUN, NOW))["sends"], {"state": "unavailable", "code": "send_io"})
        copied = mock.Mock(snapshot=True)
        copied.send_results.return_value = [{"queue_id": "q", "revision": 1, "state": "sent"}]
        self.assertEqual(cc.sends_model(copied), {"state": "ok", "rows": copied.send_results.return_value})
        for error, code in ((cc.mail_send.MailSendError("console_model_missing"), "console_model_missing"),
                            (OSError("unreadable"), "sends_unreadable")):
            copied.send_results.side_effect = error
            self.assertEqual(cc.sends_model(copied), {"state": "unavailable", "code": code})
        model = cc.load(**exported(self, self.project, RUN, NOW))
        model["sends"] = cc.sends_model(copied)
        model["queue"]["rows"] = [self.engine_row("approved"), self.engine_row(request_id="R-2")]
        items, notes = cc.build(model, TODAY)
        self.assertEqual([e["request"] for e in items], ["R-2"])
        self.assertIn("follow-up planned sends: unavailable (sends_unreadable)", notes)
        model["queue"] = {"state": "unavailable"}
        self.assertEqual(cc.entries(model, TODAY), [])

    def test_a_project_that_never_logged_a_send_is_not_called_unreadable(self):
        for folder in (False, True):  # neither approvals/ nor the log; then approvals/ without the log
            with self.subTest(approvals=folder):
                if folder:
                    (self.project / "approvals").mkdir(mode=0o700)
                model = self.model([])
                self.assertEqual(model["sends"], {"state": "ok", "rows": []})
                self.assertFalse([n for n in cc.build(model, TODAY)[1] if "planned sends" in n])
                self.assertNotIn("sent emails", cc.render(model, TODAY, TODAY.replace(day=1)))

    def test_boundary_months_are_rejected(self):
        for bad in ("0000-01", "0001-01", "9999-12", "2201-01", "1899-12"):
            self.assertIsNone(cc._month(bad, TODAY), bad)
        for good in ("1900-01", "2200-12"):
            first = cc._month(good, TODAY)
            self.assertTrue(cc.render(stub(register([])), TODAY, first))


    def meeting(self, ident="legistar-alpha-1", **kw):
        return {"id": ident, "body": "Alpha Council Département", "agenda_item": SENTINEL,
                "starts_at": "2026-11-12T18:00:00-08:00", "time_known": True,
                "source": "legistar", "status": "scheduled", "matched_terms": ["flock"],
                "agenda_url": "https://agenda.example.test/" + SENTINEL, **kw}

    def meetings_model(self, scan, manual=()):
        self.model([])
        campaign = self.project / "campaign"
        put(campaign / "kit/meetings.json", {"schema_version": 1, "generated": "2026-11-05T12:00:00Z",
                                           "meetings": scan})
        put(campaign / "kit/meetings-manual.json", {"schema_version": 1, "meetings": list(manual)})
        return campaign, cc.load(**exported(self, self.project, RUN, NOW), meetings_dir=campaign)

    def test_meetings_scheduled_cancelled_manual_staged_and_ics(self):
        scan = [self.meeting(), self.meeting("legistar-alpha-2", status="cancelled", time_known=False)]
        manual = [self.meeting("manual-alpha", source="manual", starts_at="2026-11-13T00:00:00-08:00")]
        campaign, _ = self.meetings_model(scan, manual)
        put(campaign / "content/meetings/legistar-alpha-1.json", {"synthetic": True})
        before = snapshot(self.project)
        model = cc.load(**exported(self, self.project, RUN, NOW), meetings_dir=campaign)
        items, notes = cc.build(model, TODAY)
        self.assertEqual(len(items), 3)
        self.assertEqual(notes, [])
        self.assertTrue(all(e["kind"] == "meeting" and e["basis"] == "DATED" for e in items))
        html = cc.render(model, TODAY, TODAY.replace(day=1))
        self.assertIn("<p>On the agenda: %s.</p><p>This date is on our records.</p>" % SENTINEL, html)
        self.assertNotIn("keyword lead", html)  # the status line says "Check the official agenda."
        self.assertIn("comment kit staged", items[0]["label"])
        self.assertNotIn("comment kit staged", items[1]["label"])
        self.assertIn("cancelled", items[1]["label"])
        self.assertIn("time unknown", items[1]["label"])
        self.assertIn("legistar agenda via kit/meetings.json (generated 2026-11-05)", [e["source"] for e in items])
        self.assertIn("manual agenda via kit/meetings-manual.json (generated unknown)", [e["source"] for e in items])
        self.assertNotIn("kit/meetings", html)  # where the engine read it is not G's business on this page
        self.assertIn("<span>Comment kit ready. Check the official agenda.</span>", html)
        self.assertIn("<span>Cancelled. Time not known. Check the official agenda.</span>", html)
        self.assertNotIn('class="task-primary"', html)  # a meeting has no agency page to open
        self.assertEqual(banned_words(html), [])
        self.model_ics(model)
        ics = cc.to_ics(items, NOW).replace("\r\n ", "")
        self.assertEqual(ics.count("SUMMARY:Meeting: Alpha Council Département (DATED)"), 3)
        for private in ("agenda.example.test", "legistar-alpha", "manual-alpha", SENTINEL):
            self.assertNotIn(private, ics)
        self.assertEqual(snapshot(self.project), before)

    def test_meetings_undated_duplicate_past_expired_and_stale(self):
        first = self.meeting(stale=True)
        scan = [first, copy.deepcopy(first), self.meeting("undated", starts_at=None),
                self.meeting("bad-date", starts_at="2026-02-30"),
                self.meeting("past", starts_at="2026-11-04"), self.meeting("expired", status="expired"),
                self.meeting("unscanned", not_scanned=True)]
        _, model = self.meetings_model(scan)
        items, notes = cc.build(model, TODAY)
        self.assertEqual(len(items), 1)
        self.assertIn("stale source", items[0]["label"])
        self.assertIn("undated meetings skipped: 2 (meetings.json)", notes)
        # RETURN #2280: skipped undated meetings are said up front, not only in the collapsed Run details
        shown = visible_text(cc.render(model, TODAY, TODAY.replace(day=1)).split('class="run-details"', 1)[0])
        self.assertIn("2 meetings have no date, so they are not on this calendar. Check the official agenda.", shown)
        self.assertEqual(cc.to_ics(items, NOW).count("BEGIN:VEVENT"), 1)
        self.assertEqual(len(cc.entries(model, TODAY, since=date(2026, 11, 1))), 2)
        # RETURN #2530: a stale meeting says so on its row (not only in a Details label); a fresh one does not.
        stale_row = cc.render(model, TODAY, TODAY.replace(day=1)).split("<h2>Dates</h2>", 1)[1]
        self.assertIn("The meeting list may be out of date. Check the official agenda.", visible_text(stale_row))
        _, fresh = self.meetings_model([self.meeting()])
        fresh_row = visible_text(cc.render(fresh, TODAY, TODAY.replace(day=1)).split("<h2>Dates</h2>", 1)[1])
        self.assertIn("Check the official agenda.", fresh_row)
        self.assertNotIn("out of date", fresh_row)

    def test_meetings_absent_unreadable_bounded_and_independent(self):
        self.model([])
        self.assertEqual(cc._load_meetings(None), ([], []))
        campaign = self.project / "absent"
        self.assertEqual(cc._load_meetings(campaign), ([], []))
        campaign, _ = self.meetings_model([], [self.meeting("manual-alpha", source="manual")])
        path = campaign / "kit/meetings.json"
        for raw in ("{broken", "[]", json.dumps({"schema_version": 1, "meetings": [self.meeting("manual-alpha"), None]}),
                    " " * (4 * 1024 * 1024 + 1)):
            with self.subTest(raw_size=len(raw)):
                put(path, None, raw=raw)
                model = cc.load(**exported(self, self.project, RUN, NOW), meetings_dir=campaign)
                items, notes = cc.build(model, TODAY)
                self.assertEqual(len(items), 1)
                self.assertIn("unavailable (meetings): meetings.json", notes)
        path.unlink()
        path.symlink_to(campaign / "kit/meetings-manual.json")
        self.assertIn("unavailable (meetings): meetings.json", cc._load_meetings(campaign)[1])
        path.unlink()
        os.mkfifo(path)
        self.assertIn("unavailable (meetings): meetings.json", cc._load_meetings(campaign)[1])
        # AGE-3184 self-review: an unreadable meetings file is said up front, and an empty calendar is not complete.
        path.unlink()
        put(path, None, raw="{broken")
        put(campaign / "kit/meetings-manual.json", {"schema_version": 1, "meetings": []})
        model = cc.load(**exported(self, self.project, RUN, NOW), meetings_dir=campaign)
        shown = visible_text(cc.render(model, TODAY, TODAY.replace(day=1)))
        self.assertIn("We could not load the meeting dates, so some dates may be missing.", shown)
        self.assertIn("Nothing we could load No dates ahead among the ones we could load.", shown)
        self.assertNotIn("Nothing coming up", shown)

    def test_a_meetings_file_must_be_regular_and_at_most_four_mebibytes(self):
        path = self.project / "meetings.json"
        os.mkfifo(path)
        with self.assertRaisesRegex(cc.ManualMeetingError, "must be a regular file"):
            cc._read_bytes(path, "meetings.json")
        path.unlink()
        path.write_bytes(b" " * (4 * 1024 * 1024))
        self.assertEqual(len(cc._read_bytes(path, "meetings.json")), 4 * 1024 * 1024)
        path.write_bytes(b" " * (4 * 1024 * 1024 + 1))
        with self.assertRaisesRegex(cc.ManualMeetingError, "larger than 4 MiB"):
            cc._read_bytes(path, "meetings.json")

    def test_meetings_panel_option_and_route(self):
        from campaign_tool.records import admin_panel
        from tests.records.test_console_copy import served
        campaign, _ = self.meetings_model([self.meeting()])
        with serve_export(self.project, RUN, actor="operator", system=False, meetings_dir=campaign) as server:
            self.assertEqual(server.meetings_dir, campaign)
        # Pin the month the fixture meeting is in; the default month follows the wall clock.
        pages = served(self.project, ["/calendar?month=2026-11", "/calendar.ics"], meetings_dir=campaign)
        self.assertEqual([status for status, _ in pages.values()], [200, 200])
        self.assertIn("On the agenda: %s." % SENTINEL, pages["/calendar?month=2026-11"][1])
        self.assertNotIn(SENTINEL, pages["/calendar.ics"][1])
        with mock.patch.object(admin_panel, "build_server", side_effect=OSError) as build_server:
            self.assertEqual(admin_panel.main(["--export-root", str(self.project), "--run-id", "auto",
                                              "--actor", "operator", "--meetings-dir", str(campaign)]), 1)
            self.assertEqual(build_server.call_args.kwargs["meetings_dir"], str(campaign))


class Command(unittest.TestCase):
    """`records calendar` reads no copy: the letters, those already sent, the update packets and the reminder settings are
    the project's own. The one file it makes is the packets' empty lock file, where a backup left it out: it waits for a writer."""

    def setUp(self):
        self.project = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.lock = self.project / public_packets.LOCK
        build(self.project, [row("alpha-pd", "R-1")])
        self.packet = public_packets.propose(str(self.project), {
            "kind": "site_update", "agency_key": "alpha-pd", "request_id": "R-1", "source": "s", "title": "t", "text": "x",
            "documents": [], "citations": []}, now=NOW.timestamp())

    def said(self):
        before, out = sorted(self.project.rglob("*")), io.StringIO()
        with mock.patch("sys.argv", ["records calendar", "--project", str(self.project), "--run-id", RUN]), redirect_stdout(out), \
                mock.patch.object(cc, "datetime", wraps=datetime) as clock:
            clock.now.return_value = NOW
            self.assertEqual(cc.main(), 0)
        self.assertEqual(sorted(self.project.rglob("*")), sorted({*before, self.lock}))
        return out.getvalue().splitlines()

    def test_it_lists_what_the_project_itself_holds(self):
        for name, day in (("waits", "2026-11-12"), ("is-sent", "2026-11-13")):
            letter = approval_queue.add_draft(self.project, item_id=name, kind="followup-playbook", agency_id="alpha-pd", request_id=name,
                                              body="x", evidence={"pattern": "partial", "planned_send_date": day}, source_run_id=RUN)
        sends = self.project / "approvals" / mail_send.RESULTS
        put(sends, None, raw=json.dumps({"schema": mail_send.SCHEMA, "queue_id": letter["id"], "revision": letter["revision"],
                                         "state": "sent"}) + "\n")
        lines = self.said()
        self.assertEqual([line.split("  ")[:2] for line in lines], [
            ["2026-11-09", "Statutory due"], ["2026-11-10", "Follow-up draft due"], ["2026-11-12", "Follow-up planned send"],
            ["2026-11-19", "Publication step"], ["2026-11-23", "Extension limit"]])
        with public_packets._Locked(str(self.project)), mock.patch("time.monotonic", side_effect=range(0, 10 ** 6, 9)):
            self.assertIn("note: public packets: unavailable (journal_busy)", self.said())
        self.lock.unlink()
        self.assertEqual(self.said(), lines)
        sends.write_text("broken\n")
        self.assertIn("note: follow-up planned sends: unavailable (sends_unreadable)", self.said())

    def test_it_waits_for_a_writer_where_the_lock_file_is_missing(self):
        """The writer takes the lock just after the calendar's first open of a file of the packets, before the calendar holds
        it, and takes the packet back while the calendar waits. Its deadline must not be listed."""
        lines = self.said()
        without = [line for line in lines if "Publication step" not in line]
        self.assertEqual(len(without), len(lines) - 1)
        self.lock.unlink()
        writer, opened, real_open = public_packets._Locked(str(self.project)), [], os.open

        def first_open(path, *args, **kwargs):
            try:
                return real_open(path, *args, **kwargs)
            finally:  # also when the open says that the file is missing
                if not opened and os.path.basename(path) in (public_packets.LOCK, public_packets.JOURNAL):
                    opened.append(path)
                    writer.__enter__()

        def while_it_waits(_seconds):
            writer.append("cancelled", NOW.timestamp(), id=self.packet["id"], revision=self.packet["revision"], actor="ada")
            writer.__exit__()

        with mock.patch("os.open", first_open), mock.patch("time.sleep", while_it_waits):
            self.assertEqual(self.said(), without)


if __name__ == "__main__":
    unittest.main()
