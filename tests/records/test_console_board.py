"""Screens A (Board) and B (Agency timeline), on synthetic run outputs (two invented agencies)."""
import copy
import hashlib
import http.client
import json
import re
import tempfile
import threading
import urllib.parse
import unittest
from contextlib import closing
from datetime import date
from pathlib import Path
from unittest import mock

from campaign_tool.records import admin_panel as ap, approval_queue
from campaign_tool.records import console_board as cb
from campaign_tool.records.outcomes import timeline as tl
from tests.records.export_console import exported, serve_export
from tests.records.reviewed_mail import reviewed_mail

RUN = "run_1"
TODAY = date(2026, 11, 5)


def clock(**kw):
    return {"state": "running", "basis": "recorded_receipt", "base_due": "2026-11-09", "extended_due": "2026-11-23",
            "due": "2026-11-09", "recorded_due": None, "determination_at": None, "extension_recorded": False, **kw}


def row(agency, request, deadline=None, action="wait", **kw):
    return {"agency": agency.upper(), "agency_key": agency, "request_id": request, "ledger_request_id": "L-" + request,
            "deadline": deadline or clock(), "next_action": action, "status": "open", "issues": [],
            "production_at": None, **kw}


def put(path, doc):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(doc))


def build(project, drop=()):
    out = project / "run-outputs" / RUN
    register = {"as_of": "2026-11-05", "requests": [
        row("alpha-pd", "R-1", clock(state="past_due_reminder", due="2026-10-20"), action="follow up"),
        row("alpha-pd", "R-2"),
        row("tracker:beta sheriff / coroner", "R-3", clock(state="determined", determination_at="2026-10-30"), status="closed"),
        row("tracker:beta sheriff / coroner", "R-4", clock(extension_recorded=True))]}
    register["requests"][2]["status"] = "closed"
    received = {"items": [
        {"item_id": "i-1", "agency_id": "alpha-pd", "request_id": "R-1", "received_at": "2026-10-01T00:00:00Z",
         "kind": "extension", "deadlines": [{"date": "2026-12-20"}], "comparison_status": None}]}
    drafts = [{"id": "d1", "agency_id": "alpha-pd", "request_id": "R-2", "kind": "followup-missing-records",
               "status": "pending", "created_at": "2026-11-02T00:00:00Z"}]
    outbox = [{"idempotency_key": "k1", "kind": "send_request", "agency_id": "alpha-pd", "request_id": "R-1",
               "sent_at": "2026-09-20T00:00:00Z", "state": "sent", "message_id": "<m1@example.test>"}]
    manual = [{"event_id": "m1", "agency_id": "tracker:beta sheriff / coroner", "request_id": "R-4", "type": "call", "date": "2026-11-01",
               "actor": "G", "summary": "<b>called</b>"}]
    docs = {
        "outcomes/timeline.json": tl.build_timeline(register, received, drafts, outbox, manual, run_id=RUN),
        "outcomes/release-links.json": {"schema": "records-release-links-v1", "run_id": RUN, "links": [
            {"link_id": "L" * 64, "host": "files.example.test", "platform": "x", "url_redacted": "u",
             "agency_ids": ["alpha-pd"], "sources": [], "expiry": {"date": "2026-11-12"}, "expiry_state": "stated"},
            {"link_id": "M" * 64, "host": "late.example.test", "platform": "x", "url_redacted": "u",
             "agency_ids": ["alpha-pd"], "sources": [], "expiry": {"date": "2026-12-30"}, "expiry_state": "stated"}]},
        "outcomes/response-items.json": {"schema": "records-response-items-v1", "run_id": RUN, "requests": [
            {"agency_key": "alpha-pd", "request_id": "R-1", "flags": [], "asks": [
                {"ask_id": "a1", "text": "The vendor contract", "rating": "missing", "evidence": [], "flags": []},
                {"ask_id": "a2", "text": "Search logs for January", "rating": "answered",
                 "evidence": [{"item_id": "i-1", "page": 1, "quote": "log"}], "flags": []}]}]},
    }
    for name, doc in docs.items():
        if name not in drop:
            put(out / name, doc)


