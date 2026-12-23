"""Screen C: documents and findings, on synthetic run outputs (two invented agencies)."""
import hashlib
import http.client
import json
import shutil
import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from campaign_tool.records import admin_panel as ap, console_layout
from campaign_tool.records import console_documents as cd, console_export, console_ocr, finding_review
from campaign_tool.records import console_cited_pages
from tests.records.export_console import serve_export

RUN = "run_1"
NOW = datetime(2026, 11, 5, tzinfo=timezone.utc)
H1, H2 = "1" * 64, "2" * 64


def put(path, doc):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(doc))


def build(project, drop=()):
    out = project / "run-outputs" / RUN
    docs = {
        "outcomes/received-items.json": {"schema": "records-received-item-v1", "run_id": RUN, "items": [
            {"item_id": "i-b", "original_sha256": H2, "agency_id": "beta-so", "request_id": "R-2",
             "received_at": "2026-10-01T00:00:00Z", "kind": "denial", "findings": [], "ocr_review_status": None},
            {"item_id": "i-a", "original_sha256": H1, "agency_id": "alpha-pd", "request_id": "R-1",
             "received_at": "2026-09-01T00:00:00Z", "kind": "records", "findings": [{}],
             "ocr_review_status": "pending"}]},
        "outcomes/release-links.json": {"schema": "records-release-links-v1", "run_id": RUN, "links": [
            {"link_id": "L" * 64, "host": "files.example.test", "platform": "sharepoint",
             "url_redacted": "https://files.example.test/x", "agency_ids": ["alpha-pd"],
             "sources": [{"received_at": "2026-09-01T00:00:00Z"}], "expiry": {"date": "2026-11-01"},
             "expiry_state": "stated"},
            {"link_id": "M" * 64, "host": "other.example.test", "platform": "govqa", "url_redacted": "https://other.example.test/",
             "agency_ids": [], "sources": [], "expiry": None, "expiry_state": "none_stated"}]},
        "outcomes/gap-proposals.json": {"schema": "records-gap-proposals-v1", "run_id": RUN, "agencies": [
            {"agency_id": "alpha-pd", "requests": [{"request_id": "R-1", "proposals": [
                {"proposal_id": "p2", "type": "misuse_lead", "request_id": "R-1", "quote": "low <b>q</b>", "page": 3,
                 "policy_section": None, "rule_ref": None, "confidence": "low", "question": "Q2?",
                 "review_bucket": "review_list", "review_reasons": [], "review_required": True},
                {"proposal_id": "p1", "type": "policy_gap", "request_id": "R-1", "quote": "high q", "page": 2,
                 "policy_section": {"section": "4.1"}, "rule_ref": None, "confidence": "high", "question": "Q1?",
                 "review_bucket": "proposal", "review_reasons": [], "review_required": True}]}]}]},
        "outcomes/response-items.json": {"schema": "records-response-items-v1", "run_id": RUN, "requests": [
            {"agency_key": "alpha-pd", "request_id": "R-1", "flags": [], "asks": [
                {"ask_id": "a1", "text": "The vendor contract", "rating": "missing", "evidence": [], "flags": []},
                {"ask_id": "a2", "text": "Search logs for January", "rating": "answered",
                 "evidence": [{"item_id": "i-a", "page": 1, "quote": "log"}], "flags": []}]}]},
        "text-state.json": {"schema": "records-text-state-v1", "run_id": RUN, "records": [
            {"sha256": H1, "state": "ocr_unreviewed", "words": "x"}]},
    }
    for name, doc in docs.items():
        if name not in drop:
            put(out / name, doc)


class PagePathRedaction(unittest.TestCase):
    def test_paths_are_omitted_from_rendered_source(self):
        from campaign_tool.records import console_page_page

        paths = ("/secret.txt", "./private.txt", "../private.txt",
                 "/home/user/My Documents/secret.pdf", "C:\\My Documents\\secret.pdf")
        row = {"agency": "alpha-pd", "received_at": "2026-09-01T06:30:00Z", "route": "native",
               "confidence_band": "not_applicable", "review_state": "not_applicable", "citations": [],
               "text": "\n".join("See " + path + " for details." for path in paths)}
        rendered = console_page_page._render(H1[:12], 1, row, None)
        for path in paths:
            with self.subTest(path=path):
                self.assertNotIn(path, rendered)
        self.assertEqual(rendered.count("See [omitted] for details."), len(paths))


