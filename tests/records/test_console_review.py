"""Synthetic HTTP acceptance for the single-draft editor and existing decisions."""
import hashlib
import json
from datetime import datetime, timezone
import re
from html import unescape
from unittest import mock
from types import SimpleNamespace
from campaign_tool.records import console_review as review
from campaign_tool import approval
from tests.approval_signing import Signer

from campaign_tool.records import admin_panel as ap, approval_queue as aq, console_journal, console_snapshot, mail_preview, mail_send as ms, mail_drafts as md, draft_templates
from tests.records.test_admin_panel import ServerCase, RUN, journal
from tests.records.test_console_copy import banned_words, visible_text


class ReviewTests(ServerCase):
    def draft(self, n=1, body="\nTo: inside\nSubject: body only\n[EDIT ME] <b>&\n</textarea><script>x</script>"):
        return aq.add_draft(self.project, item_id=f"{n:064x}", kind="reply-extension", agency_id="alpha-pd",
                            request_id="req-1", body=body, evidence={"why": "<why>&", "limits": ["<limit>"]},
                            source_run_id=RUN)

    def get(self, path=None):
        return self.http.send("GET", path or "/review?id=" + self.draft_row["id"])

    def post(self, action, **fields):
        if action == "approve":
            row = self.row()
            fields = {"body": row["body"], "expected_revision": str(row["revision"]), **fields}
        return self.http.post("/approvals/" + action, {"csrf_token": self.tok, "id": self.draft_row["id"],
                                                       "return": "review", **fields})

    def test_full_body_headers_payload_warnings_and_read_only_get(self):
        with mock.patch.object(mail_preview.mail_drafts, "_thread_for", return_value=(
                {"reply_to": "clerk@example.test", "subject": "Synthetic subject"}, "ok")):
            self.server = self.start()  # its export holds this header
        before = self.server.kept()
        status, headers, page = self.get()
        self.assertEqual(status, 200)
        self.assertEqual(headers["cache-control"], "no-store")
        body = re.search(r'<textarea id="body"[^>]*>\n(.*?)</textarea>', page, re.S)[1]
        self.assertEqual(unescape(body), self.row()["body"])
        payload = re.search(r'<pre id="approval-payload">(.*?)</pre>', page, re.S)[1]
        self.assertEqual(unescape(payload).encode(), aq.approval_payload(self.project, self.draft_row["id"]))
        for text in ("clerk@example.test", "<dt>From</dt><dd>Your Drafts mailbox", "Synthetic subject", "<dd>It answers their last email</dd>",
                     "Attachments</dt><dd>None", "[EDIT ME] placeholder left", "Lines 2, 3:",
                     "&lt;why&gt;&amp;", "&lt;limit&gt;", "Not changed since it was written.", 'href="/?view=all">Back'):
            self.assertIn(text, page)
        self.assertNotIn("<script>", page)
        self.assertEqual(page.count('name="return" value="review"'), 2)
        self.assertEqual(self.server.kept(), before)

    def test_the_reason_and_limits_are_said_once(self):
        # AGE-3184 (G 12-12: cut text that does not help G act). "Who it goes to and what it is based on" gives the
        # draft's reason and limits; the "Why this draft" box below said them again, or, with none, only "Waiting for
        # your decision." (the status line says that). Believable bugs: hiding the box when that copy differs or is
        # missing (the current reason would vanish), or leaving a "Why: Not given" row.
        page = self.get()[2]
        self.assertNotIn("<h2>Why this draft</h2>", page)
        self.assertEqual(visible_text(page).count("<why>&"), 1)
        self.assertEqual(visible_text(page).count("<limit>"), 1)
        current = mail_preview.review_context(self.project, self.row())
        for label, copy in (("older", dict(current, why="An older reason")),
                            ("older limits", dict(current, limits=["An older limit"]))):
            with self.subTest(copy=label), mock.patch.object(console_snapshot.SnapshotSource, "review_context",
                                                             return_value=copy):
                shown = self.get()[2]
                self.assertIn("<h2>Why this draft</h2><p>&lt;why&gt;&amp;</p>\n<p>&lt;limit&gt;</p>", shown)
        self.draft_row = aq.add_draft(self.project, item_id="%064x" % 7, kind="reply-extension", agency_id="alpha-pd",
                                      request_id="req-1", body="Please extend.\n", evidence={"source": "test"},
                                      source_run_id=RUN)
        bare = self.get()[2]
        self.assertIn("Please extend.", bare)
        for gone in ("Why this draft", "Waiting for your decision", "<dt>Why</dt>", "Not given</dd>\n</dl>"):
            self.assertNotIn(gone, bare)
        self.assertIn('<p role="status">Waiting for you.</p>', bare)

    def test_recipient_subject_and_address_note_are_said_once(self):
        # AGE-3184 (G 12-12, fewest words): "Who it goes to" already names the recipient and subject, so the envelope
        # below it does not repeat them, and the raw address note sits in one Technical details box, not two. The
        # believable bug: dropping them when the live header differs from the update's (an address found since),
        # which would hide where the letter really goes. A differing value stays shown in both places.
        page = self.get()[2]
        for text, times in (("<dt>To</dt>", 1), ("<dt>Subject</dt>", 1), ("<dt>Address note</dt>", 1),
                            ("<dt>From</dt>", 1), ("<dt>Sender note</dt>", 1), ("<dt>Email address</dt>", 1)):
            self.assertEqual(page.count(text), times, text)
        old = mail_preview.review_context(self.project, self.row())  # before the address was found
        with mock.patch.object(mail_preview.mail_drafts, "_thread_for", return_value=(
                {"reply_to": "clerk@example.test", "subject": "Synthetic subject"}, "ok")):
            old["preview"] = mail_preview.preview(self.project, self.row())
        with mock.patch.object(console_snapshot.SnapshotSource, "review_context", return_value=old):
            live = self.get()[2]
        for text in ("<dt>To</dt><dd>Not known yet</dd>", "<dt>To</dt><dd>clerk@example.test</dd>",
                     "<dt>Subject</dt><dd>Re: Synthetic subject</dd>"):
            self.assertIn(text, live)
        self.assertEqual(live.count("<dt>Subject</dt>"), 2)
        self.assertEqual(live.count("<dt>Address note</dt>"), 2)

    def test_a_letters_heading_names_the_office_and_the_subject_is_said_once(self):
        # AGE-3184 census 12-16: a letter's page was headed by its email subject ("Re: California Public Records Act
        # request - ..."), which the Subject line under the letter says again word for word. The heading says what the
        # page is: a letter, or a follow-up, to the office. The subject stays, once, on its Subject line. Believable
        # bugs: the subject vanishing with the heading, or a follow-up losing its "Follow-up" word.
        envelope = {"envelope": {"to": "clerk@example.test", "subject": "Synthetic subject"}}
        for evidence, heading in ((envelope, "Letter to "),
                                  (dict(envelope, followup_kind="reminder-no-response"), "Follow-up to ")):
            with self.subTest(heading=heading):
                self.draft_row = aq.add_draft(self.project, item_id="%064x" % (len(heading) + 40),
                                              kind=aq.CORRESPONDENCE, agency_id="alpha-pd", request_id="req-1",
                                              body="Please send the records.\n", evidence=evidence, source_run_id=RUN)
                checked = {"to": "clerk@example.test", "subject": "Synthetic subject",
                           "recipient_basis": {"source_type": "agency page"}}
                with mock.patch.object(mail_preview.mail_drafts, "correspondence_envelope",
                                       return_value=(checked, None, "ok")):
                    status, _, page = self.get()
                self.assertEqual(status, 200)
                h1 = unescape(re.search(r"<h1>(.*?)</h1>", page, re.S)[1])
                self.assertEqual(h1, heading + "Alpha pd")  # the office, by name or in words, never its key
                self.assertIn("<br>Subject: Synthetic subject</p>", page)
                shown = page.split("<summary>Review notes and other actions</summary>", 1)[0]  # the open part
                self.assertEqual(visible_text(shown).count("Synthetic subject"), 1)
                if heading == "Follow-up to ":  # the line saying what the letter does names the office the same way
                    self.assertIn("<p>This letter reminds Alpha pd to answer our request.", page)
                self.assertEqual(banned_words(page), [])

    def test_a_reply_page_heading_uses_the_plain_kind_name(self):
        # AGE-3184 census 12-16: a held reply was headed "Reply extension for County Sheriff" (its kind code read as
        # words) while Home and Drafts call it "Reply to an extension". Each kind with a plain name reads it; a kind
        # with none (the review copies) still reads as words, never as its code. Believable bug: the kind lost from the
        # heading. A letter (correspondence-draft) has its own "Letter to" heading, tested above.
        from campaign_tool.records.console_home import PLAIN_KINDS
        from campaign_tool.records import console_layout
        kinds = [k for k in draft_templates.KINDS if k != aq.CORRESPONDENCE]
        self.assertIn("reply-extension", kinds)
        for n, kind in enumerate(kinds):
            words = PLAIN_KINDS.get(kind) or console_layout.words(kind)
            with self.subTest(kind=kind):
                self.draft_row = aq.add_draft(self.project, item_id="%064x" % (n + 70), kind=kind, agency_id="alpha-pd",
                                              request_id="req-1", body="Please send the records.\n", evidence={},
                                              source_run_id=RUN)
                status, _, page = self.get()
                self.assertEqual(status, 200)
                h1 = unescape(re.search(r"<h1>(.*?)</h1>", page, re.S).group(1))
                self.assertTrue(h1.startswith(words + " for "), h1)
                self.assertNotIn(kind, h1)
                self.assertNotIn("Reply extension", page)

    def test_editor_shortcut_lands_before_warnings_in_the_existing_form(self):
        # A fragment pointing below the warnings or at a duplicate form could hide
        # the draft's risks or detach the body from the revision being approved.
        page = self.get()[2]
        markers = ('role="status"', 'href="#draft-editor">Edit draft</a>',
                   '<form method="post" action="/approvals/edit">',
                   'id="draft-editor" tabindex="-1"', '<h3>Warnings</h3>',
                   'id="draft-editor-help"', '<textarea id="body" name="body" rows="12"',
                   '>Save edit</button>', 'formaction="/approvals/approve"')
        for marker in markers:
            self.assertIn(marker, page)
        positions = [page.index(marker) for marker in markers]
        self.assertEqual(positions, sorted(positions))
        # AGE-3184: Edit sits on the letter, once. With no office history to show beside the letter, the one Edit
        # link stays below it (never zero, never two).
        self.assertEqual(page.count('href="#draft-editor"'), 1)
        with mock.patch.object(console_snapshot.SnapshotSource, "ask_history", return_value=None):
            bare = self.get()[2]
        self.assertNotIn('class="ask-pair"', bare)
        self.assertIn("Agency history is missing", bare)
        self.assertEqual(bare.count('href="#draft-editor"'), 1)
        shared_form = page[positions[2]:].split('</form>', 1)[0]
        self.assertIn('name="expected_revision"', shared_form)
        self.assertIn('name="csrf_token"', shared_form)
        self.assertIn('aria-describedby="draft-editor-help"', shared_form)
        self.assertIn('formaction="/approvals/approve"', shared_form)

    def test_bad_unknown_duplicate_ids_and_unreadable_queue(self):
        before = self.server.kept()
        for path, expected in (("/review", 400), ("/review?id=../x", 400),
                               ("/review?id=" + "f" * 64, 404),
                               ("/review?id=" + self.draft_row["id"] + "&id=" + self.draft_row["id"], 400)):
            self.assertEqual(self.get(path)[0], expected)
        with mock.patch.object(console_journal.JournalSource, "queue_rows", side_effect=aq.ApprovalQueueError("queue_io")):
            self.assertEqual(self.get()[0], 503)
            status, _, page = self.post("reject", reason="Typed words")
            self.assertEqual((status, "Typed words" in page), (503, False))
        self.assertEqual(self.server.kept(), before)

    def test_save_history_hashes_diff_and_stale_signature(self):
        ident, new_body = self.draft_row["id"], "Edited <b>&\ncomplete body"
        old_signature = self.signer.sign(aq.approval_payload(self.project, ident))
        revision = self.form_revision(path="/review?id=" + ident)
        status, headers, _ = self.post("edit", body=new_body, expected_revision=revision)
        self.assertEqual((status, headers["location"]), (303, "/review?id=" + ident))
        self.assertEqual(self.server.saved(), [("edit", ident, 0, "operator-1", new_body)])
        self.assertEqual(self.server.apply(), ["APPLIED"])
        page = self.get()[2]
        digest = hashlib.sha256(new_body.encode()).hexdigest()
        for text in ("Waiting for you.", "Changed once. Last change by Operator 1 on ", "Change 1: ", "--- original", "+Edited &lt;b&gt;&amp;", digest):
            self.assertIn(text, page)
        self.assertEqual(self.post("approve", signature=old_signature)[0], 303)  # the engine checks it, not the console
        self.assertEqual(self.server.saved()[1:], [("approve", ident, 1, "operator-1", old_signature)])
        self.assertEqual(self.server.apply(), ["ALREADY", "SIGNATURE_REFUSED"])

    def test_newline_only_history_diff_is_visible_and_escaped(self):
        self.draft_row = self.draft(2, body="<script>&\nSecond\n")
        aq.edit(self.project, self.draft_row["id"], "operator-1", "<script>&\r\nSecond")
        history = aq.history(self.project, self.draft_row["id"])
        self.assertTrue(history["changed"] and history["diff"])
        before = self.server.kept()
        status, _, page = self.get()
        self.assertEqual(self.server.kept(), before)
        self.assertEqual(status, 200)
        shown = unescape(re.search(r"<h2>Changes to this draft</h2>.*?<pre>(.*?)</pre>", page, re.S)[1])
        self.assertEqual(shown.splitlines(), history["diff"])
        for text in ("-&lt;script&gt;&amp;", "+&lt;script&gt;&amp;", "\\ Line ending: CRLF",
                     "\\ No newline at end of file"):
            self.assertIn(text, page)
        self.assertNotIn("<script>&", page)
        self.assertNotIn("\r", page.split("<h2>Changes to this draft</h2>")[1].split("</pre>")[0])
        body = re.search(r'<textarea id="body"[^>]*>\n(.*?)</textarea>', page, re.S)[1]
        self.assertEqual(unescape(body), "<script>&\r\nSecond")
        self.assertEqual(self.row()["body"], "<script>&\r\nSecond")
        # an edit back to the original bytes leaves nothing to show
        aq.edit(self.project, self.draft_row["id"], "operator-1", "<script>&\nSecond\n")
        self.assertEqual(aq.history(self.project, self.draft_row["id"])["diff"], [])
        self.assertNotIn("Line ending", self.get()[2])

    def test_changed_lines_that_look_like_comparison_headers_are_still_changes(self):
        # Only the comparison's first two lines are its headers. A removed "-- sig" line reads "--- sig" and an added
        # "++ sig" line reads "+++ sig"; both are real changes and must never read as "now the same as the original".
        self.draft_row = self.draft(2, body="Hello\n-- sig\n")
        aq.edit(self.project, self.draft_row["id"], "operator-1", "Hello\n++ sig\n")
        self.assertEqual(aq.history(self.project, self.draft_row["id"])["diff"][2:],
                         ["@@ -1,2 +1,2 @@", " Hello", "--- sig", "+++ sig"])
        page = self.get()[2]
        for text in ("<li><strong>Removed:</strong> -- sig</li>", "<li><strong>Added:</strong> ++ sig</li>"):
            self.assertIn(text, page)
        self.assertNotIn("The text is now the same as the original.", page)
        # An edit back to the original bytes: changed twice, nothing left to show, and the page says so.
        aq.edit(self.project, self.draft_row["id"], "operator-1", "Hello\n-- sig\n")
        page = self.get()[2]
        self.assertIn("The text is now the same as the original.", page)
        self.assertNotIn("<strong>Removed:</strong>", page)

    def test_what_changed_waits_in_one_closed_box_under_a_one_line_summary(self):
        # AGE-3184 live census 12-15 06:45 (GET only): one draft's page showed every changed line open, 1,565 words
        # between the editor and the approval. Contract: the "Changed N times. Last change by ..." line stays open;
        # the change times and every removed and added line sit in one closed box whose line counts them; an empty
        # line reads "(an empty line)", never a bare "Added:". Fails if a changed line is open, lost or miscounted,
        # or the box is missing when the text went back to the original.
        self.draft_row = self.draft(2, body="Hello\nold line\n")
        aq.edit(self.project, self.draft_row["id"], "operator-1", "Hello\nnew line\n\nsecond new line\n")
        page = self.get()[2]
        section = page.split("<h2>Changes to this draft</h2>", 1)[1].split("<h2>", 1)[0]
        opened = re.sub(r"<details.*?</details>", "", section, flags=re.S).strip()
        self.assertRegex(opened, r"^<p>Changed once\. Last change by Operator 1 on [^<]*\.</p>$")
        box = re.findall(r'<details class="changes-list"><summary>([^<]*)</summary>(.*?)</details>', section, re.S)
        self.assertEqual([summary for summary, _ in box], ["See what changed: 1 line removed, 3 lines added"])
        self.assertEqual(re.findall(r"<li><strong>(\w+):</strong> ([^<]*)</li>", box[0][1]), [
            ("Removed", "old line"), ("Added", "new line"), ("Added", "(an empty line)"), ("Added", "second new line")])
        self.assertIn("<li>Change 1: ", box[0][1])
        self.assertEqual(banned_words(section), [])
        # Back to the original: the page says so and the change times stay folded.
        aq.edit(self.project, self.draft_row["id"], "operator-1", "Hello\nold line\n")
        section = self.get()[2].split("<h2>Changes to this draft</h2>", 1)[1].split("<h2>", 1)[0]
        self.assertIn("<p>Changed 2 times. ", section)
        self.assertIn("<p>The text is now the same as the original.</p>", section)
        self.assertEqual(re.findall(r'<details class="changes-list"><summary>([^<]*)</summary>', section),
                         ["When it was changed"])
        self.assertNotIn("<strong>Added:</strong>", section)

    def test_a_console_sign_in_reads_as_the_address(self):
        # AGE-3184 live census 12-15: "Last change by records@... via Access" showed the sign-in service's name to G.
        # A change made with a console sign-in reads as the address alone, in the open line and the change list;
        # the stored actor keeps the label (Technical details).
        self.draft_row = self.draft(2, body="Hello\nold line\n")
        aq.edit(self.project, self.draft_row["id"], ap.access_actor("owner@example.invalid"), "Hello\nnew line\n")
        section = self.get()[2].split("<h2>Changes to this draft</h2>", 1)[1].split("<h2>", 1)[0]
        opened = re.sub(r"<details.*?</details>", "", section, flags=re.S)
        self.assertIn("Last change by owner@example.invalid on ", opened)
        self.assertIn(", by owner@example.invalid</li>", section)
        self.assertNotIn("via Access", re.sub(r'<details class="tech">.*?</details>', "", section, flags=re.S))

    def test_a_change_too_long_to_list_never_reads_as_the_whole_change(self):
        # Terra RETURN on #2408: the comparison is cut after 400 lines. Replacing 500 lines with 500 others cuts it
        # inside the removals, so counting the listed lines would say "lines removed" with nothing added. Contract:
        # no counts in the summary, which names it as only the start; an open line outside the box says the list is
        # not whole and points at the full text. Fails if a count or the bare "See what changed:" summary comes back,
        # or the warning sits only inside the closed box.
        self.draft_row = self.draft(2, body="".join("old %d\n" % n for n in range(500)))
        aq.edit(self.project, self.draft_row["id"], "operator-1", "".join("new %d\n" % n for n in range(500)))
        history = aq.history(self.project, self.draft_row["id"])
        self.assertTrue(history["diff_truncated"])
        self.assertFalse(any(line.startswith("+new") for line in history["diff"]))  # the start holds no addition
        section = self.get()[2].split("<h2>Changes to this draft</h2>", 1)[1].split("<h2>", 1)[0]
        opened = re.sub(r"<details.*?</details>", "", section, flags=re.S)
        self.assertIn('<p role="status">This change is too long to list in full. The Draft text box above shows the '
                      'whole letter. Read it before you approve.</p>', opened)
        self.assertEqual(re.findall(r'<details class="changes-list"><summary>([^<]*)</summary>', section),
                         ["See the start of what changed"])
        self.assertNotRegex(section, r"\d+ lines? (removed|added)")
        self.assertIn("<li><strong>Removed:</strong> old 0</li>", section)
        self.assertIn("<p>Only the first 400 lines of the comparison are listed.</p>", section)
        self.assertEqual(banned_words(section), [])
        # A short change keeps its counted summary and no warning.
        aq.edit(self.project, self.draft_row["id"], "operator-1", "".join("old %d\n" % n for n in range(499)) + "x\n")
        section = self.get()[2].split("<h2>Changes to this draft</h2>", 1)[1].split("<h2>", 1)[0]
        self.assertIn("<summary>See what changed: 1 line removed, 1 line added</summary>", section)
        self.assertNotIn("too long to list", section)

    def test_review_controls_and_changes_read_in_plain_words(self):
        # AGE-3184 copy check (G 12-12): what this page itself says around one draft - the draft count and links,
        # the envelope, the changes, why, the signing box and the turn-down form - has no internal term, code or
        # hash outside its closed boxes. The believable bug: a version number, fingerprint, "queue" link or a raw
        # address note such as "placement will be unthreaded" back in the words G reads. The exact text to sign,
        # the fingerprints and the line-by-line comparison stay whole in their closed boxes.
        aq.edit(self.project, self.draft_row["id"], "deflock-owner-agent", "Edited <b>&\ncomplete body")
        other = self.draft(2)
        status, _, page = self.get()
        self.assertEqual(status, 200)
        own = page.split('<nav aria-label="Draft navigation">', 1)[1]
        # The email's own subject is shown exactly as it will be sent (here it names the request), so it is not ours
        # to reword.
        own = re.sub(r"<dt>Subject</dt><dd>.*?</dd>", "", own)
        self.assertEqual(banned_words(own), [])
        for text in (" of 2</p>", ">Skip for now</a>", ">Next draft</a>", '<a href="/?view=all">All drafts</a>',
                     "<dt>From</dt><dd>Your Drafts mailbox&#x27;s address</dd>",
                     "Changed once. Last change by Deflock owner agent on ",
                     "<li><strong>Added:</strong> Edited &lt;b&gt;&amp;</li>",
                     '<details class="tech"><summary>Text to sign</summary><pre id="approval-payload">',
                     '<label for="signature">Your signature over the words in "Text to sign"</label>',
                     '<label for="reason">Why not? (required)</label>', ">Turn down</button>"):
            self.assertIn(text, own)
        # Kept for checking, inside the closed boxes only.
        payload = re.search(r'<pre id="approval-payload">(.*?)</pre>', page, re.S)[1]
        self.assertEqual(unescape(payload).encode(), aq.approval_payload(self.project, self.draft_row["id"]))
        digest = hashlib.sha256("Edited <b>&\ncomplete body".encode()).hexdigest()
        for kept in (digest, "--- original", "deflock-owner-agent", "Address note"):
            self.assertIn(kept, page)
            self.assertNotIn(kept, visible_text(own))
        self.assertIn(other["id"], page)  # the next draft's link still names it exactly

    def test_reject_with_reason_and_cancelled_edit(self):
        ident, before = self.draft_row["id"], self.server.kept()
        self.get()  # opening the page then Back/cancelling submits nothing
        self.get("/")
        self.assertEqual(self.post("reject", reason=" ")[0], 400)
        self.assertEqual(self.server.kept(), before)
        status, headers, _ = self.post("reject", reason="Not needed <reason>&")
        self.assertEqual((status, headers["location"]), (303, "/review?id=" + ident))
        self.assertEqual(self.server.saved(), [("reject", ident, 0, "operator-1", "Not needed <reason>&")])
        self.assertEqual(self.server.apply(), ["APPLIED"])
        before = self.server.kept()
        page = self.get()[2]
        self.assertIn("Turned down: Not needed &lt;reason&gt;&amp;", page)
        self.assertNotIn("<form", page)
        self.assertIn(" readonly", page)
        self.assertEqual(self.post("reject", reason="late")[0], 409)
        self.assertEqual(self.server.kept(), before)

    def test_attachment_names_and_unthreaded_unknown_headers(self):
        row = aq.add_draft(self.project, item_id="a" * 64, kind="reply-extension", agency_id="alpha-pd",
                           request_id="req-2", body="Clean body", evidence={"clock_kind": "DATED", "clock_date": "2026-11-06",
                           "attachments": [{"name": "<report>.pdf"}]}, source_run_id=RUN)
        page = self.get("/review?id=" + row["id"])[2]
        for text in ("&lt;report&gt;.pdf", "<dd>Not known yet</dd>", "<dd>It starts a new email conversation</dd>", "DATED 2026-11-06"):
            self.assertIn(text, page)
        self.assertNotIn("<h2>Warnings</h2>", page)


    def write_mail_rows(self, filename, schema, rows):
        base = {"schema": schema, "queue_id": self.draft_row["id"], "revision": self.row()["revision"],
                "at": "2026-11-06T20:00:00Z"}
        (self.project / "approvals" / filename).write_text("".join(
            json.dumps({**base, **row}) + "\n" for row in rows))

    # The fallback must not generate a compose link or show unapproved edits as signed text.
    def test_send_yourself_offers_exact_approved_text_only_when_nothing_else_can_deliver(self):
        def block(page):
            match = re.search(r'<section class="draft" id="send-yourself">.*?</section>', page, re.S)
            return match[0] if match else None

        self.assertIsNone(block(self.get()[2]))  # pending: approve first
        self.approve_in_queue()
        page = self.get()[2]
        html = block(page)
        assert html is not None
        self.assertIn('href="#approved-message"', html)
        self.assertNotIn('mailto:', html)
        body = re.search(r'<textarea id="approved-message" rows="12" readonly>\n(.*?)</textarea>', page, re.S)
        assert body is not None
        self.assertEqual(unescape(body[1]), self.row()["body"])
        self.assertNotIn("Nothing is sent from this console.", html)  # AGE-8477: no longer true once the button is on
        self.assertNotIn("<script", html)
        self.write_mail_rows(md.JOURNAL, md.SCHEMA, [{"state": "placed"}])
        self.assertIsNone(block(self.get()[2]))  # already in Drafts: send that copy, never a second one
        (self.project / "approvals" / md.JOURNAL).unlink()
        self.write_mail_rows(ms.RESULTS, ms.SCHEMA, [{"state": "sent", "message_id": "<m@example.test>"}])
        self.assertIsNone(block(self.get()[2]))  # delivered: nothing to send

    def test_button_says_the_letter_is_not_sent(self):
        self.assertIn(">Approve. It is not sent. Sending is not set up on this console.</button>", self.get()[2])

    def test_next_step_records_only(self):
        for n, kind in enumerate(sorted(draft_templates.NEXT_STEP_KINDS), 50):
            self.draft_row = aq.add_draft(self.project, item_id=f"{n:064x}", kind=kind, agency_id="alpha-pd",
                                          request_id="req-1", body="Synthetic next step", evidence={}, source_run_id=RUN)
            self.assertIn("Approve. Nothing is posted or sent.", self.get()[2])
            self.approve_in_queue()
            self.assertIn("Approved. Nothing is posted or sent.", self.get()[2])
            self.assertNotIn('href="/send?', self.get()[2])

    def test_approved_placement_and_send_results_are_revision_specific(self):
        self.write_mail_rows(md.JOURNAL, md.SCHEMA, [{"state": "placed", "message_id": "<early@example.test>"}])
        self.assertNotIn("mid:", self.get()[2])  # not approved: no link to a copy of it
        self.approve_in_queue()
        self.write_mail_rows(md.JOURNAL, md.SCHEMA, [{"state": "failed", "code": "mailbox_unavailable"}])
        page = self.get()[2]
        self.assertIn("Approved, not sent. It is not in your Drafts folder yet (mailbox unavailable).", page)
        # AGE-3184: no placement code or internal word in the status line (the letter's own subject may name
        # its request; that is the letter, not our words).
        self.assertEqual(banned_words(re.search(r'<p role="status">.*?</p>', page).group(0)), [])
        self.assertNotIn("mailbox_unavailable", visible_text(page))
        self.write_mail_rows(md.JOURNAL, md.SCHEMA, [{"state": "placed", "revision": self.row()["revision"] - 1}])
        page = self.get()[2]
        self.assertIn("Approved, not sent. We have not seen a copy in your Drafts folder yet.", page)
        self.assertIn('href="#draft-editor">Revise draft</a>', page)
        self.assertIn('<textarea id="body" name="body" rows="12" required', page)
        # The one way to that copy is its link. No copy, an older one, a failed one or one without an id: no link at all.
        copy = {"state": "placed", "message_id": "<copy 1@example.test>"}
        for row in ({**copy, "revision": self.row()["revision"] - 1}, {**copy, "state": "failed", "code": "x"}, {"state": "placed"}):
            self.write_mail_rows(md.JOURNAL, md.SCHEMA, [row])
            status, _, page = self.get()
            self.assertEqual((status, "mid:" in page), (200, False), row)
        for state in ("placed", "found_existing"):
            self.write_mail_rows(md.JOURNAL, md.SCHEMA, [{**copy, "state": state}])
            page = self.get()[2]
            self.assertIn('<details class="tech"><summary>Technical details</summary><p><a href="mid:copy%201@example.test">'
                          'Open this copy in your mail</a></p></details>', page)
            self.assertEqual(page.count("mid:"), 1)
        for state in ("placed", "found_existing"):
            self.write_mail_rows(md.JOURNAL, md.SCHEMA, [{**copy, "state": state}])
            # AGE-3184 census 12-16: the copy's place is said, and the reason once, never "Sending is off: Sending ...".
            page = self.get()[2]
            self.assertIn("Approved, not sent. A copy went to your Drafts folder. Sending is not set up on this console.", page)
            self.assertNotIn("Sending is off", visible_text(page))
        for state in ("attempt", "unknown"):
            self.write_mail_rows(ms.RESULTS, ms.SCHEMA, [{"state": state}])
            page = self.get()[2]
            self.assertIn("We cannot tell if it went out. Do not send it again or change it until someone checks what "
                          "happened.", page)
            # Our sends leave no copy in Sent mail, so the page never sends G there to settle it.
            self.assertNotIn("Sent mail", visible_text(page))
            self.assertNotIn('href="/send?', page)
            self.assertEqual(banned_words(re.search(r'<p role="status">.*?</p>', page).group(0)), [])
        self.write_mail_rows(ms.RESULTS, ms.SCHEMA, [{"state": "unknown"}, {"state": "sent",
                             "message_id": "<synthetic-message@example.test>"}])
        page = self.get()[2]
        self.assertIn("Approved and sent on Nov 6, 2026, 12:00 PM.", page)
        self.assertNotIn("mid:", page)  # sent: the copy is no draft to open any more
        self.assertNotIn("synthetic-message", page)  # AGE-3184: the mail program's message id stays in the sent record
        self.assertNotIn("We cannot tell if it went out", page)
        self.write_mail_rows(ms.RESULTS, ms.SCHEMA, [{"state": "sent", "revision": self.row()["revision"] - 1}])
        self.assertNotIn("Approved and sent", self.get()[2])
        (self.project / "approvals" / ms.RESULTS).write_text("broken journal\n")
        self.assertEqual(self.get()[0], 503)

    def test_real_revisionless_send_refusals_allow_approval_recovery(self):
        self.draft_row = self.draft(90, body="Synthetic clean reply")
        # The row as the console's old way of sending logged it: a refusal before it had read the letter.
        refused = {"schema": ms.SCHEMA, "at": "2026-11-06T20:00:00Z", "queue_id": self.draft_row["id"],
                   "actor": "operator-1", "state": "refused", "code": "send_disabled"}
        sends = self.project / "approvals" / ms.RESULTS
        sends.write_text(json.dumps(refused) + "\n")
        self.assertEqual(ms.results(self.project, strict=True), [refused])
        self.approve_in_queue()
        before = self.server.kept()
        status, _, page = self.get()
        self.assertEqual(self.server.kept(), before)
        self.assertEqual(status, 200)
        self.assertIn("Revise; clears approval", page)
        self.queue.touch()  # the next export is made, and checks the approval, while the trust file is away
        with mock.patch.object(approval, "_require_root", side_effect=approval.TrustUnavailable("missing")):
            before = self.server.kept()
            status, _, page = self.get()
            self.assertEqual(self.server.kept(), before)
        self.assertEqual(status, 200)
        self.assertIn("We cannot check this approval right now", page)
        self.assertIn('action="/approvals/edit"', page)
        self.assertNotIn('formaction="/approvals/approve"', page)
        self.assertNotIn('action="/approvals/reject"', page)
        # A later pre-delivery refusal must not clear a known attempt.
        attempt = {**refused, "revision": self.row()["revision"], "state": "attempt", "code": None}
        sends.write_text("".join(json.dumps(r) + "\n" for r in (refused, attempt, refused)))
        status, _, page = self.get()
        self.assertEqual(status, 200)
        self.assertIn("We cannot tell if it went out", page)
        self.assertNotIn('action="/approvals/edit"', page)
        self.assertNotIn('href="/send?', page)

    def test_review_get_and_approval_never_send_or_place(self):
        signature = self.signer.sign(aq.approval_payload(self.project, self.draft_row["id"]))
        with mock.patch("smtplib.SMTP") as send, mock.patch.object(md, "place") as place:
            self.assertEqual(self.get()[0], 200)
            self.assertEqual(self.post("approve", signature=signature)[0], 303)
            self.assertEqual(self.server.saved(), [("approve", self.draft_row["id"], 0, "operator-1", signature)])
            self.assertEqual(self.server.apply(), ["APPLIED"])
            self.assertEqual(self.get()[0], 200)
        send.assert_not_called()
        place.assert_not_called()

    def test_untrusted_recorded_approval_is_not_new_pending(self):
        self.approve_in_queue()
        before = journal(self.project)
        new = Signer("replacement@example.invalid")
        self.addCleanup(new.close)
        with new.trust():
            kept = self.server.kept()
            page = self.get()[2]
            for text in ("An approval is on record, but it cannot be checked now", "the key that signed it may no longer be trusted here", "If the same key is trusted again",
                         "wait for the next records update", "current key", 'action="/approvals/edit"'):
                self.assertIn(text, page)
            for control in ('id="approval-payload"', 'formaction="/approvals/approve"', 'action="/approvals/reject"'):
                self.assertNotIn(control, page)
            for action, fields in (("approve", {"signature": new.sign(aq.approval_payload(self.project, self.draft_row["id"]))}),
                                   ("reject", {"reason": "second decision"})):
                self.assertEqual(self.post(action, **fields)[0], 409)  # and the writer refuses it as well
                with self.assertRaises(aq.ApprovalQueueError) as caught:
                    if action == "approve":
                        aq.approve(self.project, self.draft_row["id"], {"kind": "ssh", **fields})
                    else:
                        aq.reject(self.project, self.draft_row["id"], "operator", fields["reason"])
                self.assertEqual(caught.exception.code, "approval_unverified")
                self.assertEqual((self.server.kept(), journal(self.project)), (kept, before))

    def test_unavailable_approval_is_not_revoked_and_can_restore(self):
        self.approve_in_queue()
        with mock.patch.object(approval, "_require_root", side_effect=approval.TrustUnavailable("missing")):
            before = self.server.kept()
            page = self.get()[2]
            self.assertIn("We cannot check this approval right now. It has not been turned down.", page)
            self.assertNotIn("the key that signed it may no longer be trusted", page)
            self.assertNotIn('id="approval-payload"', page)
            self.assertNotIn('action="/approvals/reject"', page)
            self.assertEqual(self.server.kept(), before)
        self.queue.touch()  # the trust file is back at the next export
        self.assertIn("The signature was checked.", self.get()[2])

    def test_snapshot_age_is_point_in_time_not_current_trust(self):
        # AGE-3184: the age reads in words (Pacific time and how long ago); an unreadable or future time says the
        # age is not known, never a guessed age.
        now = datetime(2026, 11, 16, 12, tzinfo=timezone.utc)
        unknown = "When these records were last updated is not known"
        cases = (("2026-11-13T10:59:00Z", "as of Nov 13, 2:59 AM (3 days ago)"),
                 ("2026-11-16T11:59:00Z", "as of Nov 16, 3:59 AM (less than an hour ago)"),
                 ("2026-11-17T00:00:00Z", unknown), ("<bad>&", unknown),
                 (None, unknown), ("2026-11-16", unknown))
        with mock.patch.object(review, "datetime", wraps=datetime) as clock:
            clock.now.return_value = now
            for stamp, expected in cases:
                page = review.export_note(SimpleNamespace(exported_at=stamp))
                self.assertIn(expected, page)
                self.assertIn("It does not show whether this draft was approved or sent since.", page)
                self.assertIn("A signature checked then may no longer be trusted now.", page)
                self.assertNotIn("<bad>", page)
                self.assertEqual(banned_words(page), [])
            self.assertEqual(clock.now.call_count, len(cases))
        self.assertIn("This page shows the records as of ", self.get()[2])

    def test_sent_or_unresolved_any_revision_withholds_revise_and_resend(self):
        self.approve_in_queue()
        oldrev = self.row()["revision"] - 1
        for state, warning in (("sent", "Already sent. A change now cannot call it back"), ("attempt", "We cannot tell if it went out"),
                               ("unknown", "We cannot tell if it went out"), ("unexpected", "We cannot tell if it went out")):
            self.write_mail_rows(ms.RESULTS, ms.SCHEMA, [{"state": state, "revision": oldrev}])
            page = self.get()[2]
            self.assertIn(warning, page)
            self.assertNotIn("Sent mail", visible_text(page))  # an empty Sent folder proves nothing for our sends
            self.assertNotIn("Revise; clears approval", page)
            self.assertNotIn('href="#draft-editor"', page)  # no shortcut to a blocked revision
            self.assertNotIn('href="/send?', page)
        # A definitive failure resolves the same-revision attempt; a different id is irrelevant.
        self.write_mail_rows(ms.RESULTS, ms.SCHEMA, [{"state": "attempt"}, {"state": "failed"},
                                                  {"state": "sent", "queue_id": "f" * 64}])
        self.assertIn("Revise; clears approval", self.get()[2])
        self.write_mail_rows(md.JOURNAL, md.SCHEMA, [{"state": "placed", "revision": oldrev}])
        page = self.get()[2]
        self.assertIn("An older copy is still in your Drafts folder", page)
        self.assertIn("Revise; clears approval", page)
        for method in ("send_results", "mail_drafts"):
            with mock.patch.object(console_snapshot.SnapshotSource, method, side_effect=OSError("unavailable")):
                self.assertEqual(self.get()[0], 503)
        self.write_mail_rows(ms.RESULTS, ms.SCHEMA, [])
        self.write_mail_rows(md.JOURNAL, md.SCHEMA, [{"state": None}])
        self.assertEqual(self.get()[0], 503)
        self.write_mail_rows(md.JOURNAL, md.SCHEMA, [{"state": "future-state"}])
        self.assertNotIn("Revise; clears approval", self.get()[2])
        self.write_mail_rows(md.JOURNAL, md.SCHEMA, [])
        (self.project / "approvals" / ms.RESULTS).write_text("corrupt\n")
        self.assertEqual(self.get()[0], 503)