class Boards(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.project = Path(self.tmp.name)
        build(self.project)

    def model(self):
        return cb.load(self.project, RUN)

    def test_agency_computed_citation_once_per_request_and_unverified_without_register(self):
        from campaign_tool import law
        from campaign_tool.records import followup_clock
        import hashlib
        path = self.project / "run-outputs" / RUN / followup_clock.REGISTER_NAME
        rows = [row("alpha-pd", "R-1", request_date="2026-10-30"),
                row("alpha-pd", "R-2", request_date="2026-10-30")]
        put(path, {"schema": "records-request-register-v1", "as_of": "2026-11-05", "requests": rows})
        digest = hashlib.sha256(law.package_path("us-ca").read_bytes()).hexdigest()[:12]
        page = cb.render_agency(self.model(), "alpha-pd")
        citation = "Dates computed from Gov. Code § 7922.535 (law package %s); provisional, not a legal finding." % digest
        self.assertEqual(page.count(citation), 2)
        self.assertEqual(page.count("(COMPUTED; from recorded receipt)"), 4)
        path.unlink()
        page = cb.render_agency(self.model(), "alpha-pd")
        self.assertEqual(page.count("(UNVERIFIED;"), 4)
        self.assertNotIn("(COMPUTED;", page)

    def test_board_orders_needs_action_first_and_counts(self):
        m = self.model()
        rows = cb.board_rows(m, TODAY)
        self.assertEqual([r["request_id"] for r in rows], ["R-1", "R-2", "R-4", "R-3"])
        self.assertEqual(rows[0]["overdue"], [tl.OVERDUE_LABEL])
        self.assertEqual(rows[0]["last_contact_days"], 35)  # latest of sent 09-20, received 10-01
        c = cb.counters(m, rows, TODAY)
        self.assertEqual((c["requests"], c["overdue"], c["links_expiring_14d"]), (4, 1, 1))

    def test_the_counts_line_never_counts_drafts_from_the_records_timeline(self):
        # AGE-3184 census 12-16: Agencies said "1 draft to review" (a draft not decided at the last records update)
        # while Home said "2 drafts to review" (the approval list now). Contract: the fixture's timeline holds one
        # pending draft; the counts line keeps requests, past due and download links and says nothing about drafts.
        from html import unescape

        from tests.records.test_console_copy import visible_text  # imported here: that module imports this one
        m = self.model()
        self.assertTrue(any(e["type"] == "draft" and e.get("draft_status") == "pending"
                            for r in m["timeline"]["doc"]["requests"] for e in cb._live(r)))
        page = cb.render_board(m, TODAY)
        line = re.search(r'<p class="counts" role="status">(.*?)</p>', page).group(1)
        self.assertEqual(unescape(line), "4 requests · 1 past due · 1 download link ends within 14 days")
        self.assertIsNone(re.search(r"\d drafts? to review", visible_text(page)))

    def test_two_requests_at_one_agency_are_told_apart_by_their_agency_page_number(self):
        # AGE-3184 census 12-15 22:00: two Agencies rows both read "Morro Bay Police Department · Waiting for the team"
        # with nothing to tell them apart. Contract: a row whose agency has several requests says "request N", the
        # number its agency page gives it ("Request N"), whatever order the list shows them in; an agency's only request
        # gets no number. Fails if two rows of one agency read the same or a lone request gets a number.
        from tests.records.test_console_copy import visible_text  # imported here: that module imports this one
        requests = [row("alpha-pd", "R-1", clock(state="past_due_reminder", due="2026-10-20")), row("alpha-pd", "R-2"),
                    row("gamma-pd", "R-5")]
        for order in (requests, requests[::-1]):
            put(self.project / "run-outputs" / RUN / "outcomes/timeline.json",
                tl.build_timeline({"as_of": "2026-11-05", "requests": order}, {"items": []}, [], [], [], run_id=RUN))
            model = self.model()
            rows = re.findall(r"<details><summary>(.*?)</summary>.*?Request reference (R-\d)",
                              cb.render_board(model, TODAY).split("<h2>Requests</h2>")[1], re.S)
            said = {ref: visible_text(summary) for summary, ref in rows}
            self.assertEqual(sorted(said), ["R-1", "R-2", "R-5"])
            agency = cb.render_agency(model, "alpha-pd")
            numbers = cb.request_numbers(cb.agency_view(model, "alpha-pd"))
            for ref in ("R-1", "R-2"):
                self.assertIn('aria-label="Request %d"' % numbers[ref], agency)
                self.assertTrue(said[ref].startswith("ALPHA-PD · request %d" % numbers[ref]), said)
            self.assertNotEqual(numbers["R-1"], numbers["R-2"])
            self.assertNotRegex(said["R-5"], r"request \d")

    def test_banner_names_unavailable_sources_and_complete_run_has_none(self):
        page = cb.render_board(self.model(), TODAY)
        self.assertIn('<p class="diag" role="status">We could not load received documents, so some numbers show as '
                      'not known.</p>', page)  # build() writes no received-items.json
        self.assertIn("received documents: unavailable", page.split('class="run-details"', 1)[1])
        put(self.project / "run-outputs" / RUN / "outcomes/received-items.json",
            {"schema": "records-received-item-v1", "run_id": RUN, "items": []})
        self.assertNotIn("could not load", cb.render_board(self.model(), TODAY))

    def test_a_note_added_with_a_console_sign_in_names_the_address(self):
        # AGE-3184: the journal stores a console sign-in as "<email> via Access"; the event line names the address.
        event = {"type": "note", "date": "2026-11-01", "summary": "Called the clerk",
                 "source": {"kind": "manual", "actor": ap.access_actor("owner@example.invalid")}}
        line = cb._event_line(event, "/documents")
        self.assertIn("From a note added by owner@example.invalid</span>", line)
        self.assertNotIn("via Access", line)
        self.assertIn("From a note added by someone</span>", cb._event_line(dict(event, source={"kind": "manual"}),
                                                                           "/documents"))

    def test_a_sent_letter_links_to_its_mail(self):
        source = {"kind": "outbox_receipt", "message_id": "<a b&c@example.test>"}
        self.assertIn('From our <a href="mid:a%20b%26c@example.test">sent email</a></span>',
                      cb._event_line({"type": "sent", "date": "2026-11-01", "source": source}, "/documents"))
        self.assertEqual(cb._source(source, "/documents"),
                         'message <a href="mid:a%20b%26c@example.test">&lt;a b&amp;c@example.test&gt;</a>')

    def test_the_same_dated_event_in_a_row_is_said_once_with_how_many_times(self):
        # AGE-3184 live 12-15: one agency's history said "Oct 29, 2026 Something arrived from them" 19 times in a row.
        arrived = {"type": "received", "date": "2026-10-29", "source": {"kind": "received_item"}}
        undated = {"type": "received", "source": {"kind": "received_item"}}
        note = {"type": "note", "date": "2026-11-01", "summary": "Called the clerk", "source": {"kind": "manual"}}
        events = [arrived] * 3 + [dict(arrived, date="2026-10-30"), arrived, undated, undated, note, note]
        lines = cb._event_lines(events, "/documents")
        self.assertEqual(len(lines), 7)
        self.assertIn("<span>%s, 3\u00a0times</span>" % cb.event_words(arrived), lines[0])
        self.assertEqual(lines[0].count("Oct 29, 2026"), 1)
        self.assertEqual(lines[1:3], [cb._event_line(dict(arrived, date="2026-10-30"), "/documents"),
                                      cb._event_line(arrived, "/documents")])  # only a run in a row joins
        self.assertEqual(lines[3:5], [cb._event_line(undated, "/documents")] * 2)  # no date: never joined
        self.assertEqual(lines[5:], [cb._event_line(note, "/documents")] * 2)  # a person's note: never joined
        self.assertNotIn("times", "".join(lines[1:]))
        self.assertEqual(cb._event_lines([arrived], "/documents"), [cb._event_line(arrived, "/documents")])

    def test_events_whose_date_cannot_be_read_never_join(self):
        # RETURN #2466 at 2b454b6b: "bad-one" and "bad-two" both render "date not known" and were joined as one day.
        for dates in (("bad-one", "bad-two"), ("bad-one", "bad-one"), ("2026-13-40", "bad-one")):
            with self.subTest(dates=dates):
                events = [{"type": "received", "date": d, "source": {"kind": "received_item"}} for d in dates]
                lines = cb._event_lines(events, "/documents")
                self.assertEqual(len(lines), 2)
                self.assertNotIn("times", "".join(lines))
                self.assertEqual(lines[0], lines[1])  # they read alike, and still stay two lines
        good = {"type": "received", "date": "2026-10-29", "source": {"kind": "received_item"}}
        for order in ((good, dict(good, date="bad")), (dict(good, date="bad"), good)):  # both orders
            self.assertEqual(len(cb._event_lines(list(order), "/documents")), 2)

    def test_agency_page_says_a_repeated_arrival_once(self):
        m = self.model()
        request = next(r for r in cb._requests(m) if r.get("agency_key") == "alpha-pd")
        arrived = {"type": "received", "date": "2026-10-29", "summary": "Synthetic file",
                   "source": {"kind": "received_item"}}
        request["events"] = list(request["events"]) + [arrived] * 4
        page = cb.render_agency(m, "alpha-pd")
        shown = page.split('<ol class="events"', 1)[1].split("</ol>", 1)[0]
        self.assertEqual(shown.count("Oct 29, 2026"), 1)
        self.assertIn("%s, 4\u00a0times</span>" % cb.esc(cb.event_words(arrived)), shown)
        where = page.split("Where each event came from", 1)[1]
        self.assertEqual(where.count("2026-10-29 · received"), 4)  # every event kept in the technical box

    def test_each_request_keeps_its_checking_lines_in_one_technical_box(self):
        """AGE-3184 census 12-16: an open request showed three more boxes after its plain lines ("How we estimated the
        dates", "What the last report said", "Where each event came from"), each the engine's words. Contract: one
        "Technical details" box per request, after its events and before "Add a call or note", holding all three in
        that order with their lines; a request with no events keeps the first two; no box is titled with those names."""
        m = self.model()
        page = cb.render_agency(m, "alpha-pd")
        blocks = re.findall(r'<details id="request-\d+".*?</section></details>', page, flags=re.S)
        self.assertTrue(blocks)
        for title in ("How we estimated the dates", "What the last report said", "Where each event came from"):
            self.assertNotIn("<summary>%s</summary>" % title, page)
        for block in blocks:
            tech = re.findall(r'<details class="tech"><summary>Technical details</summary>(.*?)</details>', block,
                              flags=re.S)
            own = [t for t in tech if "How we estimated the dates" in t]
            self.assertEqual(len(own), 1, block[:120])
            heads = re.findall(r"<h3>(How we estimated the dates|What the last report said|Where each event came "
                               r"from)</h3>", own[0])
            events = '<ol class="events"' in block
            self.assertEqual(heads, ["How we estimated the dates", "What the last report said"] + (
                ["Where each event came from"] if events else []))
            self.assertIn("Check these dates against the original notice before acting.", own[0])
            self.assertIn("<h4>Stage</h4>", own[0])
            box = block.index("<summary>Technical details</summary><h3>How we estimated")
            if events:
                self.assertLess(block.index('<ol class="events"'), box)
            if "Add a call or note" in block:
                self.assertLess(box, block.index("Add a call or note"))
        request = next(r for r in cb._requests(m) if r.get("agency_key") == "alpha-pd")
        request["events"] = []
        quiet = cb.render_agency(m, "alpha-pd")
        self.assertIn("<p>Nothing recorded yet.</p>", quiet)
        self.assertNotIn("Where each event came from", quiet.split('id="request-1"', 1)[1].split("</section></details>")[0])
        self.assertIn("<h3>What the last report said</h3>", quiet)

    def test_filters(self):
        rows = cb.board_rows(self.model(), TODAY)
        ids = lambda f: [r["request_id"] for r in rows if cb.keep(r, f)]
        self.assertEqual(ids("overdue"), ["R-1"])
        self.assertEqual(ids("closed"), ["R-3"])
        self.assertIn("R-4", ids("waiting"))
        self.assertNotIn("R-3", ids("ours"))
        self.assertEqual(len(ids("all")), 4)

    def test_one_request_list_keeps_order_fields_and_filter(self):
        # One list serves phone and desktop. It must not drop a row, bypass the selected filter or lose its next step.
        model = self.model()
        for selected, expected in (("all", ["R-1", "R-2", "R-4", "R-3"]), ("overdue", ["R-1"]),
                                   ("closed", ["R-3"])):
            with self.subTest(selected=selected):
                page = cb.render_board(model, TODAY, selected)
                self.assertRegex(page, '<strong aria-current="page">%s</strong>' % cb.FILTERS[selected])
                self.assertEqual(re.findall(r'<p>Request reference (R-\d+) / L-R-\d+</p>', page), expected)
                # AGE-3184 live census 12-15: a known send day leads the row; an unknown one is left out of the list
                # line (it read "Sent date not known · " on 17 of 18 live rows) and each row keeps its status.
                rows = {r["request_id"]: r for r in cb.board_rows(model, TODAY)}
                spans = [re.sub(r"<[^>]+>", "", s) for s in re.findall(r"<summary>[^<]*<span>(.*?)</span></summary>", page)]
                self.assertEqual(spans, [("Sent Sep 20, 2026 · " if r == "R-1" else "")
                                         + re.sub(r"<[^>]+>", "", cb._status(rows[r], TODAY)) for r in expected])
                self.assertNotIn("Sent date not known", page)
                self.assertNotIn("<table", page)
                if selected == "overdue":
                    for label in ("Where it stands", "Next step", "Answer due", "Last contact", "Records received"):
                        self.assertIn(f"<dt>{label}</dt><dd>", page)
                    self.assertIn('<strong class="overdue">16 days past due</strong>', page)
                    self.assertIn("<dd>The team writes a follow-up for you to review.</dd>", page)
                self.assertNotIn("<form", page)
        agency = cb.render_agency(model, "alpha-pd")
        self.assertNotIn(cb.BOARD_STYLE, agency)
        self.assertIn(cb.AGENCY_STYLE, agency)
        self.assertNotIn(cb.AGENCY_STYLE, page)

    def test_agency_page_request_says_days_past_due_as_the_list_does(self):
        # AGE-3184 census 12-16: the Agencies list and Home said "129 days past due" for an agency whose own page
        # said "Past due on our records". Contract: a past-due request on the agency page says the same words as its
        # Agencies list row (days from the earliest passed day). Nearest allowed: with no today, or no readable
        # passed day, it says just "Past due"; a request not past due keeps its own words.
        model = self.model()
        rows = {r["request_id"]: r for r in cb.board_rows(model, TODAY)}
        late = next(r for r in rows.values() if r["overdue"] and r["agency_key"] == "alpha-pd")

        def summaries(page):
            return dict(re.findall(r'<details id="request-\d+"[^>]*><summary>([^<]*)<span>(.*?)</span></summary>', page))

        shown = summaries(cb.render_agency(model, "alpha-pd", today=TODAY))
        self.assertIn(cb._status(late, TODAY), shown.values())
        self.assertIn('<strong class="overdue">16 days past due</strong>', shown.values())
        for status in shown.values():
            self.assertNotIn("on our records", status)
        self.assertIn('<strong class="overdue">Past due</strong>', summaries(cb.render_agency(model, "alpha-pd")).values())
        for request in model["timeline"]["doc"]["requests"]:
            for mark in request["overdue_marks"]:
                if mark.get("kind") != "unknown":
                    mark["date"] = "not a date"
        undated = summaries(cb.render_agency(model, "alpha-pd", today=TODAY))
        self.assertIn('<strong class="overdue">Past due</strong>', undated.values())
        # Served: the agency page and the Agencies list count from the same day (the route passes today).
        server = serve_export(self.project, RUN, actor="op", system=False)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        def get(path):
            with closing(http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=5)) as conn:
                conn.request("GET", path)
                return conn.getresponse().read().decode()

        listed = re.findall(r'<strong class="overdue">(\d+ days? past due)</strong>', get("/board?filter=overdue"))
        served = re.findall(r'<summary>[^<]*<span><strong class="overdue">(\d+ days? past due)</strong></span>',
                            get("/agency?agency=alpha-pd"))
        self.assertTrue(listed)
        self.assertEqual(served, listed[:1])

    def test_board_task_opens_the_agency_that_needs_attention_first(self):
        # One main button. Past due beats a draft for G; with nothing open there is no button at all.
        rows = cb.board_rows(self.model(), TODAY)
        self.assertEqual(re.findall(r'class="task-primary" href="([^"]+)">([^<]+)<', cb._board_task(rows)),
                         [("/agency?agency=alpha-pd", "Open ALPHA-PD")])
        self.assertIn("<h2>Past due</h2><p>ALPHA-PD has not answered in time. You sent the request on Sep 20, 2026.</p>",
                      cb._board_task(rows))
        not_late = [dict(r, overdue=[]) for r in rows]
        self.assertIn("<h2>Next for you</h2><p>ALPHA-PD: Review the draft: Ask for missing records.</p>",
                      cb._board_task(not_late))
        waiting = [r for r in not_late if r["owner"] not in cb.OURS]
        self.assertNotIn("task-primary", cb._board_task(waiting))
        self.assertIn("1 request waits for an answer.", cb._board_task(waiting))
        closed = [dict(r, closed=True) for r in rows]
        self.assertNotIn("task-primary", cb._board_task(closed))
        self.assertIn("Every request is closed.", cb._board_task(closed))
        self.assertNotIn("task-primary", cb._board_task([]))

    def test_board_task_opens_the_request_past_due_longest(self):
        # AGE-3184 census 12-16: the box opened the past-due agency whose name sorts first (104 days), not the one
        # past due longest (128 days), which Home's Agencies past due lists first.
        model = self.model()
        row = next(r for r in cb.board_rows(model, TODAY) if r["overdue"])
        late = dict(row, late_since=date(2026, 9, 1))
        older = dict(late, agency="OLDER-PD", agency_key="older-pd", late_since=date(2026, 8, 10))
        undated = dict(late, agency="UNDATED-PD", agency_key="undated-pd", late_since=None)
        for rows in ([undated, late, older], [older, late, undated], [late, undated, older]):
            with self.subTest(order=[r["agency_key"] for r in rows]):
                self.assertEqual(re.findall(r'class="task-primary" href="([^"]+)">([^<]+)<', cb._board_task(rows)),
                                 [("/agency?agency=older-pd", "Open OLDER-PD")])
        self.assertIn(">Open UNDATED-PD<", cb._board_task([undated, dict(late, overdue=[])]))  # no dated one: still late
        tie = dict(older, agency="TIE-PD", agency_key="tie-pd")
        self.assertIn(">Open TIE-PD<", cb._board_task([tie, older]))  # same day: the list's order
        # Each row carries the earliest passed day it is marked late for.
        marks = next(r["overdue_marks"] for r in cb._requests(model) if r.get("request_id") == row["request_id"])
        self.assertEqual(row["late_since"], min(cb._day(m["date"]) for m in marks if m.get("kind") != "unknown"))

    def test_list_rows_say_days_past_due_longest_first(self):
        # AGE-3184 census 12-16: seven past-due rows each read "Past due" in name order (104, 128, 29, 128 ... days)
        # while the box and Home's Agencies past due lead with the longest and say how long. Contract: each open
        # past-due row says its days as Home counts them, open past-due rows go longest first (undated after dated,
        # a tie keeps the list's order) in both input orders, and every other row keeps its place and words.
        from unittest import mock
        model = self.model()
        real = cb.board_rows(model, TODAY)
        late = next(r for r in real if r["overdue"])
        mine = next(r for r in real if not r["overdue"] and not r["closed"])

        def row(key, since, **extra):
            return dict(late, agency=key.upper(), agency_key=key, request_id="R-" + key, ledger_request_id=None,
                        late_since=since, **extra)

        a = row("a-pd", date(2026, 9, 1))  # 65 days
        b = row("b-pd", date(2026, 7, 1))  # 127 days
        c = row("c-pd", None)  # past due, no readable day
        d = row("d-pd", date(2026, 7, 1))  # ties with b
        closed = row("e-pd", date(2026, 6, 1), closed=True)
        for given in ([a, b, c, d, mine, closed], [d, c, b, a, mine, closed]):
            with self.subTest(first=given[0]["agency_key"]), mock.patch.object(cb, "board_rows", return_value=given):
                page = cb.render_board(model, TODAY)
                listed = page.split('<section class="task-list requests">', 1)[1]
                names = re.findall(r"<details><summary>([^<]+)<span>", listed)
                ties = ["B-PD", "D-PD"] if given[0] is a else ["D-PD", "B-PD"]
                self.assertEqual([n.split(" · ")[0] for n in names], ties + ["A-PD", "C-PD", cb._name(mine), "E-PD"])
                spans = dict(zip((n.split(" · ")[0] for n in names), (re.sub(r"<[^>]+>", "", s) for s in
                                         re.findall(r"<summary>[^<]*<span>(.*?)</span></summary>", listed))))
                self.assertTrue(spans["B-PD"].endswith("127 days past due"))
                self.assertTrue(spans["A-PD"].endswith("65 days past due"))
                self.assertTrue(spans["C-PD"].endswith("Past due"))
                self.assertTrue(spans["E-PD"].endswith("Closed"))
                self.assertEqual(spans[cb._name(mine)], re.sub(r"<[^>]+>", "", cb._status(mine, TODAY)))
                self.assertIn("<h2>127 days past due</h2>", page)
        self.assertEqual(cb._status(dict(a, late_since=TODAY), TODAY), '<strong class="overdue">Past due</strong>')
        self.assertEqual(cb._status(a), '<strong class="overdue">Past due</strong>')  # an older caller: no today

    def test_board_task_heading_says_how_many_days_past_due(self):
        # AGE-3184 census 12-16: the Agencies box heading said only "Past due" while Home's card for the same agency
        # said "128 days past due". Contract: the heading counts days as Home does, from the earliest passed day to
        # today; an undated row, a same-day pass, an older row without the field or no today keep "Past due". Fails if
        # the count goes, drifts from Home's count, or a 0 / negative count shows.
        model = self.model()
        row = next(r for r in cb.board_rows(model, TODAY) if r["overdue"])
        older = dict(row, agency="OLDER-PD", agency_key="older-pd", late_since=date(2026, 8, 10))
        self.assertIn("<h2>87 days past due</h2><p>OLDER-PD ", cb._board_task([older], TODAY))
        undated = dict(older, agency="UNDATED-PD", agency_key="undated-pd", late_since=None)
        for rows in ([undated, older], [older, undated]):  # an undated past-due row never takes the count
            with self.subTest(first=rows[0]["agency_key"]):
                self.assertIn("<h2>87 days past due</h2><p>OLDER-PD ", cb._board_task(rows, TODAY))
        self.assertIn("<h2>1 day past due</h2>", cb._board_task([dict(older, late_since=date(2026, 11, 4))], TODAY))
        for case, rows, today in (("undated", [dict(older, late_since=None)], TODAY),
                                  ("today", [dict(older, late_since=TODAY)], TODAY),
                                  ("older row", [{k: v for k, v in older.items() if k != "late_since"}], TODAY),
                                  ("no today", [older], None)):
            with self.subTest(case=case):
                self.assertIn("<h2>Past due</h2><p>OLDER-PD ", cb._board_task(rows, today))
        # The served page and Home's Agencies past due give the same number for the same request.
        page = cb.render_board(model, TODAY)
        heading = re.search(r'<section class="task"><h2>(\d+) days? past due</h2>', page)
        self.assertIsNotNone(heading)
        from campaign_tool.records import console_home
        home_days = max(r["days"] for r in console_home.waiting_rows(model, TODAY) if r["overdue"] and r["days"])
        self.assertEqual(int(heading.group(1)), home_days)

    def test_requests_are_named_by_the_day_they_were_sent(self):
        # AGE-3184: the live board showed "request EMAIL-20260824-ATASCADERO". A request is named by the day it was
        # first sent; a later follow-up or a replaced send does not move that day; a row from an older caller
        # without the new field still renders; the reference stays only in the technical box.
        register = {"as_of": "2026-11-05", "requests": [
            row("gamma-pd", "EMAIL-20260824-GAMMA", clock(state="past_due_reminder", due="2026-10-20"),
                ledger_request_id="R010689-073026"),
            row("gamma-pd", "R-8", clock(state="not_started", base_due=None, extended_due=None, due=None),
                stage="not_started")]}
        outbox = [{"idempotency_key": "k2", "kind": "send_followup", "agency_id": "gamma-pd", "request_id": "R010689-073026",
                   "sent_at": "2026-10-25T00:00:00Z", "state": "sent", "message_id": "<m3@example.test>"},
                  {"idempotency_key": "k1", "kind": "send_request", "agency_id": "gamma-pd",
                   "request_id": "EMAIL-20260824-GAMMA", "sent_at": "2026-08-24T00:00:00Z", "state": "sent",
                   "message_id": "<m2@example.test>"}]
        for order in (outbox, outbox[::-1]):
            with self.subTest(first=order[0]["idempotency_key"]):
                put(self.project / "run-outputs" / RUN / "outcomes/timeline.json",
                    tl.build_timeline(register, {"items": []}, [], order, [], run_id=RUN))
                rows = cb.board_rows(self.model(), TODAY)
                self.assertEqual([r["sent"] for r in rows], [date(2026, 8, 24), None])
                task = cb._board_task(rows)
                self.assertIn("<p>GAMMA-PD has not answered in time. You sent the request on Aug 24, 2026.</p>", task)
                page = cb.render_board(self.model(), TODAY)
                self.assertIn("<span>Sent Aug 24, 2026 · ", page)
                self.assertIn('aria-label="GAMMA-PD, request sent Aug 24, 2026"', page)
                self.assertIn('<details class="tech"><summary>Technical details</summary><p>Request reference '
                              'EMAIL-20260824-GAMMA / R010689-073026</p></details>', page)
                agency = cb.render_agency(self.model(), "gamma-pd")
                self.assertIn('<section aria-label="Request 1"><p class="muted">Sent Aug 24, 2026.</p>', agency)
                # AGE-3184: the title says "Not sent yet"; the box does not say it again.
                self.assertIn("<summary>Request 2 · Not sent yet<span>", agency)
                self.assertIn('<section aria-label="Request 2">\n<dl><dt>Next step</dt>', agency)
                self.assertEqual(agency.count("Not sent yet"), 1)
                self.assertIn("<p>Request reference EMAIL-20260824-GAMMA / R010689-073026</p>", agency)
                for shown in (task, page, agency):
                    self.assertNotIn("Reference EMAIL", shown)
                    self.assertNotIn(">EMAIL-20260824-GAMMA<", shown)
        older = {k: v for k, v in rows[0].items() if k != "sent"}  # a row built before this field existed

        def status_only(item):  # AGE-3184 live census 12-15: an unknown send day is left out of the list line
            return "<summary>GAMMA-PD<span>%s</span></summary>" % cb._status(item)

        self.assertIn(status_only(dict(older, stage="sent")), cb._board_item(dict(older, stage="sent")))
        # AGE-3184 live census 12-15: "Not sent yet · Past due" (Agencies page) invited sending a request again. A
        # request the timeline still has as written or not started, but with a past-due mark or a due date, was sent:
        # its date is not known. Only with neither does it read "Not sent yet".
        self.assertTrue(older["overdue"])
        for stage in ("drafted", "not_started"):
            with self.subTest(stage=stage):
                late = cb._board_item(dict(older, stage=stage))
                self.assertIn(status_only(older), late)
                self.assertNotIn("Not sent yet", late)
                undated = dict(older, stage=stage, due="2026-09-30", overdue=[])
                self.assertIn(status_only(undated), cb._board_item(undated))
                self.assertNotIn("Not sent yet", cb._board_item(undated))
                unsent = cb._board_item(dict(older, stage=stage, due=None, overdue=[]))
                self.assertIn("<span>Not sent yet · ", unsent)
        self.assertIn("<dt>Where it stands</dt><dd>Sent, date not known</dd>", cb._board_item(dict(older, stage="not_started")))
        self.assertIn("<dt>Where it stands</dt><dd>Not sent yet</dd>",
                      cb._board_item(dict(older, stage="not_started", due=None, overdue=[])))
        self.assertIn("<dt>Where it stands</dt><dd>Request written</dd>", cb._board_item(dict(older, stage="drafted")))
        self.assertIn("<p>GAMMA-PD has not answered in time.</p>", cb._board_task([older]))
        # The agency page reads the timeline view: the same request with a due date on record never says "Not sent yet"
        # in its title, its first line or Where it stands.
        register["requests"][1] = row("gamma-pd", "R-8", clock(), stage="not_started")
        put(self.project / "run-outputs" / RUN / "outcomes/timeline.json",
            tl.build_timeline(register, {"items": []}, [], outbox, [], run_id=RUN))
        agency = cb.render_agency(self.model(), "gamma-pd")
        # AGE-3184 live census 12-15: "Sent, date not known" three times (title, first line, Where it stands). Once now.
        self.assertIn('<section aria-label="Request 2">\n<dl><dt>Next step</dt>', agency)
        self.assertIn("<summary>Request 2 · Sent, date not known<span>", agency)
        self.assertEqual(agency.count("Sent, date not known") + agency.count("Sent date not known"), 1)
        self.assertNotIn("Not sent yet", agency)
        # Nearest allowed: a stage the title cannot name keeps the first line and Where it stands.
        with mock.patch.object(cb, "STAGE_WORDS", {k: w for k, w in cb.STAGE_WORDS.items() if k != "not_started"}):
            agency = cb.render_agency(self.model(), "gamma-pd")
        self.assertIn("<summary>Request 2<span>", agency)
        self.assertIn('<section aria-label="Request 2"><p class="muted">Sent date not known.</p>\n<dl><dt>Where it stands'
                      '</dt><dd>Sent, date not known</dd>', agency)

    def test_an_estimated_legal_deadline_says_it_is_an_estimate_as_home_does(self):
        # AGE-3184 census of main af90c9b8 (12-17, throwaway copy, GET only): the agency page said "Past due. The legal
        # deadline passed on Aug 10, 2026." for a request whose clock starts at the request date on our list (no
        # receipt recorded), while Home and the Agencies list said "(estimated from the request date on our list)".
        # Contract: the timeline producer's own mark for such a clock (basis submission_proxy) reads as an estimate in
        # the Agencies list's words; a clock counted from a recorded receipt keeps its words, in either order. Fails if
        # the estimate is stated as a plain date, or a dated clock is called an estimate.
        out = self.project / "run-outputs" / RUN
        register = {"as_of": "2026-11-05", "requests": [
            row("alpha-pd", "R-1", clock(state="past_due_reminder", due="2026-10-20", basis="submission_proxy")),
            row("gamma-pd", "R-5", clock(state="past_due_reminder", due="2026-10-16"))]}
        for order in (1, -1):
            with self.subTest(order=order):
                ordered = dict(register, requests=register["requests"][::order])
                put(out / "outcomes/timeline.json", tl.build_timeline(ordered, {"items": []}, [], [], [], run_id=RUN))
                model = self.model()
                guessed = cb.render_agency(model, "alpha-pd")
                self.assertIn("<strong>Past due.</strong> The legal deadline passed on Oct 20, 2026 (estimated from the "
                              "request date on our list). This is from our records, not a legal finding.", guessed)
                self.assertIn(cb.DUE_BASIS["submission_proxy"], guessed)  # the words Home and the Agencies list use
                dated = cb.render_agency(model, "gamma-pd")
                self.assertIn("<strong>Past due.</strong> The legal deadline passed on Oct 16, 2026. This is from our "
                              "records", dated)
                self.assertNotIn("estimated from", dated.split('<details class="tech">', 1)[0])

    def test_a_request_dated_on_our_list_reads_as_sent(self):
        # AGE-3184 census of main b39fa6f1 (12-18, throwaway copy, GET only): the Highway Patrol's page titled its
        # request "Sent, date not known" beside "130 days past due", and the Agencies list said "Where it stands: Sent,
        # date not known" over "Answer due Aug 10, 2026 (estimated from the request date on our list)". The count is
        # made from that date, so "date not known" reads as a contradiction. Contract: a request with no send event
        # whose clock starts at the request date on our list (basis submission_proxy) reads "Request sent", as one
        # with a send event does; one whose clock starts at a recorded receipt keeps "Sent, date not known", in either
        # order. Nearest allowed: with no due date and no past-due mark it is still "Not sent yet".
        out = self.project / "run-outputs" / RUN
        register = {"as_of": "2026-11-05", "requests": [
            row("alpha-pd", "R-1", clock(state="past_due_reminder", due="2026-10-20", basis="submission_proxy")),
            row("gamma-pd", "R-5", clock(state="past_due_reminder", due="2026-10-16"))]}
        for order in (1, -1):
            with self.subTest(order=order):
                ordered = dict(register, requests=register["requests"][::order])
                put(out / "outcomes/timeline.json", tl.build_timeline(ordered, {"items": []}, [], [], [], run_id=RUN))
                model = self.model()
                listed = cb.render_agency(model, "alpha-pd", today=TODAY)
                self.assertIn('<summary>Request sent<span><strong class="overdue">16 days past due', listed)
                self.assertNotIn("date not known", listed)
                received = cb.render_agency(model, "gamma-pd", today=TODAY)
                self.assertIn('<summary>Sent, date not known<span><strong class="overdue">', received)
                rows = {r["agency_key"]: r for r in cb.board_rows(model, TODAY)}
                self.assertIn("<dt>Where it stands</dt><dd>Request sent</dd>", cb._board_item(rows["alpha-pd"]))
                self.assertIn("<dt>Where it stands</dt><dd>Sent, date not known</dd>",
                              cb._board_item(rows["gamma-pd"]))
                board = cb.render_board(model, TODAY)
                self.assertEqual(board.count("Sent, date not known"), 1)
        unsent = dict(rows["alpha-pd"], due=None, overdue=[])
        self.assertIn("<dt>Where it stands</dt><dd>Not sent yet</dd>", cb._board_item(unsent))

    def test_two_passed_dates_share_one_past_due_line(self):
        # AGE-3184 (sibling of the "Which deadlines passed" fix): the agency page said "Past due. ... This is from our
        # records, not a legal finding." once per passed date. Fails if a request with two passed dates gets two such
        # lines. Nearest allowed: one passed date keeps the same single line; an unknown due date stays its own line.
        statutory = {"kind": "statutory_date_passed", "date": "2026-10-16"}
        promised = {"kind": "promised_date_passed", "date": "2026-10-30"}
        for marks in ([statutory, promised], [promised, statutory]):
            lines = cb._plain_marks({"overdue_marks": marks, "extension_chain": {}})
            self.assertEqual(len(lines), 1, lines)
            self.assertEqual(lines[0].count("Past due."), 1)
            self.assertEqual(lines[0].count("not a legal finding"), 1)
            self.assertIn("The legal deadline passed on Oct 16, 2026.", lines[0])
            self.assertIn("The date they promised, Oct 30, 2026, has passed.", lines[0])
        self.assertEqual(cb._plain_marks({"overdue_marks": [statutory], "extension_chain": {}}), [
            '<p class="overdue"><strong>Past due.</strong> The legal deadline passed on Oct 16, 2026. This is from our '
            'records, not a legal finding.</p>'])
        unknown = cb._plain_marks({"overdue_marks": [{"kind": "unknown"}, statutory, {"kind": "unknown"}],
                                   "extension_chain": {}})
        self.assertEqual(len(unknown), 2)
        self.assertEqual(unknown[1], '<p class="clock-unknown">We do not know when their answer is due.</p>')

    def test_board_task_does_not_say_not_answered_when_only_a_promised_date_passed(self):
        # Terra RETURN on #2274: an office that answered but missed the date it gave must not read as "has not answered".
        register = {"as_of": "2026-11-05", "requests": [
            row("gamma-pd", "R-9", clock(state="determined", determination_at="2026-10-20"),
                promised={"state": "passed", "date": "2026-11-01"})]}
        put(self.project / "run-outputs" / RUN / "outcomes/timeline.json",
            tl.build_timeline(register, {"items": []}, [], [], [], run_id=RUN))
        rows = cb.board_rows(self.model(), TODAY)
        self.assertEqual(rows[0]["late_kinds"], ["promised_date_passed"])
        task = cb._board_task(rows)
        self.assertIn("<h2>Past due</h2><p>The date GAMMA-PD gave has passed.</p>", task)
        self.assertNotIn("has not answered", task)
        self.assertIn("has not answered", cb._board_task([dict(rows[0], late_kinds=["statutory_date_passed"])]))
        self.assertIn("A date we recorded for GAMMA-PD has passed.",
                      cb._board_task([dict(rows[0], late_kinds=["some_new_kind"])]))

    def test_plain_step_never_shows_internal_codes(self):
        for action, owner, words in (
                ("approve, edit or reject the pending followup-missing-records draft", "G",
                 "Review the draft: Ask for missing records."),
                ("approve, edit or reject the pending some-new-kind draft", "G", "Review the draft."),
                ("send the approved reply-extension draft yourself (sending stays manual)", "G",
                 "Send the approved letter from your own email."),
                ("wait for the agency; the determination period is running", "agency", "Wait for their answer."),
                ("tracker note: call Sgt_Smith re R-9", "coordinator", "The team records the agency's reply."),
                (None, "agency", "Open the agency to see the next step.")):
            with self.subTest(action=action):
                self.assertEqual(cb.plain_step(action, owner), words)

    def test_agency_opens_one_eligible_draft_even_when_the_first_request_is_someone_elses_work(self):
        # The first request belongs to the coordinator. The timeline's draft id is stale.
        # Picking either one without consulting the approval queue misdirects the operator.
        for number, agency in enumerate(("elsewhere", "alpha-pd"), 1):
            row = approval_queue.add_draft(self.project, item_id=f"{number:064x}", kind="reply-extension",
                                           agency_id=agency, request_id="R-2", body="Private body sentinel",
                                           evidence={"why": "Fictional reason"}, source_run_id=RUN)
        # A pending draft without its independent check stays in history.
        status, held = served_agency(self.project, "alpha-pd")
        self.assertEqual(status, 200)
        self.assertNotIn("/approve?id=", held)
        self.assertIn('href="/drafts?agency=alpha-pd">Check draft history', held)
        # A held draft is nothing to approve: the box says so in plain words, never "appears in the timeline".
        self.assertIn("<p>Nothing to approve now. The request below may show an older step, so check the draft "
                      "history first.</p>", held)
        self.assertNotIn("appears in the timeline", held)
        reviewed_mail(self, self.project)
        status, page = served_agency(self.project, "alpha-pd")
        self.assertEqual(status, 200)
        self.assertEqual(re.findall(r'class="task-primary" href="([^"]+)"', page), ["/approve?id=" + row["id"]])
        self.assertIn("<h1>ALPHA-PD</h1>", page)
        self.assertIn("Next for you · Request 2", page)
        self.assertIn("A draft is ready for you to approve: Reply to an extension.", page)
        self.assertNotIn("Private body sentinel", page)
        self.assertNotIn("<form", page)
        self.assertLess(page.index("Review and approve"), page.index("<h2>Requests</h2>"))
        self.assertLess(page.rindex("What happened, oldest first"), page.index('class="agency-links"'))
        self.assertIn('href="/next-steps">All next steps</a>', page)
        self.assertEqual(re.findall(r'<details id="request-(\d+)"( open)?><summary>Request ', page),
                         [('1', ''), ('2', ' open')])
        self.assertNotIn("Request R-2", page.split("<details id=\"request-1\"><summary>Request ", 1)[0])
        for query in ("&request=", "&request=R-2&request=R-1", "&request=R-1&request=R-2"):
            with self.subTest(query=query):
                status, page = served_agency(self.project, "alpha-pd", query)
                self.assertEqual(status, 200)
                self.assertNotRegex(page, r'<details id="request-\d+" open>')

    def test_automatic_history_requires_one_request_and_respects_an_explicit_link(self):
        model = self.model()
        model["agency_draft"] = {"id": "a" * 64, "request": "R-2", "description": "A letter is ready."}

        def opened(reference=None):
            body = cb.render_agency(model, "alpha-pd", request=reference)
            return re.findall(r'<details id="request-(\d+)" open>', body)

        self.assertEqual(opened("R-1"), ["1"])
        self.assertEqual(opened("missing"), [])
        # An office can have a tracker and a ledger reference for the same request.
        rows = [r for r in cb._requests(model) if r["agency_key"] == "alpha-pd"]
        rows[1]["ledger_request_id"] = "case-two"
        model["agency_draft"]["request"] = "case-two"
        self.assertEqual(opened(), ["2"])
        rows[0]["ledger_request_id"] = "case-two"
        self.assertEqual(opened(), [])
        self.assertEqual(opened("case-two"), [])
        self.assertNotIn("Next for you · Request", cb.render_agency(model, "alpha-pd"))
        model["agency_draft"]["request"] = None
        self.assertEqual(opened(), [])

    def test_the_team_step_reads_the_same_on_the_agency_page_and_the_agencies_list(self):
        # AGE-3184 census 12-16: the agency page said "Next for the coordinator / Prepare a follow-up with sources for
        # review." while the Agencies list said "Waiting for the team" and "The team writes a follow-up for you to
        # review." Contract: for each step the team owns, the agency box is headed "Next for the team" and says the
        # Agencies list's own words for that step; never "coordinator" in what G reads.
        from html import escape

        from tests.records.test_console_copy import visible_text  # imported here: that module imports this one
        for action in ("draft a cited follow-up for review", "resolve missing or conflicting scope, identity or dates",
                       "establish the clock for this request", "an agency reply arrived; record the reply"):
            with self.subTest(action=action):
                model = self.model()
                model["agency_draft"] = {}
                row = cb._requests(model)[0]
                model["timeline"]["doc"]["requests"] = [row]
                row.update(closed=False, overdue_marks=[], next_action={"owner": "coordinator", "action": action})
                words = cb.plain_step(action, "coordinator")
                self.assertTrue(words.startswith("The team "))
                first = cb.render_agency(model, "alpha-pd").split('<section aria-label="Request 1">')[0]
                self.assertIn("<h2>Next for the team</h2><p>%s</p>" % escape(words), first)
                self.assertNotIn("coordinator", visible_text(first))
                board = cb.render_board(model, TODAY)
                self.assertIn(words, visible_text(board))
                self.assertIn("Waiting for the team", visible_text(board))

    def test_one_request_does_not_repeat_the_next_step_the_top_box_says(self):
        """AGE-3184 census 12-16: an agency with one request read "Next for the team / The team writes a follow-up for
        you to review." at the top and "Next step / The team writes a follow-up for you to review." in the request.
        Contract: one request + the same words at the top -> the request has no Next step line (its other lines stay);
        a second request, or different top words (a draft to review, waiting on the agency), keeps it."""
        from html import escape
        action = "draft a cited follow-up for review"
        words = escape(cb.plain_step(action, "coordinator"))

        def page(rows, draft=None, promised=()):
            model = self.model()
            model["agency_draft"] = {} if draft is None else draft
            model["timeline"]["doc"]["requests"] = rows
            for r in rows:
                r.update(closed=False, overdue_marks=[])
                if promised:
                    r["events"] = list(r["events"]) + [{"type": "promised date", "date": "2026-11-01",
                                                        "summary": "promised a reply", "new_dates": list(promised),
                                                        "source": {"kind": "manual"}}]
            return cb.render_agency(model, "alpha-pd")

        base = self.model()
        one = copy.deepcopy(cb._requests(base)[0])
        one["next_action"] = {"owner": "coordinator", "action": action}
        alone = page([one])
        top, request = alone.split('<section aria-label="Request 1">', 1)
        self.assertIn("<h2>Next for the team</h2><p>%s</p>" % words, top)
        self.assertNotIn("<dt>Next step</dt>", request)
        self.assertNotIn(words, request.split('<details class="tech">', 1)[0])
        self.assertNotRegex(alone, r"<dl>\s*</dl>")
        promised = page([copy.deepcopy(one)], promised=["2026-11-20"])  # the request's other lines stay
        self.assertRegex(promised, r"<dl>\s*<dt>They promised to reply by</dt>")
        self.assertNotIn("<dt>Next step</dt>", promised)
        other = copy.deepcopy(one)
        other.update(request_id="R-9", ledger_request_id="L-R-9")
        for rows in ([copy.deepcopy(one), other], [other, copy.deepcopy(one)]):  # two requests: each says its step
            both = page(rows)
            self.assertEqual(both.count("<dt>Next step</dt><dd>%s</dd>" % words), 2)
        waiting = copy.deepcopy(one)
        waiting["next_action"] = {"owner": "agency", "action": "wait"}
        self.assertIn("<dt>Next step</dt>", page([waiting]))  # top says "Check the deadlines below ..."
        drafted = page([copy.deepcopy(one)], draft={"id": "d1", "description": "Ask for missing records",
                                                     "request": one["request_id"]})
        self.assertIn("<h2>Next for you</h2>", drafted)
        self.assertIn("<dt>Next step</dt><dd>%s</dd>" % words, drafted)

    def test_agency_status_and_references_do_not_masquerade_as_tasks(self):
        # An unknown date or agency key must not be presented as a verified date or a name.
        model = self.model()
        model["agency_draft"] = {}
        row = cb._requests(model)[0]
        model["timeline"]["doc"]["requests"] = [row]
        row.update(agency="a" * 64, clocks=clock(state="unknown"), overdue_marks=[],
                   next_action={"owner": "agency", "action": "wait"})
        page = cb.render_agency(model, "alpha-pd")
        first, details = page.split('<section aria-label="Request 1">')
        self.assertIn("<h1>Agency requests</h1>", first)
        self.assertNotIn("a" * 64, first)
        self.assertNotIn("Estimated due date", first)
        self.assertIn("Due date unknown", first)
        self.assertIn("Waiting for the agency", first)
        self.assertNotIn('class="task-primary"', first)
        self.assertIn("Agency reference alpha-pd", details)
        self.assertIn("How we estimated the dates", details)
        self.assertIn("What the last report said", details)
        self.assertIn('href="/manual-event?agency=alpha-pd&amp;request=R-1"', details)
        row.update(agency="Harbor <East> & Bay", closed=True)
        page = cb.render_agency(model, "alpha-pd")
        self.assertIn("<h1>Harbor &lt;East&gt; &amp; Bay</h1>", page)
        self.assertIn("Requests closed", page)
        self.assertNotIn('class="task-primary"', page)
        # Older exports may have only the ledger reference. Do not turn a
        # missing request into a "None" link that cannot open a manual event.
        row.update(request_id=None, ledger_request_id="case / 7")
        self.assertIn('href="/manual-event?agency=alpha-pd&amp;request=case+%2F+7"',
                      cb.render_agency(model, "alpha-pd"))
        row.update(ledger_request_id=None)
        self.assertNotIn('href="/manual-event?', cb.render_agency(model, "alpha-pd"))

    def test_timeline_cannot_reoffer_unverified_or_recorded_approvals(self):
        source = mock.Mock()
        source.ask_history.return_value = None
        model = self.model()
        row = dict(id="e" * 64, agency_id="alpha-pd", request_id="R-2", status="pending", kind="reply-extension")
        # Reach the independent status, duplicate and malformed ID checks.
        self.enterContext(mock.patch("campaign_tool.records.ask_gate.eligible", return_value=True))
        source.queue_rows.return_value = [row]
        self.assertEqual(cb._agency_draft(self.project, source, model, "alpha-pd")["id"], row["id"])
        for fields in (dict(approval_unverified=True), dict(pending_apply="pending apply: phone_approve"),
                       dict(pending_apply="pending apply: approve"),
                       dict(pending_apply="pending apply: edit_click_approve"), dict(status="approved"),
                       dict(agency_id="other"), dict(kind="message_link")):
            with self.subTest(fields=fields):
                source.queue_rows.return_value = [row | fields]
                model["agency_draft"] = cb._agency_draft(self.project, source, model, "alpha-pd")
                page = cb.render_agency(model, "alpha-pd")
                self.assertNotIn("/approve?id=", page)
                history = "/drafts" if fields.get("agency_id") == "other" else "/drafts?agency=alpha-pd"
                self.assertIn('href="%s">Check draft history' % history, page)
        source.queue_rows.return_value = [row | {"id": 'invalid" href="/unexpected'}]
        self.assertIsNone(cb._agency_draft(self.project, source, model, "alpha-pd"))
        source.queue_rows.return_value = [row, row | {"agency_id": "other"}]
        self.assertIsNone(cb._agency_draft(self.project, source, model, "alpha-pd"))
        source.queue_rows.side_effect = OSError("private error")
        model["agency_draft"] = cb._agency_draft(self.project, source, model, "alpha-pd")
        page = cb.render_agency(model, "alpha-pd")
        self.assertIn("Draft status unavailable", page)
        self.assertNotIn("private error", page)
        self.assertNotIn("/approve?id=", page)

    def test_the_agency_box_says_a_ready_draft_is_ready_in_a_sentence(self):
        """AGE-3184 census of main 12-18 (throwaway copy, GET only): the agency box read "Next for you / Letter / Review
        draft" for both letters Home lists to approve: a bare kind name over the button. Contract: a draft ready for G
        is said in a sentence ("A letter is ready for you to approve."; another kind names itself after a colon) and
        the button reads "Review and approve", as Home's for the same draft. Nearest allowed: a draft not ready (its
        check not passed) keeps "Check draft history" and never says ready."""
        from tests.records.test_console_copy import visible_text  # imported here: that module imports this one
        source = mock.Mock()
        source.ask_history.return_value = None
        model = self.model()
        row = dict(id="e" * 64, agency_id="alpha-pd", request_id="R-2", status="pending")
        eligible = self.enterContext(mock.patch("campaign_tool.records.ask_gate.eligible", return_value=True))
        for kind, words in (("correspondence-draft", "A letter is ready for you to approve."),
                            ("reply-extension", "A draft is ready for you to approve: Reply to an extension.")):
            with self.subTest(kind=kind):
                source.queue_rows.return_value = [row | {"kind": kind}]
                model["agency_draft"] = cb._agency_draft(self.project, source, model, "alpha-pd")
                top = cb.render_agency(model, "alpha-pd").split('<section aria-label="Request 1">')[0]
                self.assertRegex(top, r"<h2>Next for you[^<]*</h2><p>%s</p>" % re.escape(words))
                self.assertIn('<a class="task-primary" href="/approve?id=%s">Review and approve</a>' % row["id"], top)
                self.assertNotIn("Review draft", top)
                self.assertNotIn("<p>Letter</p>", top)
        eligible.return_value = False
        source.queue_rows.return_value = [row | {"kind": "correspondence-draft"}]
        model["agency_draft"] = cb._agency_draft(self.project, source, model, "alpha-pd")
        held = visible_text(cb.render_agency(model, "alpha-pd"))
        self.assertIn("Check draft history", held)
        self.assertNotIn("ready for you to approve", held)
        self.assertNotIn("Review and approve", held)
        # Mixed, both orders: a held letter beside a ready reply. Only the ready one is said, with its own kind.
        other = row | {"id": "f" * 64, "kind": "reply-extension"}
        eligible.return_value = None
        eligible.side_effect = lambda data, r: r["id"] == other["id"]
        for rows in ([row | {"kind": "correspondence-draft"}, other], [other, row | {"kind": "correspondence-draft"}]):
            with self.subTest(first=rows[0]["kind"]):
                source.queue_rows.return_value = rows
                model["agency_draft"] = cb._agency_draft(self.project, source, model, "alpha-pd")
                top = cb.render_agency(model, "alpha-pd").split('<section aria-label="Request 1">')[0]
                self.assertIn("A draft is ready for you to approve: Reply to an extension.", top)
                self.assertNotIn("A letter is ready", top)
                self.assertIn('href="/approve?id=%s">Review and approve</a>' % other["id"], top)
                self.assertNotIn("/approve?id=%s" % row["id"], top)

    def test_agency_names_an_approved_letter_in_drafts_as_home_does(self):
        """AGE-3184 census 12-17 and 12-18 (throwaway copy, GET only): Cal Poly's page said "A draft appears in the
        timeline. Check its latest status first." while Home said "1 approved letter may still be in your Drafts
        folder. If it is, send it from your email." and named Cal Poly. Contract: the letters Home names under "Check
        your Drafts folder" (Home's own reader, same rows) are the letters this box names, in Home's words, with a
        link to the first; a copy seen sent or a failed or unreadable copy names none; a letter to approve still comes
        first."""
        from campaign_tool.records import console_home, mail_drafts
        from tests.records.test_console_copy import visible_text  # imported here: that module imports this one
        source = mock.Mock()
        source.ask_history.return_value = None
        source.send_results.return_value = []
        model = self.model()
        row = dict(id="e" * 64, agency_id="alpha-pd", request_id="R-2", status="approved", kind="reply-extension",
                   revision=2)
        other = row | {"id": "f" * 64}

        def placed(ident=row["id"], **extra):
            return {"queue_id": ident, "revision": 2, "state": "placed", "at": "2026-11-04T20:00:00Z", **extra}

        def page(rows, copies):
            source.queue_rows.return_value = rows
            source.mail_drafts.return_value = copies
            model["agency_draft"] = cb._agency_draft(self.project, source, model, "alpha-pd")
            return cb.render_agency(model, "alpha-pd")

        def home_ids(rows):  # Home's own reader over the same rows
            state = console_home.in_drafts_model({"queue": {"state": "ok", "rows": rows}}, source)
            return [r["id"] for r in state["rows"]]

        one = page([row], [placed()])
        self.assertEqual(model["agency_draft"]["in_drafts"], [row["id"]])
        self.assertEqual(model["agency_draft"]["in_drafts"], home_ids([row]))
        self.assertIn("<h2>Next for you</h2><p>An approved letter may still be in your Drafts folder. If it is, send "
                      "it from your email.</p>", one)
        self.assertEqual(re.findall(r'class="task-primary" href="([^"]+)">Open the letter<', one),
                         ["/review?id=" + row["id"]])
        self.assertNotIn("appears in the timeline", one)
        two = page([row, other], [placed(), placed(other["id"])])
        self.assertEqual(model["agency_draft"]["in_drafts"], home_ids([row, other]))
        self.assertIn("2 approved letters may still be in your Drafts folder. Send any that are still there from "
                      "your email.", visible_text(two))
        self.assertIn('href="/review?id=%s">Open the first letter<' % row["id"], two)
        # Mixed, both orders: one letter seen sent from the mailbox, one still in Drafts. Only the second is named.
        sent = {"at": "2026-11-04T21:00:00Z"}
        for rows in ([row, other], [other, row]):
            with self.subTest(first=rows[0]["id"][0]):
                mixed = page(rows, [placed(sent_from_mail=sent), placed(other["id"])])
                self.assertEqual(model["agency_draft"]["in_drafts"], [other["id"]])
                self.assertEqual(re.findall(r'class="task-primary" href="([^"]+)"', mixed), ["/review?id=" + other["id"]])
                self.assertIn("An approved letter may still be", mixed)
        for label, rows, copies in (
                ("seen sent", [row], [placed(sent_from_mail=sent)]),
                ("copy failed", [row], [placed(state="failed")]),
                ("no copy", [row], []),
                ("pending, not approved", [row | {"status": "pending"}], [placed()]),
                ("another office", [row | {"agency_id": "other"}], [placed()])):
            with self.subTest(label):
                shown = page(rows, copies)
                self.assertNotIn("in_drafts", model["agency_draft"] or {})
                self.assertNotIn("may still be in your Drafts", shown)
        source.mail_drafts.side_effect = mail_drafts.MailDraftError("mail_drafts_invalid")
        self.assertNotIn("may still be in your Drafts", page([row], []))
        self.assertEqual(model["agency_draft"], {"history": "/drafts?agency=alpha-pd"})
        source.mail_drafts.side_effect = None
        # A letter waiting for approval still comes first.
        self.enterContext(mock.patch("campaign_tool.records.ask_gate.eligible", return_value=True))
        pending = row | {"id": "a" * 64, "status": "pending"}
        first = page([pending, row], [placed()])
        self.assertEqual(re.findall(r'class="task-primary" href="([^"]+)"', first), ["/approve?id=" + pending["id"]])
        self.assertNotIn("may still be in your Drafts", first)

    def test_agency_links_only_to_the_office_that_will_receive_the_draft(self):
        # Home and draft history share this projection. A filing label alone
        # must never surface another office's draft after a shared request splits.
        from campaign_tool.records import console_oversight
        row = dict(id="e" * 64, agency_id="filing-pd", request_id="R-2", status="pending", kind="reply-extension")
        state = {"state": "ok", "rows": [row], "mail_offices": {row["id"]: ("alpha-pd", "Alpha Police")}}
        model = self.model()
        with mock.patch.object(console_oversight, "_load_queue", return_value=state):
            def draft(agency):
                source = mock.Mock(**{"send_results.return_value": [], "mail_drafts.return_value": []})  # no copies
                return cb._agency_draft(self.project, source, model, agency)
            self.assertEqual(draft("alpha-pd"), {"history": "/drafts"})
            state["ready_mail"] = {row["id"]}
            self.assertEqual(draft("alpha-pd")["id"], row["id"])
            self.assertEqual(draft("filing-pd"), {"history": "/drafts"})
            row.update(status="approved")
            # Draft history filters by the filing agency, so a filtered link would miss this draft.
            self.assertEqual(draft("alpha-pd"), {"history": "/drafts"})
            row.update(status="pending")
            state["mail_offices"][row["id"]] = ("", "Unconfirmed office")
            for key in ("alpha-pd", "filing-pd"):
                self.assertEqual(draft(key), {"history": "/drafts"})
            state["mail_offices"] = None
            self.assertIsNone(draft("filing-pd"))
            self.assertEqual(row["agency_id"], "filing-pd")

    def test_reassigned_office_history_link_opens_a_list_that_shows_the_draft(self):
        # A draft filed under one agency but mailed to another, already approved.
        # The history link must open, and the list it opens must include that draft.
        from campaign_tool.records import console_oversight
        draft = approval_queue.add_draft(self.project, item_id="f" * 64, kind="reply-extension",
                                         agency_id="filing-pd", request_id="R-2", body="Private body sentinel",
                                         evidence={"why": "Fictional reason"}, source_run_id=RUN)
        real = console_oversight._load_queue

        def reassigned(project, source, run_id=None):
            state = real(project, source, run_id)
            for row in state["rows"]:
                row["status"] = "approved"
            return dict(state, mail_offices={draft["id"]: ("alpha-pd", "Alpha Police")})

        server = serve_export(self.project, RUN, actor="op", system=False)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        def get(path):
            with closing(http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=5)) as conn:
                conn.request("GET", path)
                r = conn.getresponse()
                return r.status, r.read().decode()

        with mock.patch.object(console_oversight, "_load_queue", reassigned):
            for unrelated in (False, True):
                if unrelated:  # another alpha-pd draft makes the filtered list valid but missing this draft
                    approval_queue.add_draft(self.project, item_id="b" * 64, kind="reply-extension",
                                             agency_id="alpha-pd", request_id="R-1", body="Other body",
                                             evidence={"why": "Fictional reason"}, source_run_id=RUN)
                with self.subTest(unrelated=unrelated):
                    status, page = get("/agency?agency=alpha-pd")
                    self.assertEqual(status, 200)
                    target, = re.findall(r'class="task-primary" href="([^"]+)">Check draft history', page)
                    status, history = get(target.replace("&amp;", "&"))
                    self.assertEqual(status, 200)
                    self.assertIn("/review?id=" + draft["id"], history)
                    self.assertNotIn("Private body sentinel", history)

    def test_tier1_status_and_agency_page_clocks_and_marks(self):
        m = self.model()
        self.assertNotEqual(cb.board_rows(m, TODAY)[0]["tier1"], "not available")
        page = cb.render_agency(m, "alpha-pd")
        for text in ("recorded_receipt", "OVERDUE", tl.OVERDUE_LABEL, "extension total exceeds 14 days on our records",
                     "2026-12-20", "Stage", "Next action", 'href="mid:m1@example.test"', "tier"):
            self.assertIn(text, page)  # the raw report stays in the collapsed technical boxes
        for text in ("<strong>Past due.</strong> The legal deadline passed on Oct 20, 2026.",
                     "<strong>Their extensions add up to more than 14 days</strong>",
                     "<summary>Request 1 · They took more time<span>", "From our <a href=\"mid:m1@example.test\">"):
            self.assertIn(text, page)  # and the same facts in plain words
        self.assertNotIn("<dt>Where it stands</dt>", page)  # the title already says it (AGE-3184)
        self.assertNotIn("tracker:beta sheriff / coroner", page.replace('href="/documents?agency=alpha-pd"', ""))
        self.assertLess(page.index("2026-09-20"), page.index("2026-10-01"))  # oldest first
        self.assertLess(page.index("Sep 20, 2026"), page.index("Oct 1, 2026"))

    def test_an_agency_with_one_request_does_not_number_it(self):
        # AGE-3184 census of main 12-17: the Highway Patrol's page read "Requests / Open a request to check the dates
        # and sources. / Request 1 · Sent, date not known" for its only request, while the Agencies list names no
        # number for an office with one request. Contract: one request reads "The request", its title is where it
        # stands; two or more keep "Requests" and "Request N · ...". Its anchor (request-1) and box are unchanged.
        m = self.model()
        m["timeline"]["doc"]["requests"] = [r for r in m["timeline"]["doc"]["requests"]
                                            if (r.get("agency_key"), r.get("request_id")) != ("alpha-pd", "R-2")]
        one = cb.render_agency(m, "alpha-pd", today=TODAY)
        self.assertIn('<h2>The request</h2><p class="muted">Open it to check the dates and sources.</p>', one)
        self.assertIn('<details id="request-1"><summary>They took more time<span>', one)
        self.assertIn('<section aria-label="Request 1">', one)
        for phrase in ("<h2>Requests</h2>", "Open a request", "<summary>Request 1", "Request 2"):
            self.assertNotIn(phrase, one)
        # A request whose stage has no plain words is called "The request", never left without a title.
        m["timeline"]["doc"]["requests"][0] = dict(m["timeline"]["doc"]["requests"][0], stage="not-a-stage")
        self.assertIn('<details id="request-1"><summary>The request<span>', cb.render_agency(m, "alpha-pd"))
        # Nearest allowed: two requests keep their numbers.
        two = cb.render_agency(self.model(), "alpha-pd", today=TODAY)
        self.assertIn('<h2>Requests</h2><p class="muted">Open a request to check the dates and sources.</p>', two)
        self.assertIn("<summary>Request 1 · They took more time<span>", two)
        self.assertIn('<details id="request-2"><summary>Request 2', two)
        self.assertNotIn("<h2>The request</h2>", two)

    def test_escaping_and_no_action_forms(self):
        page = cb.render_agency(self.model(), "tracker:beta sheriff / coroner")
        self.assertIn("&lt;b&gt;called&lt;/b&gt;", page)
        self.assertNotIn("<b>called</b>", page)
        self.assertNotIn("<form", page + cb.render_board(self.model(), TODAY))

    def test_missing_stale_or_malformed_timeline_is_named(self):
        for mutate, code in (("drop", "missing"), ("stale", "run_mismatch"), ("shape", "shape_invalid"),
                             ("schema", "schema_invalid")):
            with self.subTest(code=code):
                tmp = tempfile.TemporaryDirectory()
                self.addCleanup(tmp.cleanup)
                project = Path(tmp.name)
                build(project, drop=("outcomes/timeline.json",) if mutate == "drop" else ())
                path = project / "run-outputs" / RUN / "outcomes" / "timeline.json"
                if mutate != "drop":
                    doc = json.loads(path.read_text())
                    if mutate == "stale":
                        doc["run_id"] = "other"
                    elif mutate == "shape":
                        doc["requests"][0]["events"] = None
                    else:
                        doc["schema"] = "nope"
                    put(path, doc)
                m = cb.load(project, RUN)
                self.assertEqual(m["timeline"]["code"], code)
                page = cb.render_board(m, TODAY)
                self.assertIn("the request timeline: unavailable", page)
                self.assertIn("We could not load the request list", page)
                self.assertIn("the request timeline: unavailable", cb.render_agency(m, "alpha-pd"))

    def test_other_source_missing_degrades_alone(self):
        build(self.project, drop=("outcomes/release-links.json", "outcomes/response-items.json"))
        (self.project / "run-outputs" / RUN / "outcomes" / "release-links.json").unlink(missing_ok=True)
        (self.project / "run-outputs" / RUN / "outcomes" / "response-items.json").unlink(missing_ok=True)
        m = self.model()
        rows = cb.board_rows(m, TODAY)
        self.assertEqual(len(rows), 4)
        self.assertEqual(rows[0]["tier1"], "not available")
        self.assertIsNone(cb.counters(m, rows, TODAY)["links_expiring_14d"])
        self.assertIn("release links: unavailable", cb.render_board(m, TODAY))
        # AGE-3184 live census 12-15: 15 of 18 live rows said "Logs and audits: Not known". Fails if an unread state
        # comes back as a row on the list, or reads as a "none". Nearest allowed: a read state is still shown.
        page = cb.render_board(m, TODAY)
        self.assertNotIn("<dt>Logs and audits</dt>", page)
        self.assertNotIn("not asked for", page)

    def test_logs_and_audits_in_words(self):
        # AGE-3184 live census 12-15: the list showed the raw "logs: not asked; audits: not asked". Nearest allowed: a
        # line of another shape is shown as it is, never guessed into words.
        rows = cb.board_rows(self.model(), TODAY)
        self.assertNotEqual(rows[0]["tier1"], "not available")
        page = cb.render_board(self.model(), TODAY)
        self.assertIn("<dt>Logs and audits</dt><dd>%s</dd>" % cb._logs_words(rows[0]["tier1"]), page)
        self.assertNotRegex(page, r"<dd>logs: [a-z ]+; audits: ")
        for line, words in (("logs: not asked; audits: not asked", "Both not asked for"),
                            ("logs: produced; audits: open", "Logs received; audits not all received"),
                            ("logs: not rated; audits: produced", "Logs not checked yet; audits received"),
                            ("logs: produced; audits: produced", "Both received"),
                            ("logs: shredded; audits: open", "logs: shredded; audits: open"),
                            ("something else", "something else")):
            self.assertEqual(cb._logs_words(line), words)

    def test_unknown_clock_is_not_called_overdue(self):
        path = self.project / "run-outputs" / RUN / "outcomes" / "timeline.json"
        doc = json.loads(path.read_text())
        doc["requests"][1]["overdue_marks"] = [{"kind": "unknown", "date": None, "basis": "unknown", "label": "x"}]
        put(path, doc)
        r2 = [r for r in cb.board_rows(self.model(), TODAY) if r["request_id"] == "R-2"][0]
        self.assertEqual((r2["overdue"], r2["clock_unknown"]), ([], True))

    def test_agency_page_renders_unknown_clock_without_overdue_assertion(self):
        path = self.project / "run-outputs" / RUN / "outcomes" / "timeline.json"
        doc = json.loads(path.read_text())
        doc["requests"][1]["overdue_marks"] = [{"kind": "unknown", "date": None, "basis": "unknown", "label": "no date"}]
        put(path, doc)
        page = cb.render_agency(self.model(), "alpha-pd")
        self.assertIn("Clock unknown: no date", page)
        self.assertNotIn("<strong>OVERDUE</strong> unknown", page)

    def test_a_draft_event_says_what_happened_to_it_then_its_kind(self):
        # AGE-3184 live census 12-15: What happened opened with "Draft: Letter, approved" and "Draft: Letter, rejected".
        # Contract: "Draft approved: Letter", "Draft turned down: Letter" (the word a letter's page uses), "Draft" kept
        # so an action kind never reads as the agency's act; no kind reads "Draft approved"; an unknown status says so.
        # Census of main 6678b5a6 (12-18): a letter names its kind where the noun is ("Draft letter approved"), never
        # ": Letter" at the end; other kinds keep "Draft <what happened>: <kind>".
        # Fails if "Draft:" or "rejected" comes back, or a kind is lost.
        def words(kind, status):
            return cb.event_words({"type": "draft", "date": "2026-12-11", "draft_kind": kind, "draft_status": status})

        self.assertEqual(words("correspondence-draft", "approved"), "Draft letter approved")
        self.assertEqual(words("correspondence-draft", "rejected"), "Draft letter turned down")
        self.assertEqual(words("correspondence-draft", "sent"), "Draft letter written, then sent")
        self.assertEqual(words("correspondence-draft", "pending"), "Draft letter not decided at the last update")
        self.assertEqual(words("reply-extension", "sent"), "Draft written, then sent: Reply to an extension")
        self.assertEqual(words("first-request", "pending"), "Draft not decided at the last update: First request")
        self.assertEqual(words(None, "approved"), "Draft approved")
        self.assertEqual(words("correspondence-draft", "odd"), "Draft letter status not known")
        for kind in ("correspondence-draft", None):
            for status in ("approved", "rejected", "sent", "pending", None):
                self.assertNotIn("Draft:", words(kind, status))
                self.assertNotIn("rejected", words(kind, status))
                self.assertNotIn(": Letter", words(kind, status))

    def test_a_filed_email_reads_without_the_request_reference(self):
        # AGE-3184 census 12-16: What happened and the agency page read "They acknowledged receipt for 26-325", "We
        # sent the request for P003160-121526" and "Separate portal entry 26-326 duplicates request 26-325." on rows
        # that already name the agency and request (whose reference stays in Technical details). Contract: each filed
        # email reads in its own words with no reference; the line reporting a second portal entry keeps that entry's
        # number (the one thing G may need to ask the office about it), the line saying it was closed does not; an
        # unknown kind still falls back to the event's type. Fails if a reference comes back or a duplicate loses what
        # it is.
        from campaign_tool.records.outcomes.mail_views import WORDS
        from tests.records.test_console_copy import banned_words
        filed = {"type": "received", "date": "2026-12-15", "source": {"kind": "received_item"}}
        for kind, words in WORDS.items():
            for ref in ("26-325", "P003160-121526", None, "not a number"):
                with self.subTest(kind=kind, ref=ref):
                    self.assertEqual(cb.event_words(dict(filed, mail_kind=kind, reference=ref)), words)
        submission = dict(filed, mail_kind="submission", reference="26-325", duplicate="26-326")
        closed = dict(submission, mail_kind="duplicate_closed")
        self.assertEqual(cb.event_words(submission), "A second portal entry, number 26-326, repeats this request.")
        self.assertEqual(cb.event_words(closed), "The portal closed a second entry for this request.")
        self.assertEqual(cb.event_words(dict(submission, duplicate="odd text")), WORDS["submission"])
        self.assertEqual(cb.event_words(dict(filed, mail_kind="new_kind", reference="26-325")),
                         cb.EVENT_WORDS["received"])
        lines = cb._event_lines([dict(filed, mail_kind="acknowledgement", reference="26-325"), submission, closed],
                                "/documents?agency=alpha-pd")
        self.assertEqual(len(lines), 3)
        shown = "".join(lines)
        self.assertNotIn("26-325", shown)
        self.assertEqual(shown.count("26-326"), 1)
        self.assertIn("<span>They acknowledged receipt</span>", shown)
        self.assertEqual(banned_words(shown), [])

    def test_register_only_extension_keeps_its_notice_date_unknown(self):
        # outcomes/timeline.py dates a tracker-only extension by its calculated limit; it holds no notice date, and the
        # limit is our count, never a new due date the agency gave (RETURN #2286).
        page = cb.render_agency(self.model(), "tracker:beta sheriff / coroner")
        self.assertIn("<li><strong>Notice date not known</strong><span>They said they need more time. By our count, "
                      "the latest reply date with the extra time is Nov 23, 2026</span>", page)
        self.assertNotIn("<strong>Nov 23, 2026</strong><span>They said they need more time", page)
        self.assertNotIn("New due date", page)
        self.assertIn("extension recorded in the register (no notice date held)", page)
        self.assertEqual(cb.event_words({"type": "extension notice", "date": None, "source": {"kind": "register"}}),
                         "They said they need more time. We could not count the latest reply date")

    def test_documents_links_work_for_tracker_keys(self):
        m = self.model()
        plain = cb.render_agency(m, "alpha-pd")
        self.assertIn('href="/documents?agency=alpha-pd"', plain)
        page = cb.render_agency(m, "tracker:beta sheriff / coroner")
        self.assertIn('href="/documents"', page)
        self.assertNotIn("/documents?agency=tracker", page)
        m["aliases"] = {"state": "ok", "map": {"alias-pd": "alpha-pd"}}
        self.assertIn('href="/documents?agency=alias-pd"', cb.render_agency(m, "alias-pd"))

    def test_last_contact_ignores_promised_dates(self):
        row_ = {"events": [
            {"type": "received", "date": "2026-10-01", "source": {"kind": "received_item"}},
            {"type": "promised date", "date": "2026-11-03", "new_dates": ["2026-11-03"], "source": {"kind": "received_item"}}]}
        self.assertEqual(cb._last_contact(row_, TODAY), 35)

    def test_malformed_nested_timeline_fields_degrade_as_unavailable(self):
        path = self.project / "run-outputs" / RUN / "outcomes" / "timeline.json"
        base = json.loads(path.read_text())
        for name, mutate in (
                ("null event", lambda d: d["requests"][0].__setitem__("events", [None])),
                ("event type", lambda d: d["requests"][0]["events"][0].__setitem__("type", 5)),
                ("new_dates", lambda d: d["requests"][0]["events"][0].__setitem__("new_dates", [1])),
                ("mark", lambda d: d["requests"][0].__setitem__("overdue_marks", [None])),
                ("mark missing label", lambda d: d["requests"][0].__setitem__("overdue_marks", [{"kind": "statutory"}])),
                ("mark null label", lambda d: d["requests"][0].__setitem__("overdue_marks", [{"kind": "statutory", "label": None}])),
                ("chain new_dates", lambda d: d["requests"][0].__setitem__("extension_chain", {"new_dates": [1]})),
                ("clocks", lambda d: d["requests"][0].__setitem__("clocks", [])),
                ("source", lambda d: d["requests"][0]["events"][0].__setitem__("source", "x"))):
            with self.subTest(name):
                doc = json.loads(json.dumps(base))
                mutate(doc)
                put(path, doc)
                m = self.model()
                self.assertEqual(m["timeline"], {"state": "unavailable", "code": "shape_invalid"})
                self.assertIn("We could not load the request list", cb.render_board(m, TODAY))
                self.assertIn("the request timeline: unavailable", cb.render_agency(m, "alpha-pd"))

    def test_panel_routes(self):
        server = serve_export(self.project, RUN, actor="op", system=False)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        port = server.server_address[1]

        def get(path, host=None):
            with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=5)) as conn:
                conn.putrequest("GET", path, skip_host=True)
                conn.putheader("Host", host or "127.0.0.1:%d" % port)
                conn.endheaders()
                r = conn.getresponse()
                return r.status, r.read().decode()

        status, body = get("/board?filter=overdue")
        self.assertEqual(status, 200)
        self.assertIn("R-1", body)
        self.assertNotIn("R-4", body)
        status, body = get("/agency?agency=" + urllib.parse.quote("tracker:beta sheriff / coroner", safe=""))
        self.assertEqual((status, "R-4" in body), (200, True))
        self.assertEqual(get("/board?filter=bogus")[0], 400)
        self.assertEqual(get("/agency")[0], 400)
        self.assertEqual(get("/agency?agency=nobody")[0], 404)
        self.assertEqual(get("/agency?agency=%s" % ("x" * 300))[0], 400)
        self.assertEqual(get("/agency?agency=a%0Ab")[0], 400)
        status, body = get("/board")  # board links resolve for keys with spaces and slashes
        link = [l for l in body.split('href="') if l.startswith("/agency?")][0].split('"')[0]
        self.assertEqual(get(link.replace("&amp;", "&"))[0], 200)
        self.assertEqual(get("/board", host="evil.test")[0], 403)
        self.assertEqual(get("/documents?agency=alpha-pd")[0], 200)  # Screen C still served
        # A new agency can have a request before any documents are indexed.
        path = self.project / "run-outputs" / RUN / "outcomes" / "timeline.json"
        timeline = json.loads(path.read_text())
        timeline["requests"][0].update(agency_key="new-pd", agency="New Police")
        put(path, timeline)
        self.assertEqual(get("/documents?agency=new-pd")[0], 404)
        status, body = get("/agency?agency=new-pd")
        self.assertEqual(status, 200)
        self.assertNotIn("/documents?agency=new-pd", body)
        self.assertIn('href="/documents">All documents</a>', body)
        self.assertEqual(get("/documents")[0], 200)
        draft = approval_queue.add_draft(self.project, item_id="a" * 64, kind="first-request",
                                         agency_id="new-pd", request_id="R-1", body="New request fixture",
                                         evidence={"why": "Request records"}, source_run_id=RUN)
        reviewed_mail(self, self.project)
        before = server.kept()
        _, page = get("/agency?agency=new-pd")
        target, = re.findall(r'class="task-primary" href="([^"]+)"', page)
        self.assertEqual(target, "/approve?id=" + draft["id"])
        status, review = get(target)
        self.assertEqual(status, 200)
        self.assertIn("New request fixture", review)
        self.assertEqual(get("/drafts?agency=new-pd")[0], 200)
        self.assertEqual(get("/drafts?agency=alpha-pd")[0], 400)
        self.assertIn('href="/drafts">Check draft history', get("/agency?agency=alpha-pd")[1])
        self.assertEqual(server.kept(), before)


