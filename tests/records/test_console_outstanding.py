"""Synthetic Home outstanding items: grouping, partial responses and unavailable inputs.

AGE-3184 (G 12-12, plain words): "Records still owed" gives the count, then one folded block per agency with each item
and what happened to it in words. The believable bug: tier tables, state codes ("not addressed") or request ids in view.
"""
import html
import http.client
import json
import re
import tempfile
import threading
import unittest
from contextlib import closing
from pathlib import Path

from campaign_tool.records import console_home as home, console_outstanding as co
from tests.records.export_console import exported, serve_export
from tests.records.test_console_board import build, put, RUN
from tests.records.test_console_copy import banned_words


class Outstanding(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.project = Path(self.tmp.name)
        build(self.project)
        self.path = self.project / "run-outputs" / RUN / "outcomes/response-items.json"
        def req(agency, ident, ratings):
            texts = ("Search logs", "Retention policy", "Vendor contract", "Other requested item")
            return {"agency_key": agency, "request_id": ident, "asks": [
                {"ask_id": "a%d" % i, "text": text, "rating": rating,
                 "evidence": [{"quote": "QUOTE-SENTINEL-1"}]} for i, (text, rating) in enumerate(zip(texts, ratings))]}
        self.doc = {"schema": "records-response-items-v1", "run_id": RUN, "requests": [
            req("tracker:beta sheriff / coroner", "L-R-3", ("missing", "withheld", "unclear", "missing")),
            req("alpha-pd", "R-2", ("answered", "answered", "answered")),
            req("alpha-pd", "R-1", ("missing", "answered", "withheld"))]}
        put(self.path, self.doc)

    def model(self):
        return home.load(**exported(self, self.project, RUN))

    def test_group_order_counts_partial_closed_links_and_privacy(self):
        model = self.model()
        rows = co.outstanding(model)
        self.assertEqual([r["tier"] for r in rows], [1, 1, 2, 3, 3, None])
        self.assertEqual([r["request_id"] for r in rows], ["R-1", "L-R-3", "L-R-3", "R-1", "L-R-3", "L-R-3"])
        self.assertTrue(all(r["request_partly_answered"] == (r["request_id"] == "R-1") for r in rows))
        self.assertTrue(all(r["closed"] == (r["request_id"] == "L-R-3") for r in rows))
        self.assertEqual(rows[1]["link"], "/agency?agency=tracker%3Abeta%20sheriff%20%2F%20coroner&request=R-3#request-1")
        page = co.render_outstanding(model)
        self.assertIn("<h2>Records still owed</h2>\n<p>6 items still owed by 2 agencies.</p>", page)
        # Agencies in tier order: alpha's missing logs item (tier 1) comes first; each item says what happened.
        self.assertLess(page.index("<summary>ALPHA-PD · 2 items</summary>"),
                        page.index("<summary>BETA SHERIFF / CORONER · 4 items</summary>"))
        self.assertIn("<li>Search logs: Not found in their reply</li><li>Vendor contract: Held back</li>", page)
        self.assertIn("<li>Vendor contract: Answer unclear (they closed the request)</li>", page)
        self.assertIn('<a href="/agency?agency=tracker%3Abeta%20sheriff%20%2F%20coroner&amp;request=R-3#request-1">Open BETA SHERIFF / '
                      'CORONER</a>', page)
        self.assertEqual(banned_words(page), [])
        for old in ("Tier 1", "Untiered", "<table", "not addressed", "L-R-3</", "Request partly answered"):
            self.assertNotIn(old, page)
        for text in (co.LABEL, 'id="outstanding"'):
            self.assertIn(text, page)
        self.assertNotIn("QUOTE-SENTINEL-1", page)
        self.assertNotIn("<form", page)
        self.assertIn(page, home.render_home(model, "unused"))

    # #2312 review 2: one agency owing items on two requests. Each request gets its own list, named by its place and
    # the day it was sent (never its reference), and its own link to that request on the agency page.
    def test_two_requests_for_one_agency_each_keep_their_link(self):
        self.doc["requests"][1] = {"agency_key": "alpha-pd", "request_id": "R-2", "asks": [
            {"ask_id": "b0", "text": "Audit trail", "rating": "missing", "evidence": []}]}
        put(self.path, self.doc)
        page = co.render_outstanding(self.model())
        self.assertIn("<summary>ALPHA-PD · 3 items</summary>", page)
        self.assertIn('<p class="request">Request 1, sent Sep 20, 2026</p><ul><li>Search logs: Not found in their reply</li>'
                      '<li>Vendor contract: Held back</li></ul><p><a href="/agency?agency=alpha-pd&amp;request=R-1#request-1">'
                      'Open request 1</a></p><p class="request">Request 2, sent date not known</p><ul><li>Audit trail: Not '
                      'found in their reply</li></ul><p><a href="/agency?agency=alpha-pd&amp;request=R-2#request-2">Open request 2</a>'
                      '</p>', page)
        self.assertNotIn("Open ALPHA-PD", page)
        self.assertIn('<a href="/agency?agency=tracker%3Abeta%20sheriff%20%2F%20coroner&amp;request=R-3#request-1">'
                      'Open BETA SHERIFF / CORONER</a>', page)  # one request: one link, as before
        self.assertEqual(banned_words(page), [])
        for code in ("R-1<", "R-2<", "L-R-3<"):
            self.assertNotIn(code, page)

    # AGE-3184 (Terra RETURN on #2356, same flaw here): the rating "missing" means only that the ask was not found in
    # the reply text read (response_items.LIMITS), so Home and the Documents page must not tell G "Not answered".
    def test_an_ask_not_found_in_the_reply_never_reads_as_not_answered(self):
        from campaign_tool.records import console_documents, item_tiers
        from campaign_tool.records.outcomes import response_items
        self.assertIn("not mentioned in the response text read", response_items.LIMITS[2])
        state = item_tiers.state_of("missing")
        for words in (co.STATE_WORDS[state], console_documents.ASK_WORDS[state]):
            self.assertEqual(words.lower(), "not found in their reply")
        for words in (*co.STATE_WORDS.values(), *console_documents.ASK_WORDS.values()):
            self.assertNotIn("not answered", words.lower())

    # #2312 review 3: Home's link must land on the same request on the agency page. Beta gets a third request listed
    # first that owes nothing; Home holds one request by its ledger alias and lists them in the other order.
    def test_each_home_link_opens_its_own_request_on_the_agency_page(self):
        timeline = self.project / "run-outputs" / RUN / "outcomes" / "timeline.json"
        doc = json.loads(timeline.read_text())
        at = next(n for n, r in enumerate(doc["requests"]) if r["agency_key"] == "tracker:beta sheriff / coroner")
        extra = json.loads(json.dumps(doc["requests"][at + 1]))
        extra.update(request_id="R-0", ledger_request_id="L-R-0")
        doc["requests"].insert(at, extra)
        put(timeline, doc)
        beta = "tracker:beta sheriff / coroner"
        self.doc["requests"] = [
            {"agency_key": beta, "request_id": "L-R-4", "asks": [{"ask_id": "x", "text": "Camera list", "rating": "missing",
                                                               "evidence": []}]},
            {"agency_key": beta, "request_id": "R-3", "asks": [{"ask_id": "y", "text": "Search logs", "rating": "missing",
                                                             "evidence": []}]}]
        put(self.path, self.doc)
        server = serve_export(self.project, RUN, actor="op", system=False)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        def get(path):
            with closing(http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=5)) as conn:
                conn.request("GET", path)
                response = conn.getresponse()
                return response.status, response.read().decode()

        status, home_page = get("/")
        self.assertEqual(status, 200)
        block = home_page.split("<summary>BETA SHERIFF / CORONER · 2 items</summary>", 1)[1].split("</details>", 1)[0]
        links = re.findall(r'<a href="([^"]+)">(Open request \d)</a>', block)
        self.assertEqual([text for _, text in links], ["Open request 2", "Open request 3"])  # the agency page's numbers
        self.assertLess(block.index("Search logs"), block.index("Camera list"))
        for (href, text), reference, item in zip(links, ("R-3", "R-4"), ("Search logs", "Camera list")):
            number = text.rsplit(" ", 1)[1]
            path, fragment = html.unescape(href).split("#", 1)
            status, page = get(path)
            self.assertEqual((status, fragment), (200, "request-" + number))
            self.assertEqual(page.count("<details id=\"request-"), 3)
            self.assertEqual(len(re.findall(r'<details id="request-\d" open>', page)), 1)
            opened = page.split('<details id="%s" open>' % fragment, 1)[1].split('<details id="request-', 1)[0]
            self.assertTrue(opened.startswith("<summary>Request %s" % number))
            # AGE-3184 #2301: the reference sits in this request's own folded box, with its ledger alias.
            self.assertIn("Request reference %s / L-%s</p>" % (reference, reference), opened)
            self.assertIn(item, block)
        status, page = get("/agency?agency=tracker%3Abeta%20sheriff%20%2F%20coroner&request=L-R-4")  # ledger alias
        self.assertIn('<details id="request-3" open>', page)
        status, page = get("/agency?agency=tracker%3Abeta%20sheriff%20%2F%20coroner&request=nope")
        self.assertEqual((status, page.count(" open>")), (200, 0))

    def test_source_order_escaping_truncation_and_readonly(self):
        asks = self.doc["requests"][2]["asks"]
        asks += [dict(asks[0], ask_id="a-last", text="Search logs <script>" + "x" * 200)]
        put(self.path, self.doc)
        before = self.path.read_bytes()
        model = self.model()
        self.assertEqual([r["ask_id"] for r in co.outstanding(model) if r["request_id"] == "R-1"], ["a0", "a-last", "a2"])
        page = co.render_outstanding(model)
        self.assertIn("&lt;script&gt;", page)
        self.assertNotIn("<script>", page)
        self.assertNotIn("x" * 161, page)
        self.assertEqual(self.path.read_bytes(), before)

    def test_missing_stale_invalid_and_empty_sources_keep_home(self):
        for mode in ("missing", "stale", "invalid", "empty"):
            with self.subTest(mode=mode):
                doc = json.loads(json.dumps(self.doc))
                if mode == "stale":
                    doc["run_id"] = "old-run"
                if mode == "empty":
                    doc["requests"] = []
                put(self.path, doc)
                if mode == "missing":
                    self.path.unlink()
                if mode == "invalid":
                    self.path.write_text("not json")
                model = self.model()
                self.assertEqual(co.outstanding(model), [])
                page = home.render_home(model, "unused")
                self.assertIn("<h1>Home</h1>", page)
                self.assertIn("Nothing is still owed" if mode == "empty" else "The agency replies for this update have not been sorted yet.", page)


if __name__ == "__main__":
    unittest.main()