class RefusalReview(ServerCase):
    get = ReviewTests.get
    def test_refusal_context_warnings_checklist_and_no_writes(self):
        from campaign_tool.records import console_review as review, denial_log
        from tests.records.test_denial_log import fixtures
        states, doc = fixtures()
        refusals = denial_log.entries(states, doc, [])[:2]
        for r in refusals:
            r["request_id"] = "req-1"
        refusals[0]["agency_words"]["quote"] = "<script>withheld</script> https://example.invalid"
        register = {"requests": [{"agency_key": "beta-pd", "agency": "Beta Police", "request_id": "other"},
                                 {"agency_key": "alpha-pd", "agency": "Alpha Police", "request_id": "req-1"}]}
        for n, kind in enumerate(("appeal-denial", "followup-playbook"), 80):
            row = aq.add_draft(self.project, item_id=f"{n:064x}", kind=kind, agency_id="alpha-pd",
                               request_id="req-1", body="Gov. Code § 9999. Beta Police.", evidence={}, source_run_id=RUN)
            before = self.server.kept()
            with mock.patch.object(review.denial_log, "load", return_value={"state": "available", "entries": refusals}), \
                    mock.patch.object(review.followup_clock, "read_register", return_value=register):
                status, _, page = self.get("/review?id=" + row["id"])
            self.assertEqual(status, 200)
            for text in ("Refusal being answered", "Item 1:", "Item 2:", "page 1", "page 2", "doc bbbbbbbbbbbb",
                         "2026-11-04", "UNVERIFIED by us", "&lt;script&gt;withheld&lt;/script&gt;",
                         "needs counsel clearance", "another agency is named", "By-hand checklist (not machine-checked)",
                         "names and titles", "Every withheld item", "please do not resend"):
                self.assertIn(text, page)
            self.assertNotIn('<a href="https://example.invalid', page)
            self.assertNotIn('<script>', page)
            self.assertEqual(self.server.kept(), before)
        self.assertNotIn('Refusal being answered', self.get()[2])

    def test_missing_stale_context_and_unrelated_request(self):
        from campaign_tool.records import console_review as review
        row = {"kind": "followup-playbook", "agency_id": "alpha-pd", "request_id": "r1", "id": "q1", "body": "reply"}
        for code in ("denial_log_source_missing", "denial_log_invalid_source"):
            with mock.patch.object(review.denial_log, "load", return_value={"state": "unavailable", "code": code}):
                self.assertIn('context unavailable', review.refusal_panel(self.project, row, RUN, None))
        entry = {"agency_key": "beta-pd", "request_id": "r1"}
        with mock.patch.object(review.denial_log, "load", return_value={"state": "available", "entries": [entry]}), \
                mock.patch.object(review.followup_clock, "read_register", return_value=None):
            self.assertEqual(review.refusal_panel(self.project, row, RUN, None), "")

    def test_followup_advisories_render_beside_full_body_without_refusal_context(self):
        from campaign_tool.records import followup_advisories
        letter = "The agency secretly shared data. Please respond under §6253. <b>x</b>"
        notes = followup_advisories.notes(letter)
        self.assertEqual(len(notes), 2)
        for n, kind in ((3, "reminder-no-response"), (4, "followup-playbook")):
            row = aq.add_draft(self.project, item_id=f"{n:064x}", kind=kind, agency_id="alpha-pd", request_id="req-9",
                               body=letter, evidence={"limits": notes}, source_run_id=RUN)
            before = self.server.kept()
            status, _, page = self.get("/review?id=" + row["id"])
            self.assertEqual(status, 200)
            self.assertIn(unescape(re.search(r'<textarea id="body"[^>]*>\n(.*?)</textarea>', page, re.S)[1]), letter)
            for note in notes:
                self.assertIn(note.replace("&", "&amp;").replace("<", "&lt;"), page)
            self.assertNotIn("<b>x</b>", page)
            self.assertEqual(self.server.kept(), before)


class SameBodyRevision(ServerCase):
    def test_same_body_intentional_revision_still_clears_approval(self):
        ident = self.draft_row["id"]
        signature = self.signer.sign(aq.approval_payload(self.project, ident))
        aq.approve(self.project, ident, {"kind": "ssh", "signature": signature})
        body = self.row()["body"]
        self.assertEqual(self.http.post("/approvals/edit", {"csrf_token": self.tok, "id": ident,
                         "body": body, "expected_revision": "1", "return": "review"})[0], 303)
        self.assertEqual(self.server.saved(), [("edit", ident, 1, "operator-1", body)])
        self.assertEqual(self.server.apply(), ["APPLIED"])
        self.assertEqual((self.row()["revision"], self.row()["status"]), (2, "pending"))
        self.assertNotIn("approval_evidence", self.row())
        with self.assertRaises(aq.ApprovalQueueError):
            aq.approve(self.project, ident, {"kind": "ssh", "signature": signature})
