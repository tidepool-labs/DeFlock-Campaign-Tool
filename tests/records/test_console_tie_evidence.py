"""C2: the review page of a pending "Tie this message to a request" decision shows its sender + date evidence.

Read-only hints from records link-evidence: live console (computed from the ledger), pinned export (the exported row),
and every unavailable case says so instead of showing "no possible request". Nothing is tied, queued or written.
"""
import html
import json
import re
import unittest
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
        before = self.tree()
        _server, http = self.server()
        for path in ("/review?id=" + ident, "/review?id=%s&choice=req-a" % ident):
            page = http.send("GET", path, headers={"Content-Length": None, "Content-Type": None})[2]
            shown = section(page)
            self.assertIsNotNone(shown, path)
            self.assertIn(console_review.TIE_VERDICTS[expected["verdict"]], shown)
            self.assertIn("Sender: %s (%s)" % (expected["sender_domain"], console_review.SENDER_KINDS[expected["sender_kind"]]),
                          shown)
            self.assertIn("Message date: %s" % expected["received_date"], shown)
            for candidate in expected["candidates"]:
                self.assertIn("%s (agency %s)" % (candidate["request_id"], candidate["agency_id"]), shown)
            self.assertIn("Nothing is tied until you choose a request and sign", shown)
            self.assertLess(page.index('id="tie-evidence"'), page.index("<h2>Approve</h2>"))
        self.assertEqual(self.tree(), before)
        self.assertFalse(self.links.exists())

    def test_unreadable_evidence_says_unavailable_and_the_choice_still_works(self):
        ident = self.tie()
        _server, http = self.server()
        with mock.patch.object(link_evidence, "load", side_effect=ValueError("link_evidence_ledger_busy")):
            code, _headers, page = http.send("GET", "/review?id=" + ident, headers={"Content-Length": None, "Content-Type": None})
        self.assertEqual(code, 200)
        self.assertIn("Evidence is not available for this message", section(page))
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
        self.assertIn("Several possible requests", shown)
        self.assertIn("Sender: caltrans.example (one agency's records portal)", shown)
        self.assertIn("2 later request(s) left out", shown)
        self.assertIn("req-b (agency caltrans): submitted 2026-11-05, on or before the message date", shown)
        self.assertNotIn("req-b (agency caltrans): submitted 2026-11-05, on or before the message date; not offered", shown)
        self.assertIn("req-z (agency caltrans): submitted date unknown; not offered for signing in this decision", shown)

    def test_a_row_for_another_message_or_decision_is_never_shown(self):
        ident = self.tie()
        self.export_with(ident, [fictional(ident, sha="cd" * 32)])
        self.up()
        self.assertIn("Evidence is not available", section(self.get("/review?id=" + ident)))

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
        self.assertIn("Refresh the export to see it", section(page))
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
        self.assertIn("req-b (agency caltrans-district5): submitted 2026-11-05, on or before the message date; "
                      "not offered for signing in this decision", shown)
        page = html.unescape(self.get("/review?id=%s&choice=req-b" % ident))
        self.assertIn("choice: req-b (agency caltrans)", page)
        self.assertIn(aq.approval_payload(self.live, ident, choice="req-b").decode(), page)

    def test_an_older_export_without_evidence_asks_for_a_refresh(self):
        ident = self.tie()
        self.make_export(mutate=lambda dest: (dest / "console-model" / console_export.TIE_EVIDENCE).unlink())
        self.up()
        self.assertIn("Refresh the export to see it", section(self.get("/review?id=" + ident)))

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
        self.assertIn("No possible request - probably not a reply to a request", out)
        self.assertNotIn("tie-candidates", out)
        self.assertNotIn("later request", out)

    def test_contacts_not_in_ledger_and_unknown_verdict(self):
        out = console_review.render_tie_evidence(self.row(), fictional(
            "t" * 64, verdict="NONE", candidates=[], sender_kind="agency_mail", contact_agencies_not_in_ledger=1))
        self.assertIn("matches 1 agency contact(s) whose requests are not in the records ledger yet", out)
        for bad in (None, "x", {}, fictional("t" * 64, verdict="MATCH")):
            self.assertIn("Evidence is not available", console_review.render_tie_evidence(self.row(), bad))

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
