"""GET /timeline: one filtered, paged timeline across agencies, on a synthetic timeline (three invented agencies)."""
import http.client
import io
import json
import re
import tempfile
import threading
import unittest
import urllib.parse
from contextlib import closing
from html import unescape
from pathlib import Path
from unittest.mock import patch

from campaign_tool.records import admin_panel as ap, console_board as cb, console_export, console_layout as layout
from campaign_tool.records.outcomes import timeline as tl
from tests.records.test_console_copy import banned_words
from tests.records.test_console_export import unlock

RUN = "run_1"
ALPHA, BETA, GAMMA = "alpha-pd", "beta-sheriff", "tracker:gamma / coroner"
ROW = re.compile(r'<li class="event".*?</li>')  # one event; its day and date basis sit in data-day / data-basis


def day_of(row):
    return re.search(r'data-day="([^"]*)"', row)[1]


def basis_of(row):
    return re.search(r'data-basis="([^"]*)"', row)[1]


def heading_of(body, row):
    """The day heading a row is listed under (AGE-3184: a day is said once, above its rows)."""
    return re.findall(r'<h2 class="day">(.*?)</h2>', body[:body.index(row)])[-1]


def event(kind, day, summary=None, source="manual", **extra):
    return {"type": kind, "date": day, "summary": summary or kind + " sentence", "source": {"kind": source}, **extra}


def request(key, rid, events, marks=(), name=None):
    return {"agency_key": key, "agency": name or key.upper(), "request_id": rid, "ledger_request_id": "L-" + rid, "stage": "sent",
            "closed": False, "clocks": {}, "extension_chain": {}, "issues": [], "overdue_marks": list(marks),
            "next_action": {"owner": "agency", "action": "wait"}, "events": events}


def write(project, requests):
    path = project / "run-outputs" / RUN / "outcomes" / "timeline.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"schema": tl.SCHEMA, "run_id": RUN, "as_of": "2026-11-05", "requests": requests}))


def mixed():
    """Three agencies, every event kind once, plus a tie, an aware timestamp either side of a Pacific month end,
    a register extension (COMPUTED), a promised date (INFERRED) and an undated extension notice."""
    kinds = list(tl.EVENT_TYPES)
    alpha = [event(k, "2026-10-%02d" % (i + 1)) for i, k in enumerate(kinds[:9])]
    alpha += [event("call", "2026-11-01T05:00:00Z", "late Oct 31 in Pacific"), event("sent", "2026-11-02T03:30:00Z", "evening Nov 1 in Pacific"),
              event("promised date", "2026-11-20", source="register", new_dates=["2026-11-20"])]
    beta = [event(k, "2026-09-%02d" % (i + 1)) for i, k in enumerate(kinds[9:])]
    beta += [event("extension notice", None, "extension recorded (no notice date held)", source="register"),
             event("extension notice", "2026-11-23", "extension limit", source="register")]
    gamma = [event("call", "2026-11-10", "same day"), event("call", "2026-11-10", "same day again")]
    marks = [{"kind": "determination", "label": tl.OVERDUE_LABEL, "date": "2026-10-20", "basis": "recorded_receipt"}]
    return [request(ALPHA, "R-1", alpha, marks), request(BETA, "R-2", beta), request(GAMMA, "R-3", gamma, name="Gamma Coroner")]


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.project = Path(self.tmp.name)

    def serve(self, server):
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(lambda: (server.shutdown(), server.server_close()))
        port = server.server_address[1]

        def get(path):
            with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=5)) as conn:
                conn.putrequest("GET", path, skip_host=True)
                conn.putheader("Host", "127.0.0.1:%d" % port)
                conn.endheaders()
                response = conn.getresponse()
                return response.status, response.read().decode()
        return get

    def live(self):
        return self.serve(ap.build_server(self.project, RUN, actor="op", system=False))

    def rows(self, get, path, status=200):
        code, body = get(path)
        self.assertEqual(code, status, path)
        return ROW.findall(body), body