class AgencySections(unittest.TestCase):
    """Synthetic read-only sources, including real refusal classification and CSV validation."""
    def model(self):
        return cb.load(self.project, RUN)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.project = Path(self.tmp.name)
        build(self.project)
        self.retention_path = self.project / "agency-retention.csv"
        self.write_retention([])
        path = self.project / "run-outputs" / RUN / "outcomes" / "response-items.json"
        doc = json.loads(path.read_text())
        for n, ask in enumerate(doc["requests"][0]["asks"], 1):
            ask.update(ask_id="ask-%d" % n, rating="withheld", evidence=[{"item_id": "i-%d" % n, "page": n,
                       "quote": "<script>Withheld</script> under Government Code section 9999."}])
        put(path, doc)

    def write_retention(self, rows):
        import csv
        with self.retention_path.open("w", newline="") as stream:
            writer = csv.DictWriter(stream, cb.agency_retention.HEADER)
            writer.writeheader()
            writer.writerows(rows)

    def statement(self, **kw):
        return dict(agency="alpha-pd", system="ALPR", vendor="flock", data_layer="detections",
                    stated_period="30 days", period_days="30", bound="exact", source_kind="order_form",
                    quote="Synthetic retention statement.", doc_sha256="a" * 64, page="2",
                    confidence="high", checked="VERIFIED-ORIGINAL", **kw)

    def test_refusal_rows_review_and_escaped_quote(self):
        from unittest.mock import patch
        queue = [{"id": "draft-1", "agency_id": "alpha-pd", "request_id": "R-1", "kind": "appeal-denial",
                  "status": "pending", "revision": 0, "evidence": {"item_id": "i-1", "ask_numbers": [1]}}]
        with patch.object(cb.denial_log.approval_queue, "load_queue", return_value=queue), \
                patch.object(cb.denial_log.mail_send, "results", return_value=[]):
            model = self.model()
        self.assertEqual(len(model["refusals"]["entries"]), 2)
        page = cb.render_agency(model, "alpha-pd")
        section = page.split("<h2>Refusals</h2>")[1].split("</section>")[0]
        for text in ("R-1", "(page 1)", "(page 2)", "we have not checked it", "Draft ready",
                     'href="/review?id=draft-1"', "Not drafted", "&lt;script&gt;Withheld&lt;/script&gt;"):
            self.assertIn(text, section)
        self.assertNotIn("<script>", section)
        # AGE-3184 live 12-15: the caveat follows the refusal table once; the Retention section of this agency has no
        # statement ("No retention statement on file."), so no caveat there.
        self.assertEqual(section.count(cb.READING_LABEL), 1)
        self.assertEqual(page.count(cb.READING_LABEL), 1)
        self.assertNotIn(cb.READING_LABEL, page.split("<h2>Retention</h2>")[1].split("</section>")[0])
        self.assertNotIn("<form", page)

    def test_the_computer_reading_caveat_only_follows_rows_that_are_shown(self):
        """Live 12-15: 'Some rows were read by a computer ...' stood under 'No refusals on our records.' and under
        'No statements yet ...'. No rows: no caveat. A retention statement shown: the caveat follows it."""
        self.retention_path.unlink()
        page = cb.render_agency(self.model(), "beta-so")
        self.assertIn("No refusals on our records.", page)
        self.assertIn(cb.RETENTION_ABSENT, page)
        self.assertNotIn(cb.READING_LABEL, page)
        self.write_retention([dict(self.statement(), agency="beta-so")])
        section = cb.render_agency(self.model(), "beta-so").split("<h2>Retention</h2>")[1].split("</section>")[0]
        self.assertIn("<table>", section)
        self.assertEqual(section.count(cb.READING_LABEL), 1)
        self.assertLess(section.index("</table>"), section.index(cb.READING_LABEL))

    def test_reply_states_cancelled_expired_duplicate_and_stale_receipts(self):
        from unittest.mock import patch
        base = dict(id="draft-1", agency_id="alpha-pd", request_id="R-1", kind="appeal-denial",
                    revision=1, evidence={"item_id": "i-1", "ask_numbers": [1]})
        for status, expected in (("approved", "Approved"), ("sent", "Sent"), ("rejected", "Turned down"),
                                 ("cancelled", "Not drafted"), ("expired", "Not drafted")):
            with self.subTest(status=status), \
                    patch.object(cb.denial_log.approval_queue, "load_queue", return_value=[dict(base, status=status)]), \
                    patch.object(cb.denial_log.mail_send, "results", return_value=[
                        {"queue_id": "draft-1", "revision": 0, "state": "sent"}]):
                section = cb.render_agency(self.model(), "alpha-pd").split("<h2>Refusals</h2>")[1]
                self.assertIn("<td>%s</td>" % expected, section)
                self.assertNotIn('/review?id=', section)
                if status == "approved":
                    self.assertNotIn("<td>Sent</td>", section)
        with patch.object(cb.denial_log.approval_queue, "load_queue", return_value=[dict(base, status="pending")] * 2), \
                patch.object(cb.denial_log.mail_send, "results", return_value=[]):
            self.assertIn("Refusals: unavailable. ", cb.render_agency(self.model(), "alpha-pd"))

    def test_retention_sources_scopes_other_vendor_and_exact_agency_match(self):
        flock = self.statement()
        policy = dict(flock, data_layer="downloaded_data", source_kind="policy", stated_period="minimum 365 days",
                      period_days="365", bound="min", page="3", confidence="medium", checked="UNVERIFIED")
        other = dict(flock, system="Other ALPR", vendor="motorola-vigilant", stated_period="90 days", period_days="90")
        self.write_retention([flock, policy, other])
        page = cb.render_agency(self.model(), "alpha-pd")
        for text in ("30 days", "minimum 365 days", "differ in scope", "motorola-vigilant", "90 days",
                     "Order form, page 2", "Policy, page 3", "High, checked against the original",
                     "Medium, not checked against the original"):
            self.assertIn(text, page)
        self.assertIn("No retention statement on file.", cb.render_agency(self.model(), "Alpha-PD"))
        self.write_retention([flock, dict(policy, data_layer="detections")])
        self.assertIn("longer than the Flock 30-day default", cb.render_agency(self.model(), "alpha-pd"))

    def test_two_same_kind_sources_each_name_their_document(self):
        first = self.statement()
        second = dict(first, doc_sha256="b" * 64, stated_period="60 days", period_days="60")
        self.write_retention([first, second])
        page = cb.render_agency(self.model(), "alpha-pd")
        for digest in ("a" * 64, "b" * 64):
            self.assertIn('<a href="/document?id=%s">Order form, page 2</a>' % digest[:12], page)
            self.assertIn("<li>ALPR, Order form, page 2: %s</li>" % digest, page)
        self.assertIn("<summary>Which document each line comes from</summary>", page)
        # The comparison line names each document by its kind and page, with a link; no fingerprint in view.
        self.assertIn('<p>Different stated periods for the same data: 30 days (<a href="/document?id=aaaaaaaaaaaa">Order '
                      'form, page 2</a>) and 60 days (<a href="/document?id=bbbbbbbbbbbb">Order form, page 2</a>). '
                      'Review.</p>', page)
        from tests.records.test_console_copy import banned_words
        self.assertEqual(banned_words(page), [])
        policy = dict(first, data_layer="downloaded_data", source_kind="policy", stated_period="365 days",
                      period_days="365", doc_sha256="c" * 64)
        self.write_retention([first, policy])
        self.assertIn("<p>flock detections: 30 days (order form). Policy, downloaded data: 365 days. These cover "
                      "different data; they differ in scope, not necessarily in conflict.</p>",
                      cb.render_agency(self.model(), "alpha-pd"))

    def test_empty_sources_stale_denials_and_invalid_retention_degrade_alone(self):
        page = cb.render_agency(self.model(), "tracker:beta sheriff / coroner")
        self.assertIn("No refusals on our records.", page)
        self.assertIn("No retention statement on file.", page)
        path = self.project / "run-outputs" / RUN / "outcomes" / "response-items.json"
        doc = json.loads(path.read_text())
        for change in ("stale", "missing"):
            if change == "stale":
                put(path, dict(doc, run_id="old-run"))
                code = "denial_log_invalid_source"
            else:
                path.unlink()
                code = "denial_log_source_missing"
            self.write_retention([self.statement()])
            page = cb.render_agency(self.model(), "alpha-pd")
            self.assertIn("Refusals: unavailable. ", page)
            self.assertIn(code, page)
            self.assertIn("30 days", page)
        self.write_retention([self.statement(), self.statement()])
        model = self.model()
        self.assertEqual(len(model["retention"]["rows"]), 1)
        self.assertIn("1 problem in the retention list", cb.render_agency(model, "alpha-pd"))
        self.retention_path.unlink()
        page = cb.render_agency(self.model(), "alpha-pd")
        self.assertIn(cb.RETENTION_ABSENT, page)
        self.assertNotIn("in the retention list", page.split("<h2>Retention</h2>")[1])

    def retention_section(self, agency="alpha-pd"):
        return cb.render_agency(self.model(), agency).split("<h2>Retention</h2>")[1].split("</section>")[0]

    def test_retention_absent_is_plain_not_a_problem(self):
        self.retention_path.unlink()
        self.assertEqual(self.model()["retention"], {"state": "absent"})
        section = self.retention_section()
        self.assertIn("No statements yet on how long agencies keep data.", section)
        self.assertNotIn("in the retention list", section)
        self.assertNotIn("<table", section)
        self.assertNotIn("No retention statement on file.", section)

    def test_retention_from_project_file(self):
        self.write_retention([self.statement()])
        section = self.retention_section()
        self.assertNotIn(cb.RETENTION_ABSENT, section)
        for text in ("<td>ALPR</td>", "<td>flock</td>", "<td>30 days</td>",
                     '<td><a href="/document?id=aaaaaaaaaaaa">Order form, page 2</a></td>'):
            self.assertIn(text, section)

    def test_retention_ignores_repo_pilot_file(self):
        pilot = Path(cb.__file__).resolve().parents[2] / "data" / "slo-pilot" / "agency-retention.csv"
        self.assertTrue(pilot.is_file())  # the repo copy exists and is valid but must not be read
        self.retention_path.unlink()
        self.assertEqual(self.model()["retention"], {"state": "absent"})
        section = self.retention_section()
        self.assertIn(cb.RETENTION_ABSENT, section)
        self.assertNotIn("<table", section)

    def test_retention_symlink_is_refused(self):
        real = self.project / "real-retention.csv"
        real.write_text(self.retention_path.read_text())
        self.write_retention([self.statement()])
        real.write_text(self.retention_path.read_text())
        self.retention_path.unlink()
        self.retention_path.symlink_to(real)
        model = self.model()
        self.assertEqual(model["retention"]["state"], "ok")
        self.assertEqual(model["retention"]["rows"], [])
        section = self.retention_section()
        self.assertIn("1 problem in the retention list", section)
        self.assertNotIn("<table", section)
        self.assertNotIn(cb.RETENTION_ABSENT, section)

    def test_retention_bad_header_counts_one_problem(self):
        self.retention_path.write_text("agency,system\nalpha-pd,ALPR\n")
        section = self.retention_section()
        self.assertIn("1 problem in the retention list", section)
        self.assertNotIn("<table", section)

    def test_retention_text_is_escaped(self):
        self.write_retention([self.statement(), dict(self.statement(), system="<script>x</script>", data_layer="audit_trail",
                                                     quote="<script>q</script>")])
        section = self.retention_section()
        self.assertNotIn("<script>", section)
        self.assertIn("&lt;script&gt;x&lt;/script&gt;", section)

    def test_home_and_oversight_still_render(self):
        from campaign_tool.records import console_oversight as oversight
        from tests.records import test_console_home as th
        home_project = Path(tempfile.mkdtemp(dir=self.tmp.name))
        th.fixture(home_project)

        def render_all():
            page = oversight.render_oversight(oversight.load(**exported(self, self.project, RUN)))
            self.assertIn("<h1", page)
            self.assertIn("Requests", th.home.render_home(th.home.load(**exported(self, home_project, RUN, th.NOW)), "t"))

        (home_project / "agency-retention.csv").write_text(self.retention_path.read_text())
        render_all()  # with the file
        self.retention_path.unlink()
        (home_project / "agency-retention.csv").unlink()
        render_all()  # without the file


