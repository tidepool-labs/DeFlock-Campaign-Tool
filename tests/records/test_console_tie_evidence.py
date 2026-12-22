"""C2: the review page of a pending "Which request does this message answer?" decision shows its sender + date evidence.

Read-only hints from records link-evidence: live console (computed from the ledger), pinned export (the exported row),
and every unavailable case says so instead of showing "no possible request". Nothing is tied, queued or written.
"""
import html
import json
import re
import unittest
import urllib.parse
from unittest import mock

from campaign_tool.records import approval_queue as aq, console_export, console_review
from campaign_tool.records.ledger import store
from campaign_tool.records.outcomes import link_evidence
from tests.records import test_message_link_choice_binding as _b
from tests.records.test_console_model import RUN
from tests.records.test_console_snapshot import RUN2, RUN3

SHA = "ab" * 32


def section(page):
    found = re.search(r'<section id="tie-evidence">(.*?)</section>', page, re.S)
    return html.unescape(found.group(1)) if found else None


def fictional(ident, sha=SHA, **extra):
    row = {"decision_id": ident, "message_sha256": sha, "received_date": "2026-11-09", "sender_domain": "caltrans.example",
           "sender_kind": "agency_portal", "verdict": "SEVERAL", "basis": "agency_portal", "agency_mail_match": None,
           "candidates": [{"request_id": "req-b", "agency_id": "caltrans", "submitted_date": "2026-11-05",
                           "dated_after_request": True, "signals": ["sender is agency portal"]},
                          {"request_id": "req-z", "agency_id": "caltrans", "submitted_date": None,
                           "dated_after_request": None, "signals": ["sender is agency portal"]}],
           "later_requests_excluded": 2, "contact_agencies_not_in_ledger": 0, "not_a_response_candidate": False}
    row.update(extra)
    return row


class Live(unittest.TestCase):
    """The live console: the evidence is computed from the ledger and the queue, read-only, for this decision."""
    setUp0, private, document, enroll, tree, stage = (_b.Binding.setUp0, _b.Binding.private, _b.Binding.document,
                                                      _b.Binding.enroll, _b.Binding.tree, _b.Binding.stage)
    setUp, outcomes, run_outputs, server, row = (_b.Binding.setUp, _b.Binding.outcomes, _b.Binding.run_outputs,
                                                 _b.Binding.server, _b.Binding.row)
    tie, links = _b.Binding.tie, _b.Binding.links

    def test_the_review_page_shows_the_computed_evidence_and_writes_nothing(self):
        ident = self.tie()
        with store.ledger(self.database) as con:  # the fictional agency's portal host is the sender's domain
            con.execute("UPDATE agencies SET portal_host='caltrans.example' WHERE id='caltrans'")
            con.commit()
        expected = {r["decision_id"]: r for r in link_evidence.load(self.project)["messages"]}[ident]
        self.assertEqual((expected["verdict"], expected["sender_kind"]), ("SEVERAL", "agency_portal"))
        _server, http = self.server()
        before = self.tree()  # after the export: SQLite leaves two files beside a ledger it reads
        for path in ("/review?id=" + ident, "/review?id=%s&choice=req-a" % ident):
            page = http.send("GET", path, headers={"Content-Length": None, "Content-Type": None})[2]
            shown = section(page)
            self.assertIsNotNone(shown, path)
            self.assertIn(console_review.TIE_VERDICTS[expected["verdict"]], shown)
            self.assertIn("From: %s, %s" % (expected["sender_domain"], console_review.SENDER_KINDS[expected["sender_kind"]]),
                          shown)
            self.assertIn("Came in: %s" % console_review._day(expected["received_date"]), shown)
            self.assertEqual(shown.count("Caltrans, request"), len(expected["candidates"]))
            self.assertIn("Nothing changes until you choose a request and sign", shown)
            self.assertLess(page.index('id="tie-evidence"'), page.index("<h2>Approve</h2>"))
        self.assertEqual(self.tree(), before)
        self.assertFalse(self.links.exists())

    def test_unreadable_evidence_says_unavailable_and_the_choice_still_works(self):
        ident = self.tie()
        with mock.patch.object(link_evidence, "load", side_effect=ValueError("link_evidence_ledger_busy")):
            _server, http = self.server()
            code, _headers, page = http.send("GET", "/review?id=" + ident, headers={"Content-Length": None, "Content-Type": None})
        self.assertEqual(code, 200)
        self.assertIn("We cannot show what we know about this message yet", section(page))
        self.assertNotIn("No possible request", page)
        self.assertIn('class="request-choice"', page)  # the existing choice list is unchanged

    def test_a_decided_tie_shows_no_evidence(self):
        ident = self.tie()
        aq.reject(self.project, ident, "fictional reviewer", "not a response")
        _server, http = self.server()
        page = http.send("GET", "/review?id=" + ident, headers={"Content-Length": None, "Content-Type": None})[2]
        self.assertIsNone(section(page))


