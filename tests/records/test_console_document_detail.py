"""/document?id= reads in plain words (AGE-3184), on the synthetic two-agency run of test_console_documents.

Contract: the text G sees outside Technical details names the document by what it is and who sent it, says whether its
text can be used, and offers one button only when scanned pages wait for a check; it shows no hash, file id, OCR band
or internal state name. The believable bugs: the old "Document 111111111111" heading or a raw state such as
"ocr_unreviewed" coming back, a page that waits for a check without the button, or a button on a page with nothing to do.
"""
import http.client
import re
import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing, nullcontext
from pathlib import Path
from unittest import mock

from campaign_tool.records import console_export, console_journal, console_ocr, console_page_document as doc
from campaign_tool.records.extraction_ledger import ensure_schema
from campaign_tool.records.ledger import store
from tests.records.export_console import console_for
from tests.records.test_console_copy import banned_words, visible_text
from tests.records.test_console_documents import H1, H2, RUN, build, put


class DocumentPlainWords(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.project = Path(tmp.name)
        build(self.project)
        out = self.project / "run-outputs" / RUN
        put(out / "outcomes/release-links.json", {"schema": "records-release-links-v1", "run_id": RUN, "links": [
            {"link_id": "L" * 64, "host": "files.example.test", "platform": "sharepoint",
             "url_redacted": "https://files.example.test/x", "agency_ids": ["alpha-pd"],
             "sources": [{"original_sha256": H1, "item_id": "i-a"}], "expiry": {"date": "2026-11-01"},
             "expiry_state": "stated"}]})
        ledger = self.project / console_export.LEDGER
        store.initialize(ledger)
        with closing(sqlite3.connect(ledger)) as db, db:
            ensure_schema(db)  # without its tables the export has no list of scanned pages
            db.executemany("INSERT INTO page_state(original_sha256, page_no, method, status, needs_visual_review, "
                           "confidence, derivative_sha256) VALUES (?, ?, ?, ?, 1, ?, ?)", [
                (H1, 1, "local-ocr-3", "partial", 47, H1), (H1, 2, "local-ocr-3", "partial", 93, H1)])
        server = console_for(self)(self.project, RUN, actor="op", system=False)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.port = server.server_address[1]

    def get(self, path):
        with closing(http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)) as conn:
            conn.request("GET", path)
            response = conn.getresponse()
            return response.status, response.read().decode()

    def test_scanned_document_with_pages_to_check(self):
        status, page = self.get("/document?id=" + H1[:12])
        self.assertEqual(status, 200)
        self.assertEqual(banned_words(page), [])
        self.assertEqual(re.findall(r'class="task-primary" href="([^"]+)"', page), ["/ocr-review"])
        for code in (H1[:12], "OCR — awaiting visual review", "Below 80", "<td>a2</td>"):
            self.assertIn(code, page)  # the evidence is kept, under Technical details
        self.assertEqual(visible_text(page[page.index("<main"):]).strip(), (
            "Records from Alpha pd What this document is, whether its text can be used, and what it answers. Nothing here "
            "is public. Back to documents 2 scanned pages to check Received Aug 31, 2026 · 2 pages. "
            "Check scanned pages Scanned pages (2) Page 1 · hard to read · not checked yet Page 2 · easy to read · not "
            "checked yet What it answers 1 question: 1 sent. The download link expired on Nov 1, 2026."))
        # Several requests are told apart without their codes; the codes stay in Technical details (AGE-3184).
        two = doc._plain_answers([("R-1", "a1", "produced"), ("R-2", "a2", "produced"), ("R-2", "a3", "produced")])
        self.assertEqual(visible_text(two).strip(), "1 question for one request: 1 sent. "
                                                    "2 questions for another request: 2 sent.")
        self.assertEqual(banned_words(two), [])

    def test_document_with_nothing_to_do(self):
        status, page = self.get("/document?id=" + H2[:12])
        self.assertEqual(status, 200)
        self.assertEqual(banned_words(page), [])
        self.assertNotIn('class="task-primary"', page)
        self.assertEqual(visible_text(page[page.index("<main"):]).strip(), (
            "A refusal from Beta so What this document is, whether its text can be used, and what it answers. Nothing "
            "here is public. Back to documents Whether its text can be used is not known Received Sep 30, 2026. "
            "What it answers It does not answer any of our questions that "
            "we know of."))
        self.assertNotIn("pages not known", page)

    def test_document_with_its_own_text_is_not_called_scanned(self):  # AGE-7913
        path = self.project / "run-outputs" / RUN / "text-state.json"
        put(path, {"schema": "records-text-state-v1", "run_id": RUN, "records": [
            {"sha256": H1, "state": "ocr_unreviewed", "words": "x", "own_text": True}]})
        with closing(sqlite3.connect(self.project / console_export.LEDGER)) as db, db:
            db.execute("UPDATE page_state SET method='legacy-intake:pdf', status='ok', confidence=NULL")
        page = self.get("/document?id=" + H1[:12])[1]
        self.assertIn("Its text is not checked yet Received Aug 31, 2026 · 2 pages.", visible_text(page))
        self.assertIn('href="/ocr-review">Check pages</a>', page)
        self.assertIn("<dt>Text route</dt><dd>Own text — awaiting visual review</dd>", page)
        self.assertNotIn("scanned", visible_text(page[page.index("<main"):]).lower())
        self.assertEqual(banned_words(page), [])

    # Contract: what the file is and how far each step got with this one document can be checked here. Fails if a value
    # is lost, a step that stopped has no reason, a finished one shows an old reason, a path gets onto the page, or a
    # document without these rows reads as an empty file or a finished one.
    def test_the_file_and_each_step_of_this_document(self):
        steps = (("preserve", "done", "old reason"), ("extract", "blocked", "password_required"),
                 ("catalog", "pending", "legacy declaration retained; stage evidence not promoted"),
                 ("detect", "in_progress", None), ("review", "inapplicable", "read /home/user/secret.txt"))
        with closing(sqlite3.connect(self.project / console_export.LEDGER)) as db, db:
            db.execute("INSERT INTO originals VALUES (?, 1234567, 'application/pdf', '2026-09-01T06:30:00Z', 'original', "
                       "'in_scope', NULL, 'preserved', NULL, '{}')", (H1,))
            db.executemany("INSERT INTO stage_state VALUES (?, ?, ?, ?, 'op', '2026-09-01T06:30:00Z', 'r', ?)",
                           [(H1, step, state, H1 if state == "done" else None, reason) for step, state, reason in steps])
        page, other = (self.get("/document?id=" + digest[:12])[1] for digest in (H1, H2))
        self.assertIn("<dl><dt>File type</dt><dd>application/pdf</dd><dt>Size</dt><dd>1,234,567 bytes</dd>"
                      "<dt>First saved (Pacific)</dt><dd>2026-08-31 23:30 PDT</dd></dl>", page)
        self.assertIn("<tbody><tr><td>preserve</td><td>done</td><td></td></tr>"
                      "<tr><td>extract</td><td>blocked</td><td>password_required</td></tr>"
                      "<tr><td>catalog</td><td>pending</td><td>legacy declaration retained; stage evidence not promoted</td></tr>"
                      "<tr><td>detect</td><td>in_progress</td><td>not recorded</td></tr>"
                      "<tr><td>review</td><td>inapplicable</td><td>Unknown</td></tr></tbody>", page)
        self.assertIn("<dl><dt>File type</dt><dd>Unknown</dd><dt>Size</dt><dd>Unknown</dd>"
                      "<dt>First saved (Pacific)</dt><dd>Unknown</dd></dl>\n<h2>Steps</h2><p>No steps recorded.</p>", other)
        for shown in (page, other):
            self.assertEqual(banned_words(shown), [])
            self.assertNotIn("Size", visible_text(shown))

    def test_heading_names_the_office_as_the_documents_list_does(self):
        # AGE-3184 census 12-16: "A document from Arroyogrande" (the key read as words) under a Documents list that
        # said "Arroyo Grande Police Department". Contract: the fact sheets' name when there is one; the key as words
        # when the sheets name another office only, or cannot be read (the page still opens).
        names = "campaign_tool.records.console_page_facts.agency_names"
        with mock.patch(names, return_value={"alpha-pd": "Alpha Police Department", "beta-so": "Beta Sheriff"}):
            first, second = self.get("/document?id=" + H1[:12])[1], self.get("/document?id=" + H2[:12])[1]
        self.assertIn("<h1>Records from Alpha Police Department</h1>", first)
        self.assertIn("<h1>A refusal from Beta Sheriff</h1>", second)
        self.assertEqual(banned_words(first), [])
        with mock.patch(names, return_value={"beta-so": "Beta Sheriff"}):
            self.assertIn("<h1>Records from Alpha pd</h1>", self.get("/document?id=" + H1[:12])[1])
        with mock.patch(names, side_effect=OSError("unreadable")):
            status, page = self.get("/document?id=" + H1[:12])
        self.assertEqual(status, 200)
        self.assertIn("<h1>Records from Alpha pd</h1>", page)

    def test_heading_resolves_an_alias_as_the_documents_list_does(self):
        # RETURN #2514: an aliases entry maps the document's old key to the office the fact sheets name; the list
        # groups under that office's name, so the opened document must say the same name, not the old key as words.
        (self.project / "agency-aliases.tsv").write_text("agency_key\talias\nalpha-police\talpha-pd\n")
        with mock.patch("campaign_tool.records.console_page_facts.agency_names",
                        return_value={"alpha-police": "Alpha Police Department"}):
            listed = self.get("/documents")[1]
            status, page = self.get("/document?id=" + H1[:12])
        self.assertEqual(status, 200)
        self.assertIn("Alpha Police Department", visible_text(listed))
        self.assertIn("<h1>Records from Alpha Police Department</h1>", page)
        self.assertNotIn("Alpha pd", visible_text(page[page.index("<main"):page.index('<details class="tech"')]))
        # Variants: an unaliased neighbour keeps its own name; an alias whose office the sheets do not name reads the
        # office key as words, as the list does, never the old key.
        with mock.patch("campaign_tool.records.console_page_facts.agency_names",
                        return_value={"beta-so": "Beta Sheriff"}):
            listed, other, unnamed = (self.get(p)[1] for p in ("/documents", "/document?id=" + H2[:12],
                                                                "/document?id=" + H1[:12]))
        self.assertIn("<h1>A refusal from Beta Sheriff</h1>", other)
        self.assertIn("<h1>Records from Alpha police</h1>", unnamed)
        self.assertIn("Alpha police", visible_text(listed))
        self.assertNotIn("Alpha pd", visible_text(listed))


    # Fails if a findings source that could not be read looks like "no findings", or a finding's state shows as a code.
    def test_findings_and_unreadable_sources_in_words(self):
        meta = {("alpha-pd", "R-1", "x", "records"): None}
        shown = visible_text("".join(doc._plain([], meta, [], "text_reviewed", "Native", [], "", None, None, None, True)))
        self.assertIn("Its text is ready to use", shown)
        self.assertIn("Which of our questions it answers could not be read.", shown)
        self.assertIn("Its download link could not be read.", shown)
        self.assertIn("Findings that cite it Findings could not be read.", shown)
        rows = [("alpha-pd", "Search oversight", "Unreviewed"), ("alpha-pd", "Retention", "Deferred")]
        shown = visible_text("".join(doc._plain([], meta, [], None, "Unknown", None, "", [], [], rows, True)))
        self.assertIn("Search oversight · not reviewed yet Retention · put off for later", shown)
        self.assertIn("It does not answer any of our questions that we know of.", shown)
        self.assertNotIn("Findings that cite it", visible_text("".join(
            doc._plain([], meta, [], None, "Unknown", None, "", [], [], None, False))))  # no analysis on this console

    # RETURN #2297: a review list cut short in the export, or one that could not be read, is not an empty list. For a
    # scanned document whose pages are not checked yet G is told so and keeps the one button; a native one gets neither.
    def test_cut_short_or_unreadable_review_list_keeps_the_check_button(self):
        meta = {("alpha-pd", "R-1", "x", "records"): None}
        button = '<a class="task-primary" href="/ocr-review">Check scanned pages</a>'
        for ocr, note, sentence in (
                ([], doc.TRUNCATED, "Only some scanned pages are listed here, so there may be more to check."),
                ([(1, "80 or above", "Confirmed")], doc.TRUNCATED,
                 "Only some scanned pages are listed here, so there may be more to check."),
                (None, doc.UNREADABLE, "We could not read which scanned pages still need checking.")):
            with self.subTest(ocr=ocr, note=note):
                body = "".join(doc._plain([], meta, [], "ocr_unreviewed", TEXT_ROUTE, ocr, note, [], [], None, False))
                shown = visible_text(body)
                self.assertIn("Its scanned text is not checked yet", shown)
                self.assertIn(sentence, shown)
                self.assertEqual(body.count(button), 1)
                self.assertEqual(banned_words(body), [])
        native = "".join(doc._plain([], meta, [], "text_reviewed", "Native", [], doc.TRUNCATED, [], [], None, False))
        self.assertNotIn("task-primary", native)
        self.assertNotIn("scanned pages", visible_text(native))
        # Served: the review list cannot be read, so the page says so, keeps the button and the technical note.
        with mock.patch.object(console_journal.JournalSource, "ocr_pages", side_effect=console_ocr.OcrPagesError("unreadable")):
            status, page = self.get("/document?id=" + H1[:12])
        self.assertEqual(status, 200)
        self.assertIn("We could not read which scanned pages still need checking.", visible_text(page))
        self.assertEqual(re.findall(r'class="task-primary" href="([^"]+)"', page), ["/ocr-review"])
        self.assertIn(doc.UNREADABLE, page.split('<details class="tech">', 1)[1])
        self.assertEqual(banned_words(page), [])

    # RETURN #2297 (repeat): with no page list for a scanned document, because the page ledger cannot be read or has no
    # row for it, the page must not read as "nothing to check"; it says so and keeps the button. A document that is not
    # scanned gets no button either way. The pages that the copy's own review list names are shown all the same.
    def test_scanned_document_without_its_page_list_keeps_the_check_button(self):
        busy = mock.patch.object(doc, "snapshot_ro", side_effect=doc.LedgerBusy("busy"))
        with busy:
            self.assertIn("Scanned pages (2)", self.get("/document?id=" + H1[:12])[1])
        with closing(sqlite3.connect(self.project / console_export.LEDGER)) as db, db:
            db.execute("DELETE FROM page_state")
        for name, ledger in (("no rows", nullcontext()), ("busy", busy)):
            with self.subTest(name), ledger:
                status, page = self.get("/document?id=" + H1[:12])
                self.assertEqual(status, 200)
                shown = visible_text(page[page.index("<main"):])
                self.assertIn("Its scanned text is not checked yet", shown)
                self.assertIn("We could not read which scanned pages still need checking.", shown)
                self.assertEqual(re.findall(r'class="task-primary" href="([^"]+)"', page), ["/ocr-review"])
                self.assertIn(doc.UNREADABLE, page.split('<details class="tech">', 1)[1])
                self.assertEqual(banned_words(page), [])
                status, other = self.get("/document?id=" + H2[:12])
                self.assertEqual(status, 200)
                self.assertNotIn('class="task-primary"', other)
                self.assertNotIn("scanned pages", visible_text(other[other.index("<main"):]))
                self.assertNotIn(doc.UNREADABLE, other)
                live = {"project": self.project, "source": mock.Mock(snapshot=False)}  # the project folder says it too
                self.assertEqual(doc._ocr(live, H1, doc._ledger(self.project, H1, doc.PAGES), "ocr_unreviewed"), (None, doc.UNREADABLE))


TEXT_ROUTE = doc.TEXT_ROUTES["ocr_unreviewed"]


if __name__ == "__main__":
    unittest.main()