TRACKER = "tracker:beta sheriff / coroner"


class _FixedNow(cb.datetime):
    """The /agency route's today fixed at TODAY: a request past due says its days, so a pinned page would otherwise
    change with the calendar (AGE-3184)."""

    @classmethod
    def now(cls, tz=None):
        return cls(TODAY.year, TODAY.month, TODAY.day, 12, tzinfo=tz)


def served_agency(project, agency, query=""):
    server = serve_export(project, RUN, actor="op", system=False)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        with closing(http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=5)) as conn:
            conn.request("GET", "/agency?agency=" + urllib.parse.quote(agency, safe="") + query)
            r = conn.getresponse()
            return r.status, r.read().decode()
    finally:
        server.shutdown()
        server.server_close()


def cmp_row(agency, status, request=None):
    return {"agency_id": agency, "field": "cpra_response_deadline", "status": status, "expected": "x", "reason": "r",
            "request_id": request, "citation": {"label": "l", "url": "u"}, "observed": None, "evidence": []}


def cmp_doc(rows, input_status="fact_sheets_supplied", run=RUN):
    return {"schema": "records-agency-comparison-v1", "run_id": run, "disclaimer": "d", "input_status": input_status,
            "as_of": "2026-04-30", "inventory_gaps": [], "rows": rows}