class Pinned(_b.Apply):
    """The pinned console: the row exported at refresh time, bound to this decision and message; never a live read."""
    tie = _b.ExportBinding.tie

    def model_file(self, name):
        return json.loads((self.root / "current" / "console-model" / name).read_text())

    def export_with(self, ident, rows, fail=None, run=RUN):
        """Export with a fictional link-evidence report; -> the exported tie-evidence.json (queue.json never carries it)."""
        report = {"messages": rows}
        with mock.patch.object(link_evidence, "load", side_effect=fail, return_value=report) as load:
            self.make_export(run)
        self.assertEqual(load.call_count, 1)
        self.assertNotIn("link_evidence", self.model_file("queue.json"))
        return self.model_file(console_export.TIE_EVIDENCE)

    def test_the_exported_row_is_shown_with_its_hints(self):
        ident = self.tie()
        model = self.export_with(ident, [fictional(ident)])
        self.assertEqual((model["state"], model["rows"]), ("ok", {ident: fictional(ident)}))
        self.up()
        with mock.patch.object(link_evidence, "load", side_effect=AssertionError("live read")):
            shown = section(self.get("/review?id=" + ident))
        self.assertIn("It may answer one of several requests.", shown)
        self.assertIn("From: caltrans.example, one agency's records portal", shown)
        self.assertIn("Came in: Nov 9, 2026", shown)
        self.assertIn("We left out 2 requests sent after it came in.", shown)
        self.assertIn("<li>Caltrans, request sent Nov 5, 2026. Sent before this message came in.</li>", shown)
        self.assertIn("<li>Caltrans, request with no sent date (choice 2). You cannot choose it here.</li>", shown)

    def test_a_row_for_another_message_or_decision_is_never_shown(self):
        ident = self.tie()
        self.export_with(ident, [fictional(ident, sha="cd" * 32)])
        self.up()
        self.assertIn("We cannot show what we know about this message yet", section(self.get("/review?id=" + ident)))

    def test_an_unreadable_ledger_exports_no_evidence_and_the_page_says_so(self):
        self.check_unavailable_export(ValueError("link_evidence_ledger_missing"))

    def test_an_unexpected_reader_failure_never_takes_the_queue_model_down(self):
        self.check_unavailable_export(KeyError("decision_id"))

    def check_unavailable_export(self, fail, code="link_evidence_unreadable"):
        ident = self.tie()
        model = self.export_with(ident, [], fail=fail)
        self.assertEqual((model["state"], model["code"]), ("unavailable", code))
        self.assertNotIn("rows", model)
        self.check_queue_unaffected(ident)

    def check_queue_unaffected(self, ident):
        queue = self.model_file("queue.json")
        self.assertIn(self.pending_id, queue["payloads"])  # the rest of the queue model is exported as before
        self.assertEqual(sorted(queue["link_payloads"][ident]), ["req-a", "req-b"])
        self.up()
        page = self.get("/review?id=" + ident)
        self.assertIn("It comes with the next records update", section(page))
        self.assertIn('class="request-choice"', page)
        self.assertIn(queue["link_payloads"][ident]["req-a"], html.unescape(self.get("/review?id=%s&choice=req-a" % ident)))
        self.get("/review?id=" + self.pending_id)  # an unrelated draft review still opens (200)

    def test_evidence_over_the_size_cap_is_left_out_and_the_queue_stays_readable(self):
        """RETURN 97663ce8 #1: the advisory rows live in their own file, capped at export (<= cap kept, > cap unavailable)."""
        ident = self.tie()
        rows = [fictional(ident, candidates=[{"request_id": "req-%04d" % i, "agency_id": "caltrans", "submitted_date": None,
                                               "dated_after_request": None, "signals": []} for i in range(400)])]
        self.assertEqual(self.export_with(ident, rows)["state"], "ok")
        size = len((self.root / "current" / "console-model" / console_export.TIE_EVIDENCE).read_bytes())
        with mock.patch.object(console_export, "MAX_TIE_EVIDENCE", size):  # each export its own run: distinct names
            self.assertEqual(self.export_with(ident, rows, run=RUN2)["state"], "ok")  # exactly at the cap: kept
        with mock.patch.object(console_export, "MAX_TIE_EVIDENCE", size - 1):
            model = self.export_with(ident, rows, run=RUN3)
        self.assertEqual((model["state"], model["code"]), ("unavailable", "tie_evidence_too_large"))
        self.check_queue_unaffected(ident)

    def test_stale_agency_pair_is_not_shown_as_offered_and_the_payload_is_unchanged(self):
        """RETURN 97663ce8 #2: after an agency correction the evidence names req-b under a new agency; the signable choice
        still names the old pair, so that row says not offered and the signed text is untouched."""
        ident = self.tie()
        moved = fictional(ident, candidates=[{"request_id": "req-b", "agency_id": "caltrans-district5",
                                              "submitted_date": "2026-11-05", "dated_after_request": True, "signals": []}])
        self.export_with(ident, [moved])
        self.up()
        shown = section(self.get("/review?id=" + ident))
        self.assertIn("<li>Caltrans district5, request sent Nov 5, 2026. Sent before this message came in. You "
                      "cannot choose it here.</li>", shown)
        page = html.unescape(self.get("/review?id=%s&choice=req-b" % ident))
        self.assertIn("choice: req-b (agency caltrans)", page)
        self.assertIn(aq.approval_payload(self.live, ident, choice="req-b").decode(), page)

    def test_an_older_export_without_evidence_asks_for_a_refresh(self):
        ident = self.tie()
        self.make_export(mutate=lambda dest: (dest / "console-model" / console_export.TIE_EVIDENCE).unlink())
        self.up()
        self.assertIn("It comes with the next records update", section(self.get("/review?id=" + ident)))

    def test_no_pending_tie_reads_no_evidence(self):
        with mock.patch.object(link_evidence, "load", side_effect=AssertionError("read")):
            self.make_export()
        self.assertEqual(self.model_file(console_export.TIE_EVIDENCE)["rows"], {})