class ScreenC(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.project = Path(self.tmp.name)

    def model(self, **kw):
        return cd.load(self.project, RUN, pages=False, **kw)

    def test_per_agency_slice_and_tier_order(self):
        build(self.project)
        m = self.model()
        self.assertEqual(cd.agencies(m), ["alpha-pd", "beta-so"])
        a = cd.view(m, "alpha-pd", NOW)
        self.assertEqual([i["item_id"] for i in a["items"]], ["i-a"])
        self.assertEqual(a["items"][0]["text_state"], "ocr_unreviewed")
        self.assertEqual(a["items"][0]["answers_asks"], ["a2"])
        self.assertEqual([x["ask_id"] for x in a["dispositions"][0]["asks"]], ["a2", "a1"])  # tier 1 logs first
        self.assertEqual([p["proposal_id"] for p in a["findings"]], ["p1", "p2"])  # high confidence first
        self.assertTrue(all(p["publishable"] is False for p in a["findings"]))
        self.assertEqual(cd.view(m, "beta-so", NOW)["findings"], [])

    def test_release_links_expiry_and_unattributed(self):
        build(self.project)
        m = self.model()
        link = cd.view(m, "alpha-pd", NOW)["release_links"][0]
        self.assertEqual((link["host"], link["status"], link["fetched"]), ("files.example.test", "expired", False))
        self.assertEqual([l["host"] for l in cd.view(m, None, NOW)["release_links"]], ["other.example.test"])

    def test_same_download_link_said_once_with_count(self):
        """AGE-3184 live census 12-15: one office listed the same site 32 times under Download links. Links that read
        the same are said once with their count; a different end date for the same site stays its own line."""
        build(self.project)
        path = self.project / "run-outputs" / RUN / "outcomes" / "release-links.json"
        doc = json.loads(path.read_text())
        first = doc["links"][0]
        doc["links"][1:1] = [dict(first, link_id=c * 64) for c in "NP"] + [
            dict(first, link_id="Q" * 64, expiry=None, expiry_state="none_stated")]
        put(path, doc)
        page = cd.render(self.model(), NOW)
        alpha = page.split("Download links they sent")[1].split("</ul>")[0]
        self.assertEqual(alpha.count("<li>"), 2)
        self.assertIn("<li>files.example.test · 3 links · expired</li>", alpha)
        self.assertIn("<li>files.example.test · no end date given</li>", alpha)
        self.assertLess(alpha.index("expired"), alpha.index("no end date"))  # first-seen order kept
        self.assertIn("<li>other.example.test · no end date given</li>", page)  # a single link has no count
        tech = page.split("<h3>Release links (listed, not fetched)</h3>")[1].split("</table>")[0]
        self.assertEqual(tech.count("<td>files.example.test</td>"), 4)  # Technical details keeps every link
        # The other order: the no-end-date link seen first comes first, and the count follows the expired ones.
        doc["links"].insert(0, doc["links"].pop(3))
        put(path, doc)
        alpha = cd.render(self.model(), NOW).split("Download links they sent")[1].split("</ul>")[0]
        self.assertLess(alpha.index("no end date"), alpha.index("· 3 links · expired"))

    def test_malformed_link_host_keeps_the_page(self):
        """Review RETURN on #2457: a host that is a nonempty list or object passes the shape check; counting the
        lines must not make it a dict key (unhashable) and break the whole page. It reads as an unnamed site and
        every other source still shows."""
        build(self.project)
        path = self.project / "run-outputs" / RUN / "outcomes" / "release-links.json"
        doc = json.loads(path.read_text())
        first = doc["links"][0]
        doc["links"][1:1] = [dict(first, link_id="N" * 64, host=["files.example.test"]),
                             dict(first, link_id="P" * 64, host={"name": "x"})]
        put(path, doc)
        page = cd.render(self.model(), NOW)
        alpha = page.split("Download links they sent")[1].split("</ul>")[0]
        self.assertIn("<li>files.example.test · expired</li>", alpha)
        self.assertIn("<li>A download site · 2 links · expired</li>", alpha)
        self.assertIn("<li>other.example.test · no end date given</li>", page)  # the other link source still shows
        self.assertIn("What they answered", page)  # and so do the other sources
        # The other order: the malformed hosts seen first come first; the valid site keeps its own line.
        doc["links"][0:0] = [doc["links"].pop(1), doc["links"].pop(1)]
        put(path, doc)
        alpha = cd.render(self.model(), NOW).split("Download links they sent")[1].split("</ul>")[0]
        self.assertLess(alpha.index("A download site · 2 links"), alpha.index("files.example.test · expired"))

    def test_html_label_escaping_and_no_fetch_wording(self):
        build(self.project)
        page = cd.render(self.model(), NOW)
        self.assertIn(cd.LABEL, page)
        self.assertIn("&lt;b&gt;q&lt;/b&gt;", page)
        self.assertNotIn("<b>q</b>", page)
        self.assertIn("not fetched", page)

    def test_plain_words_one_block_per_office_and_one_button(self):
        """AGE-3184: G reads each office's documents, answers and leads in plain words; codes stay in the boxes.

        Believable bug: the page prints run_1, a kind code (policy_gap) or a raw state to G again."""
        from tests.records.test_console_copy import banned_words
        build(self.project)
        page = cd.render(self.model(), NOW, detail_links=True, request_numbers={"alpha-pd": {"R-1": 1}})
        self.assertEqual(banned_words(page), [])
        self.assertEqual(page.count('class="task-primary"'), 1)
        self.assertIn('<h2>1 scanned document to check</h2><p>2 documents from 2 offices.', page)
        self.assertIn('href="/ocr-review">Check scanned pages</a>', page)
        for line in ('<summary><strong>Alpha pd</strong> · 1&nbsp;document · 1&nbsp;to&nbsp;check · '
                     '2&nbsp;possible&nbsp;findings</summary>',
                     'Records, received Aug 31, 2026</a> · scanned, not checked yet · answers 1 of our '
                     'questions · 1 possible finding</li>',
                     '<summary><strong>Beta so</strong> · 1&nbsp;document</summary>', 'Denial, received Sep 30, 2026',
                     '<p>1 of 2 questions answered.</p>', '<li>Search logs for January · sent</li>',
                     '<li>The vendor contract · not found in their reply</li>', '<li>files.example.test · expired</li>',
                     '<li>other.example.test · no end date given</li>'):
            self.assertIn(line, page)
        # Main's copy check bans request codes (R-1): G reads "request 1"; the code stays in Technical details.
        self.assertIn("<p>Request 1 = R-1</p>", page.split('<details class="tech">', 1)[1])
        self.assertLess(page.index("Strong lead."), page.index("Weak lead."))  # high confidence first
        self.assertNotIn('<details class="office" open', page)  # several offices: all folded
        one = cd.render(self.model(), NOW, "beta-so")
        self.assertEqual((banned_words(one), one.count('<details class="office" open>')), ([], 1))
        self.assertIn('<h2>Documents received</h2><p>1 document from 1 office. We could not tell whether 1 document '
                      'needs checking.</p>', one)  # beta-so's record is missing from text-state
        self.assertEqual(one.count('class="task-primary"'), 1)
        self.assertNotIn("Not linked to an office", one)
        for code in ("run_1", "policy_gap", "misuse_lead"):  # still there for checking, folded away
            self.assertIn(code, page.split('class="tech"', 1)[1] + page.split('class="run-details"', 1)[1])
        build(self.project, drop=("outcomes/received-items.json",))
        (self.project / "run-outputs" / RUN / "outcomes" / "received-items.json").unlink()
        empty = cd.render(self.model(), NOW)
        self.assertIn("<h2>Documents could not be loaded</h2><p>We cannot say what arrived.", empty)
        self.assertNotIn("No documents yet", empty)
        self.assertIn("received documents: unavailable", empty)

    def test_a_document_with_its_own_text_is_not_called_scanned(self):
        """AGE-7913: it waits for the same check and counts the same, but no OCR ran. Among scanned ones each keeps its own
        words. A file saved by an older engine has no mark and reads as before (the tests above)."""
        build(self.project)
        path = self.project / "run-outputs" / RUN / "text-state.json"
        own = {"sha256": H1, "state": "ocr_unreviewed", "words": "x", "own_text": True}
        put(path, {"schema": "records-text-state-v1", "run_id": RUN, "records": [own, {"sha256": H2, "state": "text_reviewed"}]})
        page = cd.render(self.model(), NOW)
        self.assertIn("<h2>1 document to check</h2><p>2 documents from 2 offices. Text is not checked until you look at it.", page)
        self.assertIn('href="/ocr-review">Check pages</a>', page)
        self.assertIn("Records, received Aug 31, 2026 · text not checked yet · answers", page)
        self.assertIn("<strong>Alpha pd</strong> · 1&nbsp;document · 1&nbsp;to&nbsp;check", page)
        self.assertIn("<td>text from the file itself, not visually checked</td>", page)
        self.assertNotRegex(page[page.index("<h1>"):], r"[Ss]canned|OCR")
        put(path, {"schema": "records-text-state-v1", "run_id": RUN, "records": [own, {"sha256": H2, "state": "ocr_unreviewed"}]})
        page = cd.render(self.model(), NOW)
        self.assertIn("<h2>2 documents to check</h2>", page)
        self.assertIn("Records, received Aug 31, 2026 · text not checked yet", page)
        self.assertIn("Denial, received Sep 30, 2026 · scanned, not checked yet", page)

    def test_an_office_with_one_request_never_says_request_1_and_counts_what_to_check(self):
        """AGE-3184 live 12-15: an office's 23 lines each read "Other, received Oct 29, 2026 · for request 1 · ...".

        With the Agency page listing only that one request, no line names it and its answers have no "Request 1:";
        with two requests every line keeps its number. A kind the reader could not name reads "Document". The folded
        office line says how many scanned documents it has to check."""
        build(self.project)
        path = self.project / "run-outputs" / RUN / "outcomes" / "received-items.json"
        doc = json.loads(path.read_text())
        doc["items"][1]["kind"] = "other"
        put(path, doc)
        one = cd.render(self.model(), NOW, "alpha-pd", request_numbers={"alpha-pd": {"R-1": 1}})
        self.assertIn("Document, received Aug 31, 2026 · scanned, not checked yet", one)
        self.assertNotIn("for request", one)
        self.assertNotIn("Other,", one)
        self.assertIn("<p>1 of 2 questions answered.</p>", one)
        self.assertIn("<p>Request 1 = R-1</p>", one.split('<details class="tech">', 1)[1])  # still mapped
        self.assertIn("<strong>Alpha pd</strong> · 1&nbsp;document · 1&nbsp;to&nbsp;check · "
                      "2&nbsp;possible&nbsp;findings</summary>", one)
        two = cd.render(self.model(), NOW, "alpha-pd", request_numbers={"alpha-pd": {"R-1": 1, "R-2": 2}})
        self.assertIn("Document, received Aug 31, 2026 · for request 1 · scanned", two)
        self.assertIn("<p>Request 1: 1 of 2 questions answered.</p>", two)
        beta = cd.render(self.model(), NOW, "beta-so", request_numbers={"beta-so": {"R-2": 1}})
        self.assertIn("<strong>Beta so</strong> · 1&nbsp;document</summary>", beta)  # nothing known to check: no count
        # A document for a request the Agency page does not list: the listed one keeps its number, in both orders.
        for first in (True, False):
            with self.subTest(unlisted_first=first):
                extra = dict(doc["items"][1], item_id="i-c", request_id="R-9")
                put(path, dict(doc, items=[doc["items"][0]] + ([extra, doc["items"][1]] if first
                                                                else [doc["items"][1], extra])))
                mixed = cd.render(self.model(), NOW, "alpha-pd", request_numbers={"alpha-pd": {"R-1": 1}})
                self.assertEqual(mixed.count("· for request 1 ·"), 1)
                self.assertIn("<p>Request 1: 1 of 2 questions answered.</p>", mixed)
        # RETURN #2467 at c048e846: a document or an answer with no request is not the sole request's, in both orders.
        for first in (True, False):
            with self.subTest(no_request_first=first):
                extra = dict(doc["items"][1], item_id="i-c", request_id=None)
                put(path, dict(doc, items=[doc["items"][0]] + ([extra, doc["items"][1]] if first
                                                                else [doc["items"][1], extra])))
                mixed = cd.render(self.model(), NOW, "alpha-pd", request_numbers={"alpha-pd": {"R-1": 1}})
                self.assertEqual(mixed.count("· for request 1 ·"), 1)
                self.assertIn("<p>Request 1: 1 of 2 questions answered.</p>", mixed)
        put(path, doc)
        v = cd.view(self.model(), "alpha-pd", NOW)
        known = v["dispositions"][0]
        for order in ([known, dict(known, request_id=None)], [dict(known, request_id=None), known]):
            with self.subTest(answers=[d["request_id"] for d in order]):
                block = cd.render_agency(dict(v, dispositions=order), request_numbers={"alpha-pd": {"R-1": 1}})
                self.assertIn("<p>Request 1: 1 of 2 questions answered.</p>", block)
                self.assertIn("<p>A request: 1 of 2 questions answered.</p>", block)
                self.assertEqual(block.count("· for request 1 ·"), 1)

    def test_documents_that_read_alike_are_one_line_and_each_keeps_its_link(self):
        """AGE-3184 census 12-16: one office listed 22 lines reading "Document, received Oct 29, 2026 · scanned, not
        checked yet"; 324 lines on the page read as 85. Alike lines are said once with how many and a numbered link to
        each document.

        Believable bugs: a document's link is lost in the join; two documents that differ in one fact (a finding, the
        day) join anyway; a document with no page of its own is counted under links that do not include it."""
        from tests.records.test_console_copy import banned_words
        build(self.project)
        path = self.project / "run-outputs" / RUN / "outcomes" / "received-items.json"
        doc = json.loads(path.read_text())
        beta = doc["items"][0]
        # Listed by item id: the unlinked "i-c0" sits between linked alike documents, so the groups must not follow order.
        extra = [dict(beta, item_id="i-c", original_sha256="3" * 64), dict(beta, item_id="i-d", original_sha256="4" * 64),
                 dict(beta, item_id="i-e", original_sha256="5" * 64, received_at="2026-10-10T20:00:00Z"),
                 dict(beta, item_id="i-c0", original_sha256="not a hash"), dict(beta, item_id="i-g", original_sha256=None),
                 dict(beta, item_id="i-h", original_sha256="6" * 64, findings=[{}])]
        put(path, dict(doc, items=doc["items"] + extra))
        page = cd.render(self.model(), NOW, "beta-so", detail_links=True, request_numbers={"beta-so": {"R-2": 1}})
        self.assertEqual(banned_words(page), [])
        links = "".join('<a href="/document?id=%s" aria-label="Open document %d of 3">%d</a>%s' % (
            digit * 12, n, n, " " if n < 3 else "") for n, digit in enumerate("234", 1))
        self.assertIn('<li>Denial, received Sep 30, 2026 · 3 like this.<span class="alike">Open: %s</span></li>'
                      % links, page)
        self.assertIn("<li>Denial, received Sep 30, 2026 · 2 like this.</li>", page)  # no page: no numbers
        self.assertIn('<li><a href="/document?id=666666666666">Denial, received Sep 30, 2026</a> · 1 possible finding'
                      "</li>", page)
        self.assertIn('<li><a href="/document?id=555555555555">Denial, received Oct 10, 2026</a></li>', page)
        self.assertEqual(page.count('href="/document?id='), 5)  # every linked document once, none twice
        self.assertIn("<strong>Beta so</strong> · 7&nbsp;documents", page)  # the office still counts each one
        # Without detail pages the five alike lines are one line, with no numbers to tap.
        plain = cd.render(self.model(), NOW, "beta-so", request_numbers={"beta-so": {"R-2": 1}})
        self.assertIn("<li>Denial, received Sep 30, 2026 · 5 like this.</li>", plain)
        self.assertNotIn("Open:", plain)

    def test_each_date_a_document_gives_stands_on_its_line_with_or_without_a_request(self):
        """Contract: a received item's dates are on this page, in the list G reads. Bug caught: a date in a message
        that is under no request, or one we could not read as a date, is on no page at all."""
        from tests.records.test_console_copy import banned_words, visible_text
        build(self.project)

        def stated(text, day, inferred=False):
            return {"date_text": text, "date": day, "year_inferred": inferred, "page": 1, "quote": "x"}
        first = stated("December 20, 2026", "2026-12-20")
        self.edit("outcomes/received-items.json", lambda doc: (
            doc["items"][0].update(deadlines=[first, dict(first, quote="y"), stated("February 31 <b>", None)]),
            doc["items"].append({"item_id": "i-c", "original_sha256": "3" * 64, "agency_id": None, "request_id": None,
                                 "received_at": "2026-12-20T20:00:00Z", "kind": "other", "findings": [],
                                 "deadlines": [stated("January 15", "2026-01-15", True)]})))
        page = cd.render(self.model(), NOW, detail_links=True, request_numbers={"beta-so": {"R-2": 1, "R-3": 2}})
        self.assertIn('<li><a href="/document?id=222222222222">Denial, received Sep 30, 2026</a> · for request 1 · gives the '
                      'date Dec 20, 2026 · gives the date “February 31 &lt;b&gt;”</li>', page)
        self.assertIn('<li><a href="/document?id=333333333333">Document, received Dec 20, 2026</a> · gives the date Jan 15</li>',
                      page.split("<strong>Not linked to an office</strong>", 1)[1])  # no year: the document gives none
        self.assertEqual((visible_text(page).count("gives the date"), banned_words(page)), (3, []))

    def test_task_box_never_claims_clear_from_a_missing_or_unknown_source(self):
        """Terra RETURN at 0c29f8ab: an unread list is not an empty or checked one.

        Believable bug: received-items or text-state is missing and the box still says "No documents yet"
        or "Nothing to check"."""
        build(self.project)
        state = self.project / "run-outputs" / RUN / "text-state.json"
        doc = json.loads(state.read_text())
        known = [{"sha256": H1, "state": "text_reviewed", "words": "x"}, {"sha256": H2, "state": "text_reviewed", "words": "x"}]
        put(state, dict(doc, records=known))
        self.assertIn("<p>2 documents from 2 offices. Nothing to check.</p>", cd.render(self.model(), NOW))
        put(state, dict(doc, records=[known[0], {"sha256": H2, "state": "something_new", "words": "x"}]))
        unknown = cd.render(self.model(), NOW)
        self.assertIn("<p>2 documents from 2 offices. We could not tell whether 1 document needs checking.</p>", unknown)
        self.assertNotIn("Nothing to check", unknown)
        state.unlink()
        missing = cd.render(self.model(), NOW)
        self.assertIn("We could not tell whether 2 documents need checking.", missing)
        self.assertNotIn("Nothing to check", missing)
        self.assertEqual(missing.count('<a class="task-primary" href="/ocr-review">Check scanned pages</a>'), 1)

    def test_unlinked_answers_show_with_their_caveat(self):
        """Terra RETURN at 0c29f8ab: answers for a request linked to no office stay visible, and every
        answer list says a computer sorted it (item_tiers ratings need review and are not legal findings)."""
        build(self.project)
        path = self.project / "run-outputs" / RUN / "outcomes" / "response-items.json"
        doc = json.loads(path.read_text())
        doc["requests"].append({"agency_key": None, "request_id": "R-9", "flags": [], "asks": [
            {"ask_id": "a9", "text": "Unlinked ask", "rating": "answered", "evidence": [], "flags": []}]})
        doc["requests"].append({"agency_key": None, "request_id": "R-8", "flags": [], "asks": [
            {"ask_id": "a8", "text": "Second ask", "rating": "answered", "evidence": [], "flags": []}]})
        put(path, doc)
        page = cd.render(self.model(), NOW)
        unlinked = page.split("<strong>Not linked to an office</strong>", 1)[1]
        self.assertIn("Request 1: 1 of 1 question answered.", unlinked)
        self.assertIn("Request 2: 1 of 1 question answered.", unlinked)  # two requests in one block: 1, then 2
        self.assertLess(unlinked.index("Unlinked ask"), unlinked.index("Second ask"))
        self.assertIn("<p>Request 1 = R-9; Request 2 = R-8</p>", unlinked)  # codes only inside Technical details
        self.assertIn("<li>Unlinked ask · sent</li>", unlinked)
        self.assertEqual(page.count("<h3>What they answered</h3><p>%s</p>" % cd.ANSWERS_CAVEAT), 2)

    def test_requests_carry_the_agency_page_numbers(self):
        """RETURN #2289 at 8a058d70: Documents numbered requests by their order in its own view, so a document
        for only an office's second request read "for request 1" while the Agency page called it Request 2.

        Synthetic board run: alpha-pd has tracker requests R-1 then R-2; the only document and the first answers
        listed are for R-2. Both served pages must give R-2 the same number; an unread request list gives none."""
        from campaign_tool.records import console_board as cb
        from tests.records import test_console_board as tcb
        tcb.build(self.project)
        out = self.project / "run-outputs" / RUN / "outcomes"
        put(out / "received-items.json", {"schema": "records-received-item-v1", "run_id": RUN, "items": [
            {"item_id": "i-2", "original_sha256": H2, "agency_id": "alpha-pd", "request_id": "R-2",
             "received_at": "2026-10-01T00:00:00Z", "kind": "records", "findings": [], "ocr_review_status": None}]})
        put(out / "response-items.json", {"schema": "records-response-items-v1", "run_id": RUN, "requests": [
            {"agency_key": "alpha-pd", "request_id": "R-2", "flags": [], "asks": [
                {"ask_id": "b1", "text": "Second request ask", "rating": "answered", "evidence": [], "flags": []}]},
            {"agency_key": "alpha-pd", "request_id": "R-1", "flags": [], "asks": [
                {"ask_id": "a1", "text": "First request ask", "rating": "missing", "evidence": [], "flags": []}]}]})
        self.assertEqual(cb.request_numbers(cb.agency_view(cb.load(self.project, RUN), "alpha-pd"))["R-2"], 2)
        server = serve_export(self.project, RUN, actor="op", system=False)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        pages = {}
        try:
            for path in ("/agency?agency=alpha-pd", "/documents?agency=alpha-pd"):
                with closing(http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=5)) as conn:
                    conn.request("GET", path)
                    r = conn.getresponse()
                    pages[path.split("?")[0]] = (r.status, r.read().decode())
        finally:
            server.shutdown()
            server.server_close()
        self.assertEqual(pages["/agency"][0], 200)
        self.assertIn('<section aria-label="Request 2">', pages["/agency"][1])
        status, docs = pages["/documents"]
        self.assertEqual(status, 200)
        self.assertIn("Records, received Sep 30, 2026</a> · for request 2", docs)  # Oct 1 UTC is Sep 30 Pacific
        self.assertNotIn("for request 1", docs)
        self.assertIn("<p>Request 2: 1 of 1 question answered.</p><ul><li>Second request ask", docs)
        self.assertIn("<p>Request 1: 0 of 1 question answered.</p><ul><li>First request ask", docs)
        self.assertIn("<p>Request 1 = R-1; Request 2 = R-2</p>", docs.split('<details class="tech">', 1)[1])
        (out / "timeline.json").unlink()  # the Agency page's list cannot be read: no guessed number
        self.assertIsNone(cd.agency_page_numbers(self.project, RUN))
        unread = cd.render(self.model(), NOW, "alpha-pd", request_numbers=cd.agency_page_numbers(self.project, RUN))
        self.assertNotIn("for request", unread)
        self.assertEqual(unread.count("<p>A request: "), 2)
        self.assertNotIn("Request 1", unread)

    def test_each_missing_source_is_named_not_empty_success(self):
        build(self.project, drop=("outcomes/gap-proposals.json", "outcomes/release-links.json"))
        m = self.model()
        src = cd.sources(m)
        self.assertEqual(src["proposals"]["code"], "missing")
        self.assertEqual(src["links"]["state"], "unavailable")
        self.assertEqual(src["received"]["state"], "ok")
        page = cd.render(m, NOW)
        self.assertIn("suggested findings: unavailable", page)
        self.assertEqual(len(cd.view(m, "alpha-pd", NOW)["items"]), 1)

    def test_stale_or_wrong_schema_source_is_refused(self):
        build(self.project)
        out = self.project / "run-outputs" / RUN / "outcomes"
        doc = json.loads((out / "gap-proposals.json").read_text())
        doc["run_id"] = "other"
        put(out / "gap-proposals.json", doc)
        put(out / "release-links.json", {"schema": "nope", "run_id": RUN})
        (out / "response-items.json").write_text("{bad")
        src = cd.sources(self.model())
        self.assertEqual(src["proposals"]["code"], "run_mismatch")
        self.assertEqual(src["links"]["code"], "schema_invalid")
        self.assertEqual(src["response"]["code"], "unreadable")
        self.assertEqual(src["tiers"]["state"], "unavailable")

    def test_only_produced_asks_count_as_answered(self):
        build(self.project)
        out = self.project / "run-outputs" / RUN / "outcomes" / "response-items.json"
        doc = json.loads(out.read_text())
        ev = [{"item_id": "i-a", "page": 1, "quote": "x"}]
        doc["requests"][0]["asks"] += [
            {"ask_id": "a3", "text": "w", "rating": "withheld", "evidence": ev, "flags": []},
            {"ask_id": "a4", "text": "n", "rating": "no_records", "evidence": ev, "flags": []}]
        put(out, doc)
        item = cd.view(self.model(), "alpha-pd", NOW)["items"][0]
        self.assertEqual(item["answers_asks"], ["a2"])

    def test_malformed_source_shape_degrades_only_that_source(self):
        build(self.project)
        out = self.project / "run-outputs" / RUN / "outcomes"
        doc = json.loads((out / "release-links.json").read_text())
        doc["links"] = [None]
        put(out / "release-links.json", doc)
        prop = json.loads((out / "gap-proposals.json").read_text())
        prop["agencies"][0]["requests"] = [None]
        put(out / "gap-proposals.json", prop)
        m = self.model()
        src = cd.sources(m)
        self.assertEqual(src["links"]["code"], "shape_invalid")
        self.assertEqual(src["proposals"]["code"], "shape_invalid")
        self.assertEqual(src["received"]["state"], "ok")
        self.assertIn("alpha-pd", cd.agencies(m))
        self.assertIn("release links: unavailable", cd.render(m, NOW))

    def test_each_remaining_malformed_shape_isolates_one_source(self):
        cases = [("received-items.json", "items", None, "received"), ("release-links.json", "links", 1, "links"),
                 ("release-links.json", "links", None, "links"), ("gap-proposals.json", "agencies", None, "proposals"),
                 ("response-items.json", "requests", None, "response")]
        for name, field, bad, source in cases:
            with self.subTest(file=name, field=field, bad=bad):
                tmp = tempfile.TemporaryDirectory()
                self.addCleanup(tmp.cleanup)
                project = Path(tmp.name)
                build(project)
                path = project / "run-outputs" / RUN / "outcomes" / name
                doc = json.loads(path.read_text())
                doc[field] = bad
                put(path, doc)
                m = cd.load(project, RUN, pages=False)
                self.assertEqual(cd.sources(m)[source]["code"], "shape_invalid")
                page = cd.render(m, NOW)
                self.assertIn(console_layout.plain([source])[0] + ": unavailable", page)
                self.assertIn("alpha-pd", page)
        # nested null list and text-state record missing its state
        build(self.project)
        out = self.project / "run-outputs" / RUN
        prop = json.loads((out / "outcomes" / "gap-proposals.json").read_text())
        prop["agencies"][0]["requests"][0]["proposals"] = None
        put(out / "outcomes" / "gap-proposals.json", prop)
        put(out / "text-state.json", {"schema": "records-text-state-v1", "run_id": RUN, "records": [{"sha256": H1}]})
        m = self.model()
        src = cd.sources(m)
        self.assertEqual((src["proposals"]["code"], src["textstate"]["code"]), ("shape_invalid", "shape_invalid"))
        self.assertEqual(src["received"]["state"], "ok")
        cd.render(m, NOW)

    def test_malformed_scalar_fields_isolate_one_source(self):
        cases = [
            ("received-items.json", lambda d: d["items"][0].__setitem__("findings", 1), "received"),
            ("received-items.json", lambda d: d["items"][0].__setitem__("deadlines", 1), "received"),
            ("received-items.json", lambda d: d["items"][0].__setitem__("deadlines", [{"date": None}]), "received"),
            ("received-items.json", lambda d: d["items"][0].__setitem__("original_sha256", []), "received"),
            ("received-items.json", lambda d: d["items"][0].__setitem__("item_id", []), "received"),
            ("gap-proposals.json", lambda d: d["agencies"][0]["requests"][0]["proposals"][0].__setitem__("confidence", []),
             "proposals"),
            ("response-items.json", lambda d: d["requests"][0].__setitem__("agency_key", []), "tiers"),
            ("response-items.json", lambda d: d["requests"][0]["asks"][0].__setitem__("evidence", 1), "tiers"),
        ]
        for name, fn, source in cases:
            with self.subTest(file=name, source=source):
                tmp = tempfile.TemporaryDirectory()
                self.addCleanup(tmp.cleanup)
                project = Path(tmp.name)
                build(project)
                path = project / "run-outputs" / RUN / "outcomes" / name
                doc = json.loads(path.read_text())
                fn(doc)
                put(path, doc)
                m = cd.load(project, RUN, pages=False)
                # response-tier shapes are refused early by item_tiers (RF1450-8)
                expected = "response_items_invalid" if source == "tiers" else "shape_invalid"
                self.assertEqual(cd.sources(m)[source]["code"], expected)
                page = cd.render(m, NOW)
                self.assertIn(console_layout.plain([source])[0] + ": unavailable", page)
                self.assertIn("alpha-pd", page)

    def test_symlinked_source_is_refused(self):
        build(self.project)
        out = self.project / "run-outputs" / RUN / "outcomes"
        real = out / "gap-proposals.json"
        moved = self.project / "elsewhere.json"
        real.rename(moved)
        real.symlink_to(moved)
        self.assertEqual(self.model()["proposals"]["code"], "not_regular_file")

    def test_bad_run_id_and_cli(self):
        with self.assertRaises(ValueError):
            cd.load(self.project, "../x")
        build(self.project)
        self.assertEqual(cd.main(["--project", str(self.project), "--run-id", "a/b"]), 2)
        self.assertEqual(cd.main(["--project", str(self.project), "--run-id", RUN, "--agency", "x y"]), 2)
        target = self.project / "page.html"
        self.assertEqual(cd.main(["--project", str(self.project), "--run-id", RUN, "--html", str(target),
                                  "--now", "2026-11-05T00:00:00Z"]), 0)
        self.assertIn("alpha-pd", target.read_text())
        self.assertEqual(cd.main(["--project", str(self.project), "--run-id", RUN, "--html", str(target)]), 2)  # no overwrite

    def panel(self, *args, **kwargs):
        server = (serve_export if args else ap.build_server)(*args, actor="op", system=False, **kwargs)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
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

        return get

    def edit(self, relative, update):
        path = self.project / "run-outputs" / RUN / relative
        doc = json.loads(path.read_text())
        update(doc)
        put(path, doc)

    def test_panel_route(self):
        build(self.project)
        self.edit("outcomes/received-items.json", lambda doc: doc["items"].append(
            {"item_id": "i-unbound", "agency_id": "alpha-pd"}))
        get = self.panel(self.project, RUN)
        status, body = get("/documents?agency=alpha-pd")
        self.assertEqual(status, 200)
        self.assertIn("alpha-pd", body)
        self.assertNotIn("beta-so", body)
        self.assertIn('href="/holds"', body)
        self.assertIn("i-unbound", body)
        self.assertEqual(body.count('href="/document?id='), 1)
        self.assertIn(f'href="/document?id={H1[:12]}"', body)
        self.assertNotIn(H1, body)
        self.assertEqual(get("/documents?agency=bad%20id")[0], 400)
        self.assertEqual(get("/documents", host="evil.test")[0], 403)
        self.assertEqual(get("/nope")[0], 404)

    def test_document_detail_prefix_is_exact_and_unambiguous(self):
        build(self.project)
        received = "outcomes/received-items.json"
        self.edit(received, lambda doc: doc["items"].append(dict(doc["items"][1], item_id="i-repeat")))
        get = self.panel(self.project, RUN)
        path = "/document?id=" + H1[:12]
        self.assertEqual(get(path)[0], 200)
        for bad in ("/document", "/document?id=abcdefABCDEF", "/document?id=" + H1, path + "&id=" + H1[:12],
                    path + "&extra=", path + "&", "/document?id=../../elsewhere"):
            with self.subTest(bad=bad):
                status, body = get(bad)
                self.assertEqual(status, 400)
                self.assertNotRegex(body, r"[0-9a-f]{64}|\.\./elsewhere")
        self.assertEqual(get("/document?id=" + "f" * 12)[0], 404)
        self.edit(received, lambda doc: doc["items"].append(dict(doc["items"][1], original_sha256=H1[:12] + "a" * 52)))
        status, body = get(path)
        self.assertEqual(status, 409)
        self.assertIn("more than one document", body)
        self.assertNotRegex(body, r"[0-9a-f]{64}")
        self.edit(received, lambda doc: doc.update(run_id="stale"))
        self.assertEqual(get(path)[0], 503)

    def test_the_line_each_date_was_read_from_is_kept_for_checking(self):
        """Contract: the words behind a date are on this page, under Technical details. Bug caught: the date alone, with
        nothing to check it against; or a date whose line the run did not keep shown as if that line were empty."""
        from tests.records.test_console_copy import banned_words, visible_text
        build(self.project)
        self.edit("outcomes/received-items.json", lambda doc: doc["items"][0].update(deadlines=[
            {"date_text": "December 20, 2026", "date": "2026-12-20", "year_inferred": False, "page": None,
             "quote": "You will have <all> records by December 20, 2026."},
            {"date_text": "January 15", "date": "2026-01-15", "year_inferred": True, "page": 1}]))
        page = self.panel(self.project, RUN)("/documents")[1]
        self.assertIn('<h3>Dates they give</h3><table><caption>Dates they give</caption><thead><tr><th scope="col">Date</th>'
                      '<th scope="col">Item</th><th scope="col">Page</th><th scope="col">Read from this line</th></tr></thead><tbody>'
                      '<tr><td>Dec 20, 2026</td><td>i-b</td><td></td><td>You will have &lt;all&gt; records by December 20, 2026.</td></tr>'
                      '<tr><td>Jan 15</td><td>i-b</td><td><a href="/page?doc=222222222222&amp;p=1">1</a></td><td>not recorded</td></tr></tbody></table>', page)
        self.assertEqual(page.count("<h3>Dates they give</h3>"), 1)  # the other office gave no date: no empty table
        self.assertNotIn("You will have", visible_text(page))
        self.assertEqual(banned_words(page), [])

    def test_document_detail_pin_parity_and_privacy(self):
        build(self.project)
        image, failed = "3" * 64, "4" * 64
        self.edit("outcomes/received-items.json", lambda doc: doc["items"].extend([
            {"original_sha256": image, "kind": "image-fixture.pdf", "agency_id": "alpha-pd/private"},
            {"original_sha256": failed, "request_id": "attic/private/" + H1}]))
        self.edit("text-state.json", lambda doc: doc["records"].extend([
            {"sha256": H2, "state": "text_reviewed"}, {"sha256": image, "state": "awaiting_ocr"},
            {"sha256": failed, "state": "could_not_be_read", "words": "raw document canary"}]))
        self.edit("outcomes/response-items.json", lambda doc: doc["requests"][0]["asks"].extend([
            {"ask_id": "a3", "rating": "withheld", "evidence": [{"item_id": "i-a"}]},
            {"ask_id": "foreign-ask", "rating": "answered", "evidence": [{"item_id": "i-b"}]}]))
        self.edit("outcomes/response-items.json", lambda doc: doc["requests"].append(
            {"agency_key": "beta-so", "request_id": "R-2", "asks": [
                {"ask_id": "beta-ask", "rating": "answered", "evidence": [{"item_id": "i-b"}]}]}))
        # A shared link's merged date is specifically cited to beta, not every source it mentions.
        self.edit("outcomes/release-links.json", lambda doc: doc["links"][0].update(
            sources=[{"original_sha256": H1, "item_id": "i-a"}, {"original_sha256": H2, "item_id": "i-b"}],
            expiry={"date": "2025-11-01", "original_sha256": H2}))
        ledger = self.project / console_export.LEDGER
        ledger.parent.mkdir()
        with closing(sqlite3.connect(ledger)) as db, db:
            db.execute("CREATE TABLE page_state(original_sha256, page_no, method, status, reason, needs_visual_review, "
                       "confidence, derivative_sha256)")
            db.executemany("INSERT INTO page_state VALUES (?, ?, ?, ?, NULL, 1, ?, ?)", [
                (H2, 1, "legacy-intake:pdf", "ok", None, H2),
                (H1, 1, "local-ocr-3", "partial", 47, H1), (H1, 2, "local-ocr-3", "partial", 93, H1)])

        root = self.project / "hosting"
        name = "20261105T000000Z-" + RUN
        pinned = root / "exports" / name
        root.mkdir(mode=0o700)
        pinned.mkdir(parents=True, mode=0o700)
        shutil.copytree(self.project / "run-outputs", pinned / "run-outputs")
        (pinned / ledger.parent.name).mkdir()
        shutil.copyfile(ledger, pinned / console_export.LEDGER)
        # Real pinned snapshot reader and file verification; no export builder/trust access.
        pid = "1" * 16
        put(pinned / "console-model/ocr-pages.json", {
            "schema": console_export.MODEL_SCHEMA, "source_project_id": pid, "state": "ok", "truncated": True,
            "counts": {"pending": 2}, "rows": [
                {"original_sha256": H1, "page_no": n, "confidence": conf, "state": "pending",
                 "text": "raw document canary", "id": f"{H1}-{n}"} for n, conf in [(1, 47), (2, 93)]]})
        files = {str(p.relative_to(pinned)): hashlib.sha256(p.read_bytes()).hexdigest()
                 for p in pinned.rglob("*") if p.is_file()}
        put(pinned / "EXPORT.json", {"schema": console_export.SCHEMA, "run_id": RUN, "source_project_id": pid,
                                     "exported_at": "2026-11-05T00:00:00Z", "files": files})
        (root / "current").symlink_to(Path("exports") / name)
        analysis = self.project / "analysis"
        analysis.mkdir()
        plain = self.panel(export_root=str(root), run_id="auto")  # the same export, without the analysis folder
        exported = self.panel(export_root=str(root), run_id="auto", analysis_root=str(analysis.resolve()))

        def findings(_root, *, agency):
            return [{"agency": agency, "topic": topic, "review_state": "unreviewed", "claim": "raw finding canary",
                     "facts": [{"source_sha256": digest, "quote": "raw quote canary"}]}
                    for topic, digest in [("Search oversight", H1), ("Wrong original", H1[:12] + "e" * 52)]]

        with mock.patch.object(finding_review, "list_findings", side_effect=findings) as listed, \
                mock.patch.object(console_ocr, "_page_text", side_effect=AssertionError("opened evidence text")):
            for digest, expected in (
                (H1, ("alpha-pd", "R-1", "2026-08-31 17:00 PDT", "<dd>records</dd>", "<dd>2</dd>",
                      "<dd>OCR — awaiting visual review</dd>",
                      "<td>1</td><td>Below 80", "<td>2</td><td>80 or above", "Awaiting review", 'href="/ocr-review"',
                      "<td>a2</td><td>produced", "<td>a3</td><td>withheld")),
                (H2, ("beta-so", "<dd>1</dd>", "<dd>Native</dd>", "2025-11-01", "Expired", "<td>beta-ask</td>")),
                (image, ("<dd>Awaiting OCR</dd>", "<dd>Unknown</dd>")), (failed, ("<dd>Read error</dd>", "<dd>Unknown</dd>", "<p>Steps unavailable.</p>"))):
                with self.subTest(digest=digest[:12]):
                    path = "/document?id=" + digest[:12]
                    status, local = plain(path)
                    self.assertEqual(status, 200)
                    # Change a run fact of the project after the export. Export cannot borrow it or read another run.
                    if digest == H1:
                        self.edit("text-state.json", lambda doc: doc["records"][0].update(state="waiting"))
                    status, pinned_page = exported(path)
                    self.assertEqual(status, 200)
                    for body in (local, pinned_page):
                        for marker in expected:
                            self.assertIn(marker, body)
                        for private in ("raw document canary", "raw finding canary", "raw quote canary", "image-fixture.pdf",
                                        "alpha-pd/private", "attic/private", "files.example.test", "foreign-ask", "Wrong original"):
                            self.assertNotIn(private, body)
                        self.assertNotRegex(body, r"[0-9a-fA-F]{64}")
                        self.assertNotIn("<form", body)
                    if digest == H1:
                        self.assertNotIn("2025-11-01", pinned_page)
                        self.assertIn("Only part of the OCR review queue is in this export.", pinned_page)
                        self.assertIn("Search oversight", pinned_page)
                        self.assertNotIn("Search oversight", local)
        self.assertEqual({call.kwargs["agency"] for call in listed.call_args_list}, {"alpha-pd", "beta-so"})

    def test_cited_page_viewer_export_and_live_parity(self):
        build(self.project)
        hostile = "<script>alert(1)</script> & \"q\" " + "d" * 64 + " /home/user/secret/file.txt"
        row = lambda sha, page, text, route, band, review, cites: {
            "original_sha256": sha, "page": page, "agency": "alpha-pd", "received_at": "2026-09-01T06:30:00Z", "route": route,
            "confidence_band": band, "review_state": review, "text": text,
            "text_sha256": hashlib.sha256(text.encode()).hexdigest(), "citations": cites}
        kinds = [{"kind": "fact", "id": "alpha-pd/x/1", "label": "retention"}, {"kind": "gap", "id": "p1", "label": "policy_gap"},
                 {"kind": "deadline", "id": "i-a/1", "label": "2026-11-30"}]
        cited = {"schema": "records-console-cited-pages-v1", "source_project_id": "1" * 16, "state": "ok", "run_id": RUN,
                 "pages": [row(H1, 2, "Native line one\nline two", "native", "not_applicable", "not_applicable", kinds),
                           row(H1, 3, hostile, "ocr", "below_80", "pending", kinds[:1])],
                 "not_exported": [{"original_sha256": H1, "page": 5, "reason": "page_bytes"}]}
        self.edit("outcomes/gap-proposals.json", lambda doc: doc["agencies"][0]["requests"][0]["proposals"][1].update(
            item_id="i-a", evidence_kind="document"))
        root, name = self.project / "hosting", "20261105T000000Z-" + RUN
        pinned = root / "exports" / name
        root.mkdir(mode=0o700)
        pinned.mkdir(parents=True, mode=0o700)
        (pinned / "console-model").mkdir()
        (pinned / "console-model" / "cited-pages.json").write_bytes(console_cited_pages.encode(cited))

        def seal():
            shutil.copytree(self.project / "run-outputs", pinned / "run-outputs", dirs_exist_ok=True)
            names = {str(p.relative_to(pinned)): hashlib.sha256(p.read_bytes()).hexdigest()
                     for p in pinned.rglob("*") if p.is_file() and p.name != "EXPORT.json"}
            put(pinned / "EXPORT.json", {"schema": console_export.SCHEMA, "run_id": RUN, "source_project_id": "1" * 16,
                                         "exported_at": "2026-11-05T00:00:00Z", "files": names})
        seal()
        (root / "current").symlink_to(Path("exports") / name)
        get = self.panel(export_root=str(root), run_id="auto")
        documents = get("/documents?agency=alpha-pd")[1]
        self.assertEqual(documents.count('href="/page?doc='), 1)  # only the document-backed proposal row
        self.assertIn(f'href="/page?doc={H1[:12]}&amp;p=2"', documents)
        self.assertEqual(documents.count('href="/document?id='), 1)
        status, body = get(f"/page?doc={H1[:12]}&p=2")
        self.assertEqual(status, 200)
        for marker in ("Private; source text, review required; not for publication", "alpha-pd", "2026-08-31 23:30 PDT",
                       "<dd>Native</dd>", "<pre>Native line one\nline two</pre>", "Fact statement: retention",
                       "Gap proposal: policy_gap", "Deadline: 2026-11-30"):
            self.assertIn(marker, body)
        # AGE-3184 census 12-16: the heading named the office by its key read as words ("Pasorobles") while
        # the Documents list used its name. Same names as the list; unreadable sheets keep the old words.
        with mock.patch("campaign_tool.records.console_page_facts.agency_names",
                        return_value={"alpha-pd": "Alpha Police Department", "beta-so": "Beta Sheriff"}):
            named = get(f"/page?doc={H1[:12]}&p=2")[1]
        self.assertIn("<h1>Page 2 of a document from Alpha Police Department</h1>", named)
        with mock.patch("campaign_tool.records.console_page_facts.agency_names",
                        side_effect=OSError("unreadable")):
            status, kept = get(f"/page?doc={H1[:12]}&p=2")
        self.assertEqual(status, 200)
        self.assertIn("<h1>Page 2 of a document from Alpha pd</h1>", kept)
        status, body = get(f"/page?doc={H1[:12]}&p=3")
        self.assertEqual(status, 200)
        for marker in ("<dd>OCR</dd>", "Below 80", "Awaiting review", "&lt;script&gt;alert(1)&lt;/script&gt; &amp;"):
            self.assertIn(marker, body)
        self.assertNotIn("<script>", body)
        self.assertNotRegex(body, r"[0-9a-fA-F]{64}")
        self.assertNotIn("/home/user", body)
        self.assertNotIn("<form", body)
        status, body = get(f"/page?doc={H1[:12]}&p=5")
        self.assertEqual(status, 200)
        self.assertIn("larger than the export's per-page limit", body)
        self.assertEqual(get(f"/page?doc={H1[:12]}&p=4")[0], 404)  # not cited
        self.assertEqual(get("/page?doc=" + "f" * 12 + "&p=2")[0], 404)
        for bad in ("/page", f"/page?doc={H1[:12]}", f"/page?doc={H1}&p=2", f"/page?doc={H1[:12]}&p=0",
                    f"/page?doc={H1[:12]}&p=2&p=3", f"/page?doc={H1[:12]}&p=2&x=1", f"/page?doc={H1[:12]}&p=%d" % 10 ** 12):
            with self.subTest(bad=bad):
                self.assertEqual(get(bad)[0], 400)
        # RETURN #2514: an alias resolves to the office the list names before the name lookup.
        (pinned / "agency-aliases.tsv").write_text("agency_key\talias\nalpha-police\talpha-pd\n")
        seal()
        with mock.patch("campaign_tool.records.console_page_facts.agency_names",
                        return_value={"alpha-police": "Alpha Police Department"}):
            aliased = get(f"/page?doc={H1[:12]}&p=2")[1]
        self.assertIn("<h1>Page 2 of a document from Alpha Police Department</h1>", aliased)
        (pinned / "agency-aliases.tsv").unlink()
        # A second received document sharing the prefix, even one that cites no page, makes it ambiguous.
        self.edit("outcomes/received-items.json", lambda doc: doc["items"].append(
            {"item_id": "i-c", "original_sha256": H1[:12] + "a" * 52, "agency_id": "alpha-pd"}))
        seal()
        self.assertEqual(get(f"/page?doc={H1[:12]}&p=2")[0], 409)
        # An older export without the model is unavailable, never "not cited".
        (pinned / "console-model" / "cited-pages.json").unlink()
        seal()
        self.assertEqual(self.panel(export_root=str(root), run_id="auto")(f"/page?doc={H1[:12]}&p=2")[0], 503)


if __name__ == "__main__":
    unittest.main()