class TimelinePage(Base):
    def test_timeline_combines_agencies_filters_then_pages(self):
        # Contract: one newest-first list over all agencies; each filter narrows it; unknown input is 400; the
        # filter applies before paging at 25 (PAGE_SIZE). Fails if filters run after paging, or a UTC day shifts a Pacific one.
        write(self.project, mixed())
        get = self.live()
        rows, body = self.rows(get, "/timeline")
        self.assertEqual(len(rows), sum(len(r["events"]) for r in mixed()))
        for kind in tl.EVENT_TYPES:  # every kind in plain words, never its code
            self.assertIn('<span class="what">%s' % ("Draft" if kind == "draft" else cb.EVENT_WORDS[kind]), "".join(rows))
        dates = [day_of(r) for r in rows]
        self.assertEqual(dates, sorted(dates[:-1], reverse=True) + ["undated"])  # newest first, undated last
        evening = next(r for r in rows if "evening Nov 1 in Pacific" in r)
        self.assertEqual(day_of(evening), "2026-11-01")  # 2026-11-02T03:30Z is the evening of 11-01 in Pacific
        self.assertEqual(heading_of(body, evening), '<time datetime="2026-11-01">Nov 1, 2026</time>')
        late = next(r for r in rows if "late Oct 31 in Pacific" in r)
        self.assertEqual(day_of(late), "2026-10-31")
        # A request is named by its number on the agency page, never by its code (AGE-3184, main's copy check); an
        # agency's only request needs no number (live census 12-15: "request 1" after every such agency).
        self.assertIn('<a href="/agency?agency=alpha-pd">ALPHA-PD</a></span>', late)
        same = [r for r in rows if "same day" in r]  # a tie keeps input order
        self.assertEqual([("same day</span>" in r) for r in same], [True, False])
        self.assertIn('href="/agency?agency=tracker%3Agamma%20%2F%20coroner">Gamma Coroner</a>', body)  # encoded key
        # Recorded, stated and computed dates are told apart, in words for G and as a code for checking.
        promised = next(r for r in rows if "They gave a date to reply by" in r and day_of(r) == "2026-11-20")
        self.assertEqual((basis_of(promised), "This is the date they gave.</span>" in promised), ("INFERRED", True))
        computed = next(r for r in rows if day_of(r) == "2026-11-23")
        # RETURN #2286: the tracker holds no notice date; its date is our count of the latest reply date, said so in
        # words, never shown as the event's date or called a new due date. Order and filters still use that day.
        self.assertEqual(basis_of(computed), "COMPUTED")
        self.assertEqual(heading_of(body, computed), "<span>Notice date not known</span>")
        self.assertIn("<span class=\"what\">They said they need more time. By our "
                      "count, the latest reply date with the extra time is Nov 23, 2026</span>", computed)
        self.assertNotIn("<time", computed)
        self.assertNotIn("extension limit", computed)  # a machine sentence is not shown; only a person's words are
        self.assertEqual(basis_of(rows[-1]), "UNKNOWN")  # the undated tracker extension: still last
        self.assertEqual(heading_of(body, rows[-1]), "<span>Notice date not known</span>")
        self.assertIn("<span class=\"what\">They said they need more time. We could "
                      "not count the latest reply date</span>", rows[-1])
        self.assertNotIn("New due date", body)
        self.assertEqual(basis_of(next(r for r in rows if "same day</span>" in r)), "DATED")
        # The one task: the past-due request, with one button to the past-due list; the caveat stays visible.
        task = re.search(r'<section class="task">(.*?)</section>', body)[1]
        self.assertEqual(re.findall(r"<h2>([^<]*)</h2><p>([^<]*)</p>", task),
                         [("Past due", "1 open request is past due on our records.")])
        self.assertEqual(re.findall(r'<a class="task-primary" href="([^"]*)">([^<]*)</a>', body),
                         [("/board?filter=overdue", "See past-due requests")])
        self.assertIn("<li>ALPHA-PD: A deadline passed on Oct 20, 2026.</li>", body)
        self.assertIn("They are not a legal finding.", body)
        from campaign_tool.records import console_page_timeline as page
        self.assertEqual(page._request_words({}, "alpha-pd", "R-1"), "one of their requests")  # no number: no guess
        # Nearest allowed: the only request (even with two references) has no number; one of two keeps its number.
        only = {("alpha-pd", "R-1"): 1, ("alpha-pd", "L-R-1"): 1, ("beta", "R-2"): 1, ("beta", "R-3"): 2}
        self.assertEqual(page._request_words(only, "alpha-pd", "R-1"), "")
        self.assertEqual(page._request_words(only, "beta", "R-3"), "request 2")
        self.assertEqual(page._request_words(only, "beta", "R-9"), "one of their requests")
        # The raw marks, run id and legend stay for checking, folded inside the run details box; the box says the
        # limit in words (AGE-3184 census 12-16).
        details = body.split('<details class="run-details">', 1)[1]
        self.assertIn("They are not a legal finding.", details.split('<details class="tech">', 1)[0])
        self.assertIn("OVERDUE (COMPUTED, basis DATED): " + tl.OVERDUE_LABEL, details.split('<details class="tech">', 1)[1])
        self.assertEqual(banned_words(body), [])
        self.assertIn(layout.TASK_STYLE, body)  # the redesigned page keeps the task shell
        self.assertEqual(re.findall(r'aria-current="page">([^<]*)<', body), ["What happened"])
        self.assertIn('<a href="/timeline" aria-current="page">What happened</a>', body)  # menu name = heading
        self.assertNotIn('<details class="filters" open>', body)  # no filter in use: the filters stay folded
        # Each filter on its own, then together.
        rows, body = self.rows(get, "/timeline?agency=" + urllib.parse.quote(GAMMA, safe=""))
        self.assertEqual(len(rows), 2)
        self.assertIn('<details class="filters" open>', body)
        self.assertIn("<h2>Nothing past due</h2>", body)  # the task box follows the chosen agency
        rows, body = self.rows(get, "/timeline?agency=alpha-pd")
        self.assertEqual(re.findall(r'<a class="task-primary" href="([^"]*)">([^<]*)</a>', body),
                         [("/agency?agency=alpha-pd", "Open ALPHA-PD")])
        self.assertEqual(len(self.rows(get, "/timeline?kind=call")[0]), 4)
        # RETURN #2286: the tracker extension keeps its counted day for the month filter, though not shown as its date
        self.assertEqual([basis_of(r) for r in self.rows(get, "/timeline?month=2026-11&kind=extension%20notice")[0]],
                         ["COMPUTED"])
        self.assertEqual(len(self.rows(get, "/timeline?month=2026-10")[0]), 9 + 1)  # the Pacific Oct 31 call counts as October
        rows, body = self.rows(get, "/timeline?month=2026-11&agency=alpha-pd&kind=sent")
        self.assertEqual(len(rows), 1)
        self.assertIn("evening Nov 1 in Pacific", rows[0])
        rows, body = self.rows(get, "/timeline?month=2025-01")
        self.assertEqual((rows, "No events match these filters." in body), ([], True))  # a real empty match, not unavailable
        self.assertNotIn("Timeline unavailable", body)

    def test_unknown_due_date_is_not_nothing_past_due(self):
        # AGE-3184 self-review: an open request whose answer date is unknown may be past due, so the box never says
        # "Nothing past due" for it.
        unknown = [{"kind": "unknown", "label": tl.OVERDUE_LABEL, "date": None, "basis": "unknown"}]
        write(self.project, [request(ALPHA, "R-1", [event("sent", "2026-10-01")], unknown)])
        get = self.live()
        code, body = get("/timeline")
        self.assertEqual(code, 200)
        self.assertIn("<h2>Nothing known to be past due</h2><p>No open request is known to be past due. For 1 open "
                      "request we do not know when the answer is due.</p>", body)
        self.assertNotIn("Nothing past due<", body)
        late = [{"kind": "determination", "label": tl.OVERDUE_LABEL, "date": "2026-10-20", "basis": "recorded_receipt"}]
        write(self.project, [request(ALPHA, "R-1", [event("sent", "2026-10-01")], unknown),
                             request(BETA, "R-2", [event("sent", "2026-10-01")], late)])
        self.assertIn("1 open request is past due on our records. For 1 open request we do not know when the answer "
                      "is due.", get("/timeline")[1])

    def test_a_request_with_two_passed_dates_is_one_line(self):
        # AGE-3184 live census 12-15: "Which deadlines passed" listed "San Luis Obispo County Sheriff-Coroner, request
        # 2" twice, once per passed date. Fails if a request gets more than one line. Nearest allowed: another
        # request with one passed date keeps its own line, in either order.
        two = [{"kind": "statutory_date_passed", "label": tl.OVERDUE_LABEL, "date": "2026-10-16", "basis": "computed"},
               {"kind": "promised_date_passed", "label": tl.OVERDUE_LABEL, "date": "2026-10-30", "basis": "stated_date"}]
        one = [{"kind": "statutory_date_passed", "label": tl.OVERDUE_LABEL, "date": "2026-09-03", "basis": "computed"}]
        get = self.live()
        for rows in ([request(ALPHA, "R-1", [event("sent", "2026-09-01")], two),
                      request(BETA, "R-2", [event("sent", "2026-08-01")], one)],
                     [request(BETA, "R-2", [event("sent", "2026-08-01")], one),
                      request(ALPHA, "R-1", [event("sent", "2026-09-01")], two[::-1])]):
            write(self.project, rows)
            code, body = get("/timeline")
            self.assertEqual(code, 200)
            passed = body.split("<summary>Which deadlines passed</summary><ul>", 1)[1].split("</ul>", 1)[0]
            self.assertEqual(passed.count("<li>"), 2, passed)
            self.assertEqual(passed.count("ALPHA-PD"), 1)
            self.assertRegex(passed, r"<li>ALPHA-PD: (The legal deadline passed on Oct 16, 2026\. The date "
                                     r"they promised, Oct 30, 2026, has passed\.|The date they promised, Oct 30, 2026, "
                                     r"has passed\. The legal deadline passed on Oct 16, 2026\.)</li>")
            self.assertIn("<li>BETA-SHERIFF: The legal deadline passed on Sep 3, 2026.</li>", passed)
            self.assertEqual(banned_words(body), [])

    def test_an_estimated_legal_deadline_says_it_is_an_estimate(self):
        # AGE-3184 census of main af90c9b8 (12-17): "Which deadlines passed" said "The legal deadline passed on Aug 10,
        # 2026." for a clock counted from the request date on our list, where Home said "(estimated from the request
        # date on our list)". Contract: such a mark (basis submission_proxy, as outcomes/timeline writes it) says so in
        # the same words; a computed date keeps its words, in either order.
        guessed = [{"kind": "statutory_date_passed", "label": tl.OVERDUE_LABEL, "date": "2026-08-10",
                    "basis": "submission_proxy"}]
        dated = [{"kind": "statutory_date_passed", "label": tl.OVERDUE_LABEL, "date": "2026-09-03",
                  "basis": "recorded_receipt"}]
        get = self.live()
        rows = [request(ALPHA, "R-1", [event("sent", "2026-07-20")], guessed),
                request(BETA, "R-2", [event("sent", "2026-08-01")], dated)]
        for order in (rows, rows[::-1]):
            write(self.project, order)
            body = get("/timeline")[1]
            passed = body.split("<summary>Which deadlines passed</summary><ul>", 1)[1].split("</ul>", 1)[0]
            self.assertIn("<li>ALPHA-PD: The legal deadline passed on Aug 10, 2026 (estimated from the request date on "
                          "our list).</li>", passed)
            self.assertIn("<li>BETA-SHERIFF: The legal deadline passed on Sep 3, 2026.</li>", passed)
            self.assertEqual(banned_words(body), [])

    def test_an_unknown_answer_date_is_not_listed_as_a_passed_deadline(self):
        # AGE-3184 census 12-16: under "Which deadlines passed", two of nine lines read "<agency>: We do not know when
        # their answer is due." Nothing passed for those. Contract: a request whose only mark is an unknown date is
        # named once in its own list ("We do not know when these answers are due"), the box says so in its title,
        # and the passed list keeps only passed dates, in either order. Nearest allowed: a request with a passed date
        # and an unknown mark stays in the passed list as before; only unknown dates -> the title says only that.
        unknown = [{"kind": "unknown", "label": tl.OVERDUE_LABEL, "date": None, "basis": "unknown"}]
        late = [{"kind": "statutory_date_passed", "label": tl.OVERDUE_LABEL, "date": "2026-09-03", "basis": "computed"}]
        get = self.live()
        rows = [request(ALPHA, "R-1", [event("sent", "2026-09-01")], unknown),
                request(BETA, "R-2", [event("sent", "2026-08-01")], late)]
        for order in (rows, rows[::-1]):
            write(self.project, order)
            body = get("/timeline")[1]
            box = body.split('<details class="passed">', 1)[1].split("</details>", 1)[0]
            self.assertIn("<summary>Which deadlines passed, and which we do not know</summary>", box)
            passed = box.split("<ul>", 1)[1].split("</ul>", 1)[0]
            self.assertEqual(passed, "<li>BETA-SHERIFF: The legal deadline passed on Sep 3, 2026.</li>")
            self.assertIn("<p>We do not know when these answers are due:</p><ul><li>ALPHA-PD</li></ul>", box)
            self.assertLess(box.index("not a legal finding"), box.index("We do not know when these"))  # caveat by dates
            self.assertEqual(box.count("ALPHA-PD"), 1)
            self.assertNotIn("their answer is due", box)
            self.assertEqual(banned_words(body), [])
        write(self.project, [request(ALPHA, "R-1", [event("sent", "2026-09-01")], unknown + late)])
        box = get("/timeline")[1].split('<details class="passed">', 1)[1].split("</details>", 1)[0]
        self.assertIn("<summary>Which deadlines passed</summary><ul><li>ALPHA-PD: We do not know when their answer is "
                      "due. The legal deadline passed on Sep 3, 2026.</li></ul>", box)
        write(self.project, [request(ALPHA, "R-1", [event("sent", "2026-09-01")], unknown)])
        box = get("/timeline")[1].split('<details class="passed">', 1)[1].split("</details>", 1)[0]
        self.assertIn("<summary>Which answer dates we do not know</summary>", box)
        self.assertIn("<ul><li>ALPHA-PD</li></ul>", box)
        self.assertNotIn("deadlines passed", box)
        self.assertNotIn("These dates are", box)  # no date shown, so no note about dates

    def test_a_draft_kind_that_is_not_text_does_not_crash(self):
        # AGE-3184 self-review: event_words looks the draft kind up in a dict; a list there raised TypeError (500).
        write(self.project, [request(ALPHA, "R-1", [event("draft", "2026-10-01", draft_kind=["x"])])])
        get = self.live()
        for path in ("/timeline", "/agency?agency=" + ALPHA):
            code, body = get(path)
            self.assertEqual(code, 200, path)
            self.assertNotIn("Traceback", body)

    def test_an_office_history_row_uses_the_agencies_list_name(self):
        # AGE-3184 census 12-16: one office was "California State Parks" on its office-history row and "California
        # Department of Parks and Recreation (State Parks)" on every other row of What happened. Contract: a history
        # row for an office on the Agencies list goes by that list's name, in both orders of the rows. Nearest
        # allowed: an office with no request keeps its office name; the row still links to the office history.
        from campaign_tool.records import console_page_timeline as page
        history = [{"date": "2026-10-05", "agency_id": ALPHA, "agency": "Alpha Mail Office"},
                   {"date": "2026-10-06", "agency_id": "delta-pd", "agency": "Delta Mail Office"}]
        for order in (history, history[::-1]):
            with self.subTest(first=order[0]["agency_id"]):
                doc = {"requests": [request(ALPHA, "R-1", [event("sent", "2026-10-01")], name="Alpha Police Department")],
                       "agency_mail": {"history": order}}
                rows = [r for r in page.rows({"timeline": {"state": "ok", "doc": doc}}) if r.get("history")]
                self.assertEqual({r["agency_key"]: r["agency"] for r in rows},
                                 {ALPHA: "Alpha Police Department", "delta-pd": "Delta Mail Office"})
                # The Agency filter names the office the same way.
                controls = page._controls({"timeline": {"state": "ok", "doc": doc}},
                                          {"agency": "", "month": "", "kind": "", "page": 1})
                self.assertIn('<option value="%s">Alpha Police Department</option>' % ALPHA, controls)
                self.assertIn('<option value="delta-pd">Delta Mail Office</option>', controls)
                self.assertNotIn("Alpha Mail Office", controls)

    def test_an_office_history_row_says_what_it_is_in_plain_words(self):
        # AGE-3184 census 12-17: What happened read "Agency correspondence in the office history" for an email from
        # an office that is kept in its message history but not tied to one request, and added "Check the approved
        # link to a different office." when the records file it under another office. Contract: plain words for
        # both; the row still links to the office's message history (/asks), not to a request.
        from campaign_tool.records import console_page_timeline as page
        history = [{"date": "2026-10-05", "agency_id": ALPHA, "agency": "Alpha Mail Office"},
                   {"date": "2026-10-06", "agency_id": ALPHA, "agency": "Alpha Mail Office", "conflict": True}]
        doc = {"requests": [request(ALPHA, "R-1", [event("sent", "2026-10-01")], name="Alpha Police Department")],
               "agency_mail": {"history": history}}
        rows = [r for r in page.rows({"timeline": {"state": "ok", "doc": doc}}) if r.get("history")]
        self.assertEqual([r["what"] for r in rows],
                         ["A message from them that our records file under a different office. Check which is right.",
                          "A message from them, not about one request"])
        shown = "".join(page._event(r) for r in rows)
        self.assertIn('href="/asks?agency=%s"' % ALPHA, shown)
        for old in ("correspondence", "office history", "approved link"):
            self.assertNotIn(old, shown)

    def test_timeline_refuses_unknown_duplicate_and_extra_filters(self):
        write(self.project, mixed())
        get = self.live()
        for query in ("agency=nobody", "agency=a%0Ab", "month=2026-13", "month=2026-00", "month=2026-1", "month=November",
                      "kind=bogus", "kind=Call", "page=0", "page=-1", "page=abc", "page=", "page=2", "page=999999999",
                      "agency=alpha-pd&agency=beta-sheriff", "kind=call&kind=sent", "page=1&page=1", "filter=overdue",
                      "agency=alpha-pd&extra=1", "agency=alpha-pd&&kind=call", "agency"):
            with self.subTest(query=query):
                self.assertEqual(get("/timeline?" + query)[0], 400)
        self.assertEqual(self.rows(get, "/timeline?agency=&month=&kind=")[0].__len__(), len(self.rows(get, "/timeline")[0]))  # blank form fields

    def test_timeline_pages_at_25_after_filtering_and_keeps_filters_in_links(self):
        # AGE-3184: 25 rows a page (about two phone screens). Fails if the page size grows back to 100 or paging
        # happens before filtering.
        from campaign_tool.records import console_page_timeline as page_module
        self.assertEqual(page_module.PAGE_SIZE, 25)
        busy = [event("call", "2026-10-%02d" % (1 + i % 28), "busy %03d" % i) for i in range(75)]
        busy += [event("call", "2026-10-29", "newest matching call"),
                 event("call", "2026-11-02"), event("promised date", "2026-10-30")]
        quiet = [event("sent", "2026-10-05", "quiet %d" % i) for i in range(25)]
        write(self.project, [request(GAMMA, "R-1", busy), request(BETA, "R-2", quiet + [event("call", "2026-10-31")])])
        get = self.live()
        path = "/timeline?agency=tracker%3Agamma+%2F+coroner&month=2026-10&kind=call"
        # Literal destinations catch lost filters, encoding changes and off-by-one/dead links,
        # even if both navigation regions are wrong in the same way.
        href = path.replace("&", "&amp;")
        second, third, fourth = (href + "&amp;page=%d" % n for n in (2, 3, 4))
        first = (href, "First page")
        cases = ((1, 25, [(second, "Next page")]),
                 (2, 25, [(href, "Previous page"), (third, "Next page")]),
                 (3, 25, [first, (second, "Previous page"), (fourth, "Next page")]),
                 (4, 1, [first, (third, "Previous page")]))
        for page, count, expected in cases:
            with self.subTest(page=page):
                rows, body = self.rows(get, path + ("&page=%d" % page if page > 1 else ""))
                self.assertEqual(len(rows), count)  # catches paging before filtering or a changed page size
                before, _, after = body.partition('<ol class="events"')
                # Footer-only navigation, missing page context or replacing rather than retaining the footer must fail.
                header = re.search(r'<nav class="pager" aria-label="Timeline pagination">(.*?)</nav>', before, re.S)
                if header is None:
                    self.fail("labelled pagination must precede the rows")
                self.assertIn("Page %d of 4." % page, header[1])
                footer = re.search(r'<nav class="pager" aria-label="Pages">(.*?)</nav>', after, re.S)
                if footer is None:
                    self.fail("retain the existing pagination below the rows")
                anchors = r'<a href="([^"]+)">([^<]+)</a>'
                header_links = re.findall(anchors, header[1])
                self.assertEqual(header_links, expected)
                self.assertEqual(re.findall(anchors, footer[1]), expected)
                if page == 3:
                    # Follow the rendered link through the real GET parser: a reset link that
                    # drops any active filter could put a newer nonmatching event first.
                    newest, _ = self.rows(get, unescape(header_links[0][0]))
                    self.assertEqual(len(newest), 25)
                    self.assertIn("newest matching call</span>", newest[0])
        self.assertEqual(get(path + "&page=5")[0], 400)

        for query, count in (("kind=sent", 25), ("month=2025-01", 0)):
            with self.subTest(query=query), patch.object(cb.cd, "_read", wraps=cb.cd._read) as read:
                rows, body = self.rows(get, "/timeline?" + query)
                self.assertEqual(len(rows), count)
                # No unusable controls, and no rereading timeline data to build pagination.
                self.assertNotIn("First page", body)
                self.assertNotIn("Previous page", body)
                self.assertNotIn("Next page", body)
                self.assertEqual(sum(call.args[0].name == "timeline.json" for call in read.call_args_list), 1)
            self.assertEqual(get("/timeline?" + query + "&page=2")[0], 400)

    def test_timeline_preserves_live_export_rows_and_escapes_summary(self):
        # Contract: the page projects the pinned run only (live and export agree) and shows record text as text;
        # an unreadable timeline says so instead of showing an empty list.
        hostile = '<script>alert(1)</script> "q" & <img src=x onerror=1>'
        write(self.project, [request(ALPHA, 'R-"1"<b>', [event("call", "2026-11-03", hostile), event("sent", "2026-11-01")],
                                     name="<i>Alpha</i>"),
                             request(BETA, "R-2", [event("denial", "2026-11-02", "refused")])])
        live_rows, live_body = self.rows(self.live(), "/timeline")
        for raw in ("<script>", "<img", "<i>Alpha", "<b>"):
            self.assertNotIn(raw, live_body)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt; &quot;q&quot; &amp; &lt;img src=x onerror=1&gt;", live_body)
        root = Path(self.tmp.name) / "root"
        root.mkdir(mode=0o700)
        self.addCleanup(unlock, root)
        dest = Path(self.tmp.name) / "dest"
        dest.mkdir(mode=0o700)
        console_export.build(str(self.project), RUN, str(dest))
        buf = io.BytesIO()
        console_export.write_tar(str(dest), buf)
        buf.seek(0)
        console_export.install(str(root), buf)
        export_rows, export_body = self.rows(self.serve(ap.build_server(export_root=str(root), run_id="auto", actor="op", system=False)),
                                             "/timeline")
        self.assertEqual(export_rows, live_rows)
        self.assertEqual(len(live_rows), 3)
        self.assertIn("export ", export_body)
        self.assertNotIn("<form method=\"post\"", export_body)
        # Unreadable timeline: named unavailable, no table, never a clean empty list.
        for case in ("missing", "stale", "malformed"):
            with self.subTest(case=case):
                write(self.project, [])
                path = self.project / "run-outputs" / RUN / "outcomes" / "timeline.json"
                if case == "missing":
                    path.unlink()
                else:
                    doc = json.loads(path.read_text())
                    doc.update({"run_id": "other"} if case == "stale" else {"requests": [{"agency_key": 1}]})
                    path.write_text(json.dumps(doc))
                rows, body = self.rows(self.live(), "/timeline")
                self.assertEqual(rows, [])
                self.assertIn("Timeline unavailable", body)
                self.assertIn("This does not mean nothing happened.", body)
                self.assertNotIn("First page", body)
                self.assertNotIn("No events", body)
                self.assertNotIn('<ol class="events"', body)
                self.assertEqual(banned_words(body), [])  # the code and file wording sit in the technical box
        self.assertEqual(self.live()("/timeline?kind=bogus")[0], 400)  # still validated while unavailable

    def test_the_same_event_on_the_same_day_is_one_row_with_how_many_times(self):
        # AGE-3184 live census 12-15: "Something arrived from them" listed for one request row after row (25 rows on
        # Dec 10 for one office). Contract: rows that would read exactly the same, next to each other, are one row
        # with ", N times"; any shown difference (day, agency, request, a person's words, a correction) keeps rows
        # apart; the event count, order and filters are unchanged; paging counts the joined rows. Fails if repeats
        # are counted as one event, joined across agencies or days, or split across pages.
        got = [event("received", "2026-12-10", "item %d" % i, source="received_item") for i in range(5)]
        got += [event("received", "2026-12-09", "item %d" % i, source="received_item") for i in range(3)]
        got += [event("call", "2026-12-08", s) for s in ("x", "y", "x", "z", "z")]  # a person's words: shown
        got += [event("received", "2026-12-10", "fixed", source="received_item", superseded=True)]
        other = [event("received", "2026-12-10", "item", source="received_item") for _ in range(2)]
        write(self.project, [request(ALPHA, "R-1", got), request(BETA, "R-2", other)])
        get = self.live()
        rows, body = self.rows(get, "/timeline")
        what = [(day_of(r), re.search(r'<span class="what">([^<]*)</span>', r)[1], re.search(r">([^<]*)</a>(?: ·|</span>)", r)[1])
                for r in rows]
        arrived = "Something arrived from them"
        self.assertEqual(what, [
            ("2026-12-10", arrived + ", 5 times", "ALPHA-PD"),
            ("2026-12-10", arrived + " (replaced by a correction)", "ALPHA-PD"),
            ("2026-12-10", arrived + ", 2 times", "BETA-SHERIFF"),
            ("2026-12-09", arrived + ", 3 times", "ALPHA-PD"),
            ("2026-12-08", "Phone call: x", "ALPHA-PD"), ("2026-12-08", "Phone call: y", "ALPHA-PD"),
            ("2026-12-08", "Phone call: x", "ALPHA-PD"), ("2026-12-08", "Phone call: z, 2 times", "ALPHA-PD")])
        self.assertIn('<p role="status">16 events.</p>', body)  # every event still counted
        # AGE-3184 census 12-16: "newest first" was said by the purpose line and again by the count. Said once.
        self.assertEqual(unescape(re.sub(r"<[^>]+>", " ", body.split("</head>", 1)[-1])).count("newest first"), 1)
        self.assertEqual(banned_words(body), [])
        rows, body = self.rows(get, "/timeline?kind=received&agency=alpha-pd")
        self.assertEqual(len(rows), 3)
        self.assertIn('<p role="status">9 events.</p>', body)
        # Paging counts rows, not events: 250 same arrivals are one row on one page; there is no page 2.
        write(self.project, [request(ALPHA, "R-1", [event("received", "2026-12-10", source="received_item")] * 250)])
        rows, body = self.rows(get, "/timeline")
        self.assertEqual(len(rows), 1)
        self.assertIn(arrived + ", 250 times</span>", rows[0])
        self.assertIn('<p role="status">250 events.</p>', body)
        self.assertNotIn("Next page", body)
        self.assertEqual(get("/timeline?page=2")[0], 400)

    def test_repeats_never_join_two_requests_we_cannot_tell_apart_or_two_undated_events(self):
        # AGE-3184 #2402 RETURN: rows joined on their shown words alone. Contract: a row says ", N times" only for one
        # known request on one known day. Fails if two requests both shown as "one of their requests" become one row
        # (it would read as repeats on one request) or if undated events join (nothing shows they share a day).
        arrived = event("received", "2026-12-10", "item", source="received_item")
        undated = event("received", None, "item", source="received_item")
        write(self.project, [request(ALPHA, "R-1", [arrived, arrived, undated, undated]), request(ALPHA, "R-2", [arrived])])
        from campaign_tool.records import console_page_timeline as page
        get = self.live()
        with patch.object(page, "_request_numbers", return_value={}):  # numbering cannot be worked out
            rows, body = self.rows(get, "/timeline")
        what = [(day_of(r), re.search(r'<span class="what">([^<]*)</span>', r)[1],
                 re.search(r"</a> · ([^<]*)</span>", r)[1]) for r in rows]
        arrived_words, theirs = "Something arrived from them", "one of their requests"
        self.assertEqual(what, [("2026-12-10", arrived_words + ", 2 times", theirs),  # one request, one day: joins
                                ("2026-12-10", arrived_words, theirs)]  # the other request stays apart
                         + [("undated", arrived_words, theirs)] * 2)
        self.assertEqual(body.count(" times</span>"), 1)
        self.assertIn('<p role="status">5 events.</p>', body)
        # With numbers known, the two requests read differently and still stay apart; undated stay apart.
        rows, body = self.rows(get, "/timeline")
        self.assertEqual(len(rows), 4)
        self.assertEqual(body.count(" times</span>"), 1)

    def test_each_day_is_said_once_above_its_events(self):
        # AGE-3184 live census 12-15: every row said its own date ("Dec 7, 2026" seven rows in a row). Contract: one
        # heading per day, rows below it without a date of their own; a "Notice date not known" row is never listed
        # under a day, even when its counted day sorts among that day's rows; undated rows share one "No date"
        # heading; each page starts with the heading of its first row. Fails if a row repeats its date, a heading is
        # repeated for one day, or a notice row reads as dated.
        day = [event("call", "2026-11-23", "alpha call %d" % i) for i in range(2)]
        notice = event("extension notice", "2026-11-23", "extension limit", source="register")
        undated = [event("call", None, "undated %d" % i) for i in range(2)]
        write(self.project, [request(ALPHA, "R-1", day + undated), request(BETA, "R-2", [notice]),
                             request(GAMMA, "R-3", [event("call", "2026-11-23", "gamma call"),
                                                    event("call", "2026-11-20", "older")])])
        rows, body = self.rows(self.live(), "/timeline")
        nov23 = '<time datetime="2026-11-23">Nov 23, 2026</time>'
        self.assertEqual([heading_of(body, r) for r in rows],
                         [nov23, nov23, "<span>Notice date not known</span>", nov23,
                          '<time datetime="2026-11-20">Nov 20, 2026</time>', "<span>No date</span>",
                          "<span>No date</span>"])
        self.assertEqual(re.findall(r'<h2 class="day">(.*?)</h2>', body),
                         [nov23, "<span>Notice date not known</span>", nov23,
                          '<time datetime="2026-11-20">Nov 20, 2026</time>', "<span>No date</span>"])
        for r in rows:  # no row says a date of its own
            self.assertNotIn("<time", r)
            self.assertNotIn("No date", r)
            self.assertNotIn("Notice date not known", r)
        self.assertEqual(body.count("Nov 23, 2026</time>"), 2)  # once per run of that day, split only by the notice
        self.assertEqual(banned_words(body), [])
        # The other order: the notice sorts first among that day's rows; the day heading still comes after it, once.
        write(self.project, [request("aaa-office", "R-0", [notice]), request(ALPHA, "R-1", day)])
        rows, body = self.rows(self.live(), "/timeline")
        self.assertEqual(re.findall(r'<h2 class="day">(.*?)</h2>', body), ["<span>Notice date not known</span>", nov23])
        self.assertEqual([heading_of(body, r) for r in rows], ["<span>Notice date not known</span>", nov23, nov23])
        # Paging: page 2 opens with its own day heading, even when the day began on page 1.
        write(self.project, [request(ALPHA, "R-1", [event("call", "2026-11-23", "call %d" % i) for i in range(30)])])
        get = self.live()
        for path in ("/timeline", "/timeline?page=2"):
            rows, body = self.rows(get, path)
            self.assertEqual(re.findall(r'<h2 class="day">(.*?)</h2>', body), [nov23])
            self.assertEqual(heading_of(body, rows[0]), nov23)

    def test_promised_date_labels_tell_recorded_event_days_from_stated_deadlines(self):
        # Fails if an operator-recorded event day is labelled INFERRED because the event type is "promised date".
        write(self.project, [request(ALPHA, "R-1", [
            event("promised date", "2026-11-01", "manual promise noted", new_dates=["2026-12-01"]),
            event("promised date", "2026-12-01", "register promise", source="register", new_dates=["2026-12-01"]),
            event("promised date", "2026-11-15", "stated in a letter", source="received_item", new_dates=["2026-11-15"])])])
        rows, _ = self.rows(self.live(), "/timeline")
        self.assertEqual({(day_of(r), basis_of(r)) for r in rows},
                         {("2026-11-01", "DATED"), ("2026-12-01", "INFERRED"), ("2026-11-15", "INFERRED")})
        manual = next(r for r in rows if day_of(r) == "2026-11-01")
        self.assertIn("They gave a date to reply by: manual promise noted</span>", manual)  # a person's own words
        self.assertNotIn("the date they gave", manual)

    def test_nav_timeline_link_points_at_the_page_and_home_keeps_its_section(self):
        write(self.project, mixed())
        status, body = self.live()("/")
        self.assertEqual(status, 200)
        self.assertIn('<section id="timeline">', body)
        self.assertIn('<a href="/timeline">What happened</a>', body)  # in Home's System menu, as on every page