class Render(unittest.TestCase):
    def row(self, candidates=()):
        return {"id": "t" * 64, "item_id": SHA, "kind": "message_link", "status": "pending",
                "evidence": {"candidates": list(candidates)}}

    def test_offered_needs_the_exact_signable_pair(self):
        row = self.row([{"request_id": "req-b", "agency_id": "caltrans"}])
        self.assertTrue(console_review.offered(row, {"request_id": "req-b", "agency_id": "caltrans"}))
        for candidate in ({"request_id": "req-b", "agency_id": "caltrans-district5"}, {"request_id": "req-z", "agency_id": "caltrans"},
                          {"request_id": None, "agency_id": "caltrans"}, {}):
            self.assertFalse(console_review.offered(row, candidate), candidate)
        self.assertEqual(aq.message_link_choice_line(row, "req-b"), "choice: req-b (agency caltrans)")  # signed text unchanged

    def test_sender_text_is_escaped(self):
        out = console_review.render_tie_evidence(self.row(), fictional("t" * 64, sender_domain="<script>x</script>"))
        self.assertNotIn("<script>", out)
        self.assertIn("&lt;script&gt;", out)

    def test_none_and_not_a_response(self):
        out = html.unescape(console_review.render_tie_evidence(self.row(), fictional(
            "t" * 64, verdict="NONE", candidates=[], sender_kind="other", later_requests_excluded=0,
            not_a_response_candidate=True)))
        self.assertIn("We could not match it to any request. It is probably not a reply to a request.", out)
        self.assertNotIn("tie-candidates", out)
        self.assertNotIn("later request", out)

    def test_contacts_not_in_ledger_and_unknown_verdict(self):
        out = console_review.render_tie_evidence(self.row(), fictional(
            "t" * 64, verdict="NONE", candidates=[], sender_kind="agency_mail", contact_agencies_not_in_ledger=1))
        self.assertIn("an address we have on file for 1 agency with no request in our records yet", out)
        for bad in (None, "x", {}, fictional("t" * 64, verdict="MATCH")):
            self.assertIn("We cannot show what we know", console_review.render_tie_evidence(self.row(), bad))

    def test_plain_words_names_and_dates_with_the_codes_only_in_technical_details(self):
        """AGE-3184 live census 12-14: the page named each request by its code and agency key ("EMAIL-20260824-PISMO
        (agency pismobeach)") and said "tie" and "attachment(s)". Each request now reads as the agency's name and the
        day it was sent; codes, keys and the message fingerprint stay in a closed Technical details box."""
        from tests.records.test_console_copy import banned_words, visible_text
        row = {"id": "t" * 64, "item_id": SHA, "kind": "message_link", "status": "pending",
               "body": "Which request is this message a response to?\nMessage abababababab received 2026-12-13 from "
                       "x.example with 0 attachment(s). It could not be tied to a request.",
               "evidence": {"candidates": [], "any_request": [
                   {"request_id": "EMAIL-20260824-PISMO", "agency_id": "pismobeach"},
                   {"request_id": "26-618", "agency_id": "ca-state-parks"},
                   {"request_id": "R054203-091026", "agency_id": "caltrans-d5"},
                   {"request_id": "26-190", "agency_id": "morrobayca"},
                   {"request_id": "morrobayca:26-228", "agency_id": "morrobayca"}]}}
        names = {("pismobeach", "EMAIL-20260824-PISMO"): ("Pismo Beach Police", "2026-08-24"),
                 ("morrobayca", "26-190"): ("Morro Bay", None), ("morrobayca", "morrobayca:26-228"): ("Morro Bay", None)}
        page = console_review.render_link(row, "tok", None, evidence=fictional(row["id"], verdict="NONE", candidates=[]),
                                          names=names)
        visible, tech = page.split('<details class="tech"><summary>Technical details</summary>', 1)
        self.assertEqual(banned_words(page), [])
        for shown in ("Pismo Beach Police, request sent Aug 24, 2026", "Ca state parks, request with no sent date",
                      "Morro Bay, request with no sent date (choice 1)", "Morro Bay, request with no sent date (choice 2)",
                      "A message from caltrans.example came in on Nov 9, 2026.", "We could not match it to any request.",
                      'id="open-choice"'):
            self.assertIn(shown, visible)
        for code in ("EMAIL-20260824-PISMO", "26-618", "pismobeach", "caltrans-d5", "attachment(s)", SHA):
            self.assertNotIn(code, visible_text(visible))  # a choice link's address still carries its code
            self.assertIn(code, tech)
        self.assertEqual(visible.count('class="request-choice"'), 5)
        # A run whose request list cannot be read names nothing and never fails the page.
        self.assertEqual(console_review.request_names("/nonexistent/project", "run-x"), {})
        bare = console_review.render_link(row, "tok", None)
        self.assertIn("A message came in that we could not match to a request.", bare)
        self.assertIn("Pismobeach, request with no sent date", bare)
        # The real reader: the run's request timeline names the agency and the day the request was first sent, under
        # both the tracker and the ledger request id.
        import tempfile
        from datetime import date
        from pathlib import Path
        from tests.records.test_console_board import RUN as BOARD_RUN, build
        with tempfile.TemporaryDirectory() as tmp:
            build(Path(tmp))
            found = console_review.request_names(Path(tmp), BOARD_RUN)
        self.assertEqual(found[("alpha-pd", "L-R-1")], ("ALPHA-PD", date(2026, 9, 20)))
        self.assertEqual(found[("alpha-pd", "R-2")], ("ALPHA-PD", None))
        self.assertEqual(found[("tracker:beta sheriff / coroner", "L-R-4")][0], "BETA SHERIFF / CORONER")
        named = dict(row, evidence={"candidates": [{"request_id": "L-R-1", "agency_id": "alpha-pd"}]})
        self.assertIn('class="request-choice" href="/review?id=%s&amp;choice=L-R-1">ALPHA-PD, request sent Sep 20, 2026</a>'
                      % row["id"], console_review.render_link(named, "tok", None, names=found))

    def test_each_reference_in_technical_details_sits_under_its_choice_words(self):
        """#2370 RETURN: two Morro Bay requests read "(choice 1)" and "(choice 2)", but Technical details numbered every
        request ("Request 4", "Request 5"), so the only list that tells them apart did not say which was which. Each
        reference now sits under the exact words of its choice, in either order and on a Wrong-request fix."""
        def tech_pairs(page):
            box = page.split('<details class="tech"><summary>Technical details</summary>', 1)[1].split("</details>", 1)[0]
            return {html.unescape(k): html.unescape(v) for k, v in re.findall(r"<dt>(.*?)</dt><dd>(.*?)</dd>", box)}

        def links(page):
            return [(urllib.parse.parse_qs(urllib.parse.urlsplit(html.unescape(h)).query)["choice"][0], html.unescape(t))
                    for h, t in re.findall(r'class="request-choice" href="([^"]+)">([^<]+)</a>', page)]

        others = [{"request_id": "EMAIL-20260824-PISMO", "agency_id": "pismobeach"},
                  {"request_id": "26-618", "agency_id": "ca-state-parks"}]
        morro = [{"request_id": "26-190", "agency_id": "morrobayca"},
                 {"request_id": "morrobayca:26-228", "agency_id": "morrobayca"}]
        names = {("morrobayca", "26-190"): ("Morro Bay", None), ("morrobayca", "morrobayca:26-228"): ("Morro Bay", None),
                 ("morrobayca", "26-300"): ("Morro Bay", None)}
        for order in (others + morro, morro[::-1] + others):
            with self.subTest(first=order[0]["request_id"]):
                row = {"id": "t" * 64, "item_id": SHA, "kind": "message_link", "status": "pending",
                       "evidence": {"candidates": [], "any_request": order}}
                page = console_review.render_link(row, "tok", None, names=names)
                tech, shown = tech_pairs(page), links(page)
                self.assertEqual(len(shown), 4)
                for code, words in shown:  # the words on each button name, in Technical details, that button's request
                    agency = next(c["agency_id"] for c in order if c["request_id"] == code)
                    self.assertEqual(tech[words], "%s (agency %s)" % (code, agency))
                self.assertFalse([k for k in tech if k.startswith("Request ")])
        relink = {"id": "t" * 64, "item_id": SHA, "kind": "message_link", "status": "pending", "evidence": {
            "supersedes": "f" * 64, "replaces": morro[0],
            "candidates": [morro[1], {"request_id": "26-300", "agency_id": "morrobayca"}]}}
        page = console_review.render_link(relink, "tok", None, names=names)
        tech, shown = tech_pairs(page), links(page)
        self.assertIn("It is under <strong>Morro Bay, request with no sent date (choice 1)</strong> now.", page)
        self.assertEqual(tech["Morro Bay, request with no sent date (choice 1) (its request now)"],
                         "26-190 (agency morrobayca)")
        self.assertEqual(shown, [("morrobayca:26-228", "Morro Bay, request with no sent date (choice 2)"),
                                 ("26-300", "Morro Bay, request with no sent date (choice 3)")])
        for code, words in shown:
            self.assertEqual(tech[words], "%s (agency morrobayca)" % code)

    def test_sent_before_is_said_only_of_the_date_it_was_checked_against(self):
        """#2370 RETURN: the choice shows the timeline's sent day, but "Sent before this message came in" was the
        message check's finding about its own date. When the two differ the page says so and claims nothing."""
        row = self.row([{"request_id": "req-b", "agency_id": "caltrans"}])
        found = fictional(row["id"], received_date="2026-12-10", candidates=[
            {"request_id": "req-b", "agency_id": "caltrans", "submitted_date": "2026-12-01", "dated_after_request": True,
             "signals": []}])
        later = section(console_review.render_link(row, "tok", None, evidence=found,
                                                   names={("caltrans", "req-b"): ("Caltrans", "2026-12-15")}))
        self.assertIn("Caltrans, request sent Dec 15, 2026. Our records give two sent dates for it, Dec 15, 2026 and "
                      "Dec 1, 2026, so we cannot tell if it was sent before this message came in.", later)
        self.assertNotIn("Sent before this message came in", later)
        for names in ({("caltrans", "req-b"): ("Caltrans", "2026-12-01")}, None):
            with self.subTest(names=names):
                same = section(console_review.render_link(row, "tok", None, evidence=found, names=names))
                self.assertIn("request sent Dec 1, 2026. Sent before this message came in.", same)
                self.assertNotIn("two sent dates", same)
        undated = section(console_review.render_link(row, "tok", None, evidence=found,
                                                     names={("caltrans", "req-b"): ("Caltrans", None)}))
        self.assertIn("Caltrans, request sent Dec 1, 2026. Sent before this message came in.", undated)

    def test_binding_to_the_decision_and_message(self):
        row = self.row()

        class Source:
            def __init__(self, found):
                self.found = found

            def link_evidence(self, ident):
                if isinstance(self.found, Exception):
                    raise self.found
                return self.found
        self.assertEqual(console_review.tie_evidence(Source(fictional(row["id"])), row), fictional(row["id"]))
        for found in (fictional("u" * 64), fictional(row["id"], sha="cd" * 32), None, [],
                      aq.ApprovalQueueError("console_model_invalid"), OSError("x")):
            self.assertIsNone(console_review.tie_evidence(Source(found), row), found)
        self.assertIsNone(console_review.tie_evidence(object(), row))  # a source without the reader


if __name__ == "__main__":
    unittest.main()