class FactsAndPolicy(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.project = Path(self.tmp.name)
        build(self.project)

    def put_facts(self, agencies, run=RUN):
        from tests.records import test_console_facts as tf
        put(self.project / "run-outputs" / RUN / "agency-factsheets.json", tf.doc(run=run, agencies=agencies))

    def put_cmp(self, rows, **kw):
        put(self.project / "run-outputs" / RUN / "comparison.json", cmp_doc(rows, **kw))

    def section(self, agency="alpha-pd"):
        status, body = served_agency(self.project, agency)
        self.assertEqual(status, 200)
        start = body.index('<section aria-label="Facts and policy">')
        return body[start:body.index("</section>", start) + len("</section>")]

    def golden(self, agency, facts, policy, note=False):
        """The whole section: each half's name is its link, then its words; the no-facts note, if any, after."""
        q = urllib.parse.quote(agency, safe="")
        return ('<section aria-label="Facts and policy"><h2>Facts and policy</h2>'
                '<p><a href="/facts?agency=%s">Fact sheets</a>: %s</p><p><a href="/comparison?agency=%s">Policy comparison'
                '</a>: %s</p>%s</section>' % (q, facts, q, policy, "<p>No checked agency facts were supplied yet.</p>" if note
                                             else ""))

    def test_facts_and_policy_golden_both_files(self):
        from tests.records import test_console_facts as tf
        quotes = [tf.statement("Annual fee: $1."), tf.statement("Cost: $2.")]
        self.put_facts([tf.sheet("alpha-pd", {"cost": quotes, "retention": [tf.statement("Retained 30 days.")]})])
        self.put_cmp([cmp_row("alpha-pd", "meets"), cmp_row("alpha-pd", "gap"), cmp_row("alpha-pd", "unknown"),
                      cmp_row("alpha-pd", "unknown", request="R-1"), cmp_row(TRACKER, "gap")], input_status="fact_sheets_missing")
        self.assertEqual(self.section(), self.golden("alpha-pd", "2 of 10 questions answered from the records",
                                                     "1 met, 1 missing, 2 not known", note=True))

    def test_facts_note_never_claims_a_share_of_not_known(self):
        """#2453 review: the no-facts note said "most checks are not known" over any counts. Where known results are
        the majority, or nothing is not known, the page claims no share; the counts line alone gives the numbers."""
        from tests.records import test_console_facts as tf
        self.put_facts([tf.sheet("alpha-pd")])
        for rows, counts in (([cmp_row("alpha-pd", "meets"), cmp_row("alpha-pd", "meets", request="R-1"),
                               cmp_row("alpha-pd", "gap"), cmp_row("alpha-pd", "unknown")], "2 met, 1 missing, 1 not known"),
                             ([cmp_row("alpha-pd", "gap")], "1 missing")):
            with self.subTest(counts=counts):
                self.put_cmp(rows, input_status="fact_sheets_missing")
                section = self.section()
                self.assertIn("Policy comparison</a>: %s</p><p>No checked agency facts were supplied yet.</p>" % counts,
                              section)
                self.assertNotIn("most", section)
                self.assertEqual(section.count("not known"), counts.count("not known"))  # only the count itself

    def test_facts_and_policy_golden_agency_in_one_file(self):
        from tests.records import test_console_facts as tf
        self.put_facts([tf.sheet("alpha-pd")])  # present, nothing supported: a real zero
        self.put_cmp([cmp_row(TRACKER, "gap")], input_status="fact_sheets_missing")
        self.assertEqual(self.section(), self.golden("alpha-pd", "none of the 10 questions answered from the records yet",
                                                     "none yet for this agency", note=True))
        self.put_facts([tf.sheet(TRACKER, {"cost": [tf.statement("Cost: $2.")]})])
        self.put_cmp([cmp_row(TRACKER, "gap"), cmp_row("alpha-pd-extra", "meets")])
        self.assertEqual(self.section(TRACKER), self.golden(TRACKER, "1 of 10 questions answered from the records",
                                                            "1 missing"))
        self.assertIn("/facts?agency=tracker%3Abeta%20sheriff%20%2F%20coroner", self.section(TRACKER))
        self.assertIn("none yet for this agency", self.section())  # alpha-pd is in neither: exact match, no aliasing

    def test_facts_and_policy_golden_comparison_unavailable(self):
        from tests.records import test_console_facts as tf
        self.put_facts([tf.sheet("alpha-pd", {"cost": [tf.statement("Cost: $2.")]})])
        self.put_cmp([cmp_row("alpha-pd", "gap")], run="other-run")  # refused: wrong run
        self.assertEqual(self.section(), self.golden("alpha-pd", "1 of 10 questions answered from the records",
                                                     "could not be loaded"))
        self.put_facts([tf.sheet("alpha-pd")], run="other-run")  # swapped: facts refused, comparison fine
        self.put_cmp([cmp_row("alpha-pd", "gap")])
        self.assertEqual(self.section(), self.golden("alpha-pd", "could not be loaded", "1 missing"))
        (self.project / "run-outputs" / RUN / "comparison.json").unlink()  # both missing
        (self.project / "run-outputs" / RUN / "agency-factsheets.json").unlink()
        self.assertEqual(self.section(), self.golden("alpha-pd", "could not be loaded", "could not be loaded"))

    def test_agency_bytes_unchanged_outside_summary(self):
        # The related links now follow request history. Stripping the nav leaves its newline there too.
        digests = {
            "alpha-pd": "75d69f4e7caa5da0a0de4e8c108f7b5bc2ce486e1e3361cfd9f4c51a50cc170d",  # pragma: allowlist secret -- synthetic page SHA-256
            TRACKER: "fd5aac2e6387c5288e5cafaccab9633019d49f42cb48bd30f273192e6e0bdd2f",  # pragma: allowlist secret -- synthetic page SHA-256
        }

        for agency, digest in digests.items():
            with mock.patch.object(cb, "datetime", _FixedNow):
                _, body = served_agency(self.project, agency)
            body = re.sub(r'<(?:style|nav)\b.*?</(?:style|nav)>', '', body, flags=re.S)
            body = re.sub(r'export taken [^<]+|export \S+, exported \S+|Last updated [^<]+', '', body)  # when this copy was made
            start = body.index('<section aria-label="Facts and policy">')
            end = body.index("</section>\n", start) + len("</section>\n")
            self.assertEqual(hashlib.sha256((body[:start] + body[end:]).encode()).hexdigest(), digest)


if __name__ == "__main__":
    unittest.main()
