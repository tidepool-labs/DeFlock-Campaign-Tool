"""Synthetic, offline inspection of the headers placement actually builds."""
import email
import re
from email import policy
from unittest import mock

from campaign_tool.records import mail_preview, mail_poll
from tests.records.test_console_copy import banned_words
from tests.records.test_mail_drafts import Base, DOC, USER, md, received_items


class PreviewTests(Base):
    def row(self, **overrides):
        return {"id": "a" * 64, "revision": 1, "request_id": "req-1",
                "item_id": received_items.item_id(DOC), "kind": "reply-extension",
                "body": "Please supply the records.\n", "evidence": {}, **overrides}

    def test_headers_match_message_reply_to_and_from_fallback(self):
        for headers, address in ((None, "records-desk@agency.example"),
                                 ("From: clerk@example.test\r\nSubject: RE: Records\r\n"
                                  "Message-ID: <x@example.test>\r\n\r\n", "clerk@example.test")):
            with self.subTest(address=address):
                self.tearDown_project()
                self.build_ledger(eml_headers=headers)
                row = self.row()
                result = mail_preview.preview(self.project, row, self.config_path)
                thread, _ = md.find_thread(self.project, row["item_id"])
                message = email.message_from_bytes(md.build_message(row, thread, USER), policy=policy.default)
                self.assertEqual(result["to"], address)
                self.assertTrue(result["threaded"])
                self.assertTrue(result["subject"].lower().startswith("re:"))
                for key in ("to", "from", "subject"):
                    self.assertEqual(result[key], message[key])

    def test_missing_or_stale_thread_is_a_value_and_does_not_cache(self):
        row = self.row()
        result = mail_preview.preview(self.project, row)
        self.assertIsNone(result["to"])
        self.assertFalse(result["threaded"])
        self.assertIn("thread_not_found", result["to_note"])
        self.assertEqual(result["subject"], "Records request req-1 follow-up")
        for kwargs, reason in (({"store_file": False}, "eml_missing"),
                               ({"eml_headers": "From: a@example.test\r\n\r\n"}, "message_id_missing")):
            self.tearDown_project()
            self.build_ledger(**kwargs)
            self.assertIn(reason, mail_preview.preview(self.project, row)["to_note"])
        self.tearDown_project()
        self.build_ledger()
        self.assertTrue(mail_preview.preview(self.project, row)["threaded"])

    def test_config_missing_invalid_or_valid(self):
        result = mail_preview.preview(self.project, self.row())
        self.assertIsNone(result["from"])
        self.assertEqual(result["from_note"], "set by the Drafts mailbox config")
        for path, code in ((self.root / "absent.json", "config_unavailable"),
                           (self.write_config(self.pw.parent, "inbox.json", folder="INBOX"), "folder_required")):
            result = mail_preview.preview(self.project, self.row(), path)
            self.assertIsNone(result["from"])
            self.assertEqual(result["from_note"], code)
        self.assertEqual(mail_preview.preview(self.project, self.row(), self.config_path)["from"], USER)

    def test_attachments_are_metadata_not_opened_and_malformed_lists_are_empty(self):
        attachments = [{"name": "logs.pdf", "sha256": "b" * 64}, {"name": "policy.txt"}]
        result = mail_preview.preview(self.project, self.row(evidence={"attachments": attachments}))
        self.assertEqual(result["attachments"], attachments)
        result["attachments"][0]["name"] = "changed"
        self.assertEqual(attachments[0]["name"], "logs.pdf")
        for bad in (None, "logs.pdf", {}, ["logs.pdf"], [{}], [{"name": None}], [{"name": "x", "sha256": 1}]):
            with self.subTest(bad=bad):
                self.assertEqual(mail_preview.preview(self.project, self.row(evidence={"attachments": bad}))["attachments"], [])
        self.assertEqual(mail_preview.preview(self.project, self.row())["attachments"], [])

    def test_residue_and_one_based_header_lines_bounded_at_fifteen(self):
        body = "[EDIT ME: x]\nTo: agency\nSubject: Records\nFrom: me\n" + "text\n" * 10 + "To: last\nTo: outside\n"
        result = mail_preview.preview(self.project, self.row(body=body))
        self.assertEqual(result["residue"], ["edit_placeholder"])
        self.assertEqual(result["body_header_lines"], [2, 3, 4, 15])
        clean = mail_preview.preview(self.project, self.row())
        self.assertEqual((clean["residue"], clean["body_header_lines"]), ([], []))

    def test_context_html_distinguishes_citation_list_states(self):
        context = mail_preview.review_context(self.project, self.row())
        self.assertIn("Sources not given: the letter came with no list of records.",
                      mail_preview.context_html(context))
        without_citations = dict(context)
        without_citations.pop("citations")
        self.assertEqual(mail_preview.context_html(without_citations), mail_preview.context_html(context))

        empty = mail_preview.context_html({**context, "citations": []})
        self.assertIn("The letter lists no records.", empty)
        self.assertNotIn("The list of records cannot be read.", empty)

        populated = mail_preview.context_html({**context, "citations": [{"title": "<Draft & notes>"}]})
        self.assertIn("<li>Place in the record not given. Kind of record not given. Not checked. "
                      "Title: &lt;Draft &amp; notes&gt;.</li>", populated)
        self.assertIn("<dt>Record 1</dt><dd>title: &lt;Draft &amp; notes&gt;</dd>", populated)  # exact, for checking
        self.assertNotIn("<Draft & notes>", populated)

        # A malformed export object could render its keys as citations; a falsey
        # non-list could likewise masquerade as a confirmed empty list.
        for malformed in ({"invented-key": "invented-value"}, {}, "invented-value", "", 0, 42, False):
            with self.subTest(malformed=malformed):
                rendered = mail_preview.context_html({**context, "citations": malformed})
                self.assertIn("The list of records cannot be read.", rendered)
                self.assertNotIn("The letter lists no records.", rendered)
                self.assertNotIn("Sources not given:", rendered)
                self.assertNotIn("<li>", rendered)
                self.assertNotIn("invented-", rendered)

    def test_context_reads_in_plain_words_with_codes_only_in_technical_details(self):
        # AGE-3184 (G 12-12): the box beside each letter on Home, Approve and the review page shows no hash, file
        # section, field name or source address; each caveat still reads in words, and the exact lines stay closed.
        cites = [{"source_type": "public", "source_id": "https://example.test/view?view_id=46", "as_of": "2026-12-11",
                  "locator": "Board minutes pp. 1-2", "verification": "verified"},
                 {"source_type": "tracker", "source_id": "tracker-row-7", "locator": "row 7", "as_of": None,
                  "verification": "missing-original", "limits": "Original not obtained", "odd_field": "kept"}]
        context = {"recipient": "custodian@agency.example", "send_ready": True, "subject": "Records request",
                   "reason": "operator-checked custodian", "why": "Ask for the closeout report.",
                   "source_attachment_sha256": "b" * 64, "source_section": "draft-check-1212", "citations": cites}
        rendered = mail_preview.context_html(context)
        self.assertEqual(banned_words(rendered), [])
        for shown in ("<dt>To</dt><dd>custodian@agency.example</dd>",
                      "<dt>Email address</dt><dd>Found. You still send it yourself.</dd>",
                      "<dt>Note</dt><dd>We checked this address by hand (custodian).</dd>",
                      "<li>Board minutes pp. 1-2. Public record. Checked, as of Dec 11, 2026.</li>",
                      "<li>row 7. Our tracker. We do not have the original, date not given. Original not obtained. "
                      "Odd field: kept.</li>"):
            self.assertIn(shown, rendered)
        tech = rendered.split('<details class="tech"><summary>Technical details</summary>', 1)[1]
        for kept in ("b" * 64, "draft-check-1212", "source_id: https://example.test/view?view_id=46",
                     "as_of: not supplied", "verification: missing-original"):
            self.assertIn(kept, tech)
        # A valid original citation carries its file fingerprint (draft_import allows original_sha256): the
        # fingerprint and its field name stay out of the visible line and are kept exactly in Technical details.
        original = {"source_type": "original", "source_id": "doc-1", "locator": "Contract p. 4",
                    "as_of": "2026-12-01", "verification": "verified", "original_sha256": "c" * 64, "page": 4}
        with_original = mail_preview.context_html({**context, "citations": [original]})
        visible, tech = with_original.split('<details class="tech"><summary>Technical details</summary>', 1)
        self.assertIn("<li>Contract p. 4. Original record. Checked, as of Dec 1, 2026. Page: 4.</li>", visible)
        for hidden in ("c" * 64, "sha256", "Original sha256"):
            self.assertNotIn(hidden, visible)
        self.assertIn("original_sha256: " + "c" * 64, tech)
        self.assertEqual(banned_words(with_original), [])
        for order in ([original, cites[0]], [cites[0], original]):  # beside a plain citation, in both orders
            shown = mail_preview.context_html({**context, "citations": order}).split('<details class="tech">', 1)[0]
            self.assertIn("Contract p. 4. Original record.", shown)
            self.assertIn("Board minutes pp. 1-2. Public record.", shown)
            self.assertNotIn("c" * 64, shown)
        unthreaded = mail_preview.context_html({"send_ready": False, "citations": None,
                                                "reason": "no thread found (x): placement will be unthreaded"})
        self.assertIn("<dt>Email address</dt><dd>Not ready to email</dd>", unthreaded)
        self.assertIn("so it will start a new conversation.", unthreaded)
        self.assertEqual(banned_words(unthreaded), [])

    def test_records_that_read_the_same_are_said_once_with_how_many(self):
        # AGE-3184 live census 12-15: a letter on Home listed "item 1. Public record. Checked, as of Apr 20, 2021."
        # twice (two meeting claims with the same place and date). Contract: a visible line is said once, with how
        # many records read that way, in first-seen order; every record stays apart in Technical details; a record
        # that differs in any shown word (here its date) keeps its own line. Fails if the count is lost, a record is
        # dropped from the details, or two different lines are joined.
        def cite(source_id, as_of="2021-04-20", locator="item 1"):
            return {"source_type": "public", "source_id": source_id, "as_of": as_of, "locator": locator,
                    "verification": "verified"}
        same = "item 1. Public record. Checked, as of Apr 20, 2021."
        other = "Board minutes pp. 1-2. Public record. Checked, as of Dec 11, 2026."
        board = cite("https://example.test/minutes", "2026-12-11", "Board minutes pp. 1-2")
        for order in ([cite("claim:a#SM06"), board, cite("claim:a#SM01")],
                      [board, cite("claim:a#SM06"), cite("claim:a#SM01")]):
            rendered = mail_preview.context_html({"send_ready": True, "citations": order})
            visible, tech = rendered.split('<details class="tech"><summary>Technical details</summary>', 1)
            items = re.findall(r"<li>(.*?)</li>", visible)
            self.assertEqual(sorted(items), sorted(["2 records: " + same, other]))
            self.assertEqual(items.index("2 records: " + same) < items.index(other), order[0] is not board)
            for n, source in ((1, order[0]["source_id"]), (2, order[1]["source_id"]), (3, order[2]["source_id"])):
                self.assertIn("Record %d" % n, tech)
                self.assertIn("source_id: " + source, tech)
            self.assertEqual(banned_words(rendered), [])
        # Nearest allowed: the same place on another date is a different line, so both stay, with no count.
        apart = mail_preview.context_html({"send_ready": True, "citations": [cite("claim:a#SM06"),
                                                                            cite("claim:a#SM01", "2021-05-01")]})
        self.assertEqual(re.findall(r"<li>(.*?)</li>", apart.split('<details class="tech">', 1)[0]),
                         [same, "item 1. Public record. Checked, as of May 1, 2021."])
        self.assertNotIn("records: ", apart)

    def test_our_working_references_in_letter_notes_read_as_plain_words(self):
        # AGE-3184 live census 12-14: the Why line, record places and limits written with a letter carried task
        # numbers, file fingerprints, saved-mail ids and note file names. They read as plain stand-ins; every other
        # word and caveat stays; the note as written is kept in Technical details. A plain note is left alone.
        digest = "0123456789abcdef" * 4
        why = ("First contact per the owner's correction (AGE-1111 0e53a66c) and research-0101/FIRST-OUTREACH.md; "
               "replaces d3f2527c r0, which is rejected for scope.")
        cites = [{"source_type": "timeline", "locator": "AGE-1234 §6, scope and prior requests; supersedes %s r0" % digest,
                  "verification": "verified", "as_of": "2026-12-12"},
                 {"source_type": "public", "locator": "Policy 3, page 5", "verification": "verified",
                  "as_of": "2026-12-12", "limits": "PDF sha256 %s; posted policy, not proof of current practice." % digest},
                 {"source_type": "timeline", "locator": "NOTES.md sha256 %s" % digest, "verification": "verified"}]
        limits = ["No prior letter for this office in export run_20260101T000000Z_4c369bd4.", "sha256 " + digest,
                  "Partial text only."]
        context = {"recipient": "custodian@agency.example", "send_ready": True, "subject": "Records request",
                   "why": why, "citations": cites, "limits": limits}
        rendered = mail_preview.context_html(context)
        visible, tech = rendered.split('<details class="tech"><summary>Technical details</summary>', 1)
        tech, after = tech.split("</details>", 1)
        visible += after
        self.assertEqual(banned_words(rendered), [])
        for shown in ("<dt>Why</dt><dd>First contact per the owner&#x27;s correction and our research notes; replaces "
                      "an earlier draft, which is rejected for scope.</dd>",
                      "<li>Our task notes, scope and prior requests; supersedes an earlier draft. Our own notes. "
                      "Checked, as of Dec 12, 2026.</li>",
                      "<li>Policy 3, page 5. Public record. Checked, as of Dec 12, 2026. Posted policy, not proof of "
                      "current practice.</li>",
                      "<li>Our research notes. Our own notes. Checked.</li>",
                      "<p>No prior letter for this office in our saved mail.</p>",
                      "<p>A limit of this letter is under Technical details.</p>", "<p>Partial text only.</p>"):
            self.assertIn(shown, visible)
        for hidden in (digest, "AGE-", "run_", ".md", "0e53a66c", "d3f2527c", "sha256"):
            self.assertNotIn(hidden, visible)
        for kept in ("<dt>Why, as written</dt><dd>First contact per the owner&#x27;s correction (AGE-1111 0e53a66c)",
                     "<dt>Limit 1, as written</dt><dd>No prior letter for this office in export run_2026",
                     "<dt>Limit 2, as written</dt><dd>sha256 " + digest, "supersedes %s r0" % digest):
            self.assertIn(kept, tech)
        self.assertNotIn("Limit 3, as written", tech)  # a plain limit is shown as written, with no copy
        plain = mail_preview.context_html({**context, "why": "Ask for the closeout report.", "citations": None,
                                           "limits": ["Partial text only."]})
        self.assertIn("<dt>Why</dt><dd>Ask for the closeout report.</dd>", plain)
        self.assertNotIn("as written", plain)
        self.assertNotIn('class="tech"', plain)
        # The custodian's own email or web address is never read as one of our references.
        address = "Ask records_unit@agency.example or see https://agency.example/policy_v2/rules.md for the form."
        self.assertEqual(mail_preview.plain_note(address), (address, False))

    def test_a_draft_named_by_its_id_reads_as_an_earlier_draft_even_when_the_id_is_all_digits(self):
        # AGE-3184 live GET census 12-15: Home showed "Why: Replaces 91409083 r0." A draft is named by the start of its
        # id and its revision; an id start of digits only slipped past the fingerprint pattern (it needs a letter).
        # Contract: "replaces/supersedes <id> rN" reads "an earlier draft", any other "<id> rN" reads "one of our
        # references", and the note as written stays in Technical details. Believable bugs: a phone number, a count or
        # an agency's own hyphenated number read as our reference.
        for note, words in (
                ("Replaces 91409083 r0. New request: later changes.", "Replaces an earlier draft. New request: later "
                                                                     "changes."),
                ("Replaces db7e3ea1 r2; supersedes 1234567 r0.", "Replaces an earlier draft; supersedes an earlier draft."),
                ("Same ask as 91409083 r1, narrower.", "Same ask as one of our references, narrower."),
                ("Follow-up (91409083 r0) for the closeout.", "Follow-up for the closeout.")):
            with self.subTest(note=note):
                self.assertEqual(mail_preview.plain_note(note), (words, True))
        for note in ("Call 8055551234 before noon.", "Project 001 for FFY 2019, 12345678 pages.",
                     "Grant 2019-0012345 r1 is theirs.", "See agency.example/91409083 r0 form."):
            with self.subTest(note=note):
                self.assertEqual(mail_preview.plain_note(note), (note, False))
        context = {"recipient": "custodian@agency.example", "send_ready": True, "subject": "Records request",
                   "why": "Replaces 91409083 r0. County OES: later changes.", "citations": None, "limits": []}
        rendered = mail_preview.context_html(context)
        visible, tech = rendered.split('<details class="tech">', 1)
        visible += tech.split("</details>", 1)[1]
        self.assertIn("<dt>Why</dt><dd>Replaces an earlier draft. County OES: later changes.</dd>", visible)
        self.assertNotIn("91409083", visible)
        self.assertIn("<dt>Why, as written</dt><dd>Replaces 91409083 r0.", tech)
        self.assertEqual(banned_words(rendered), [])

    def test_a_time_zone_code_in_a_record_place_reads_in_words(self):
        # AGE-3184 live census 12-17: Home's "Records it relies on" read "741 rows, Nov 15 to Dec 14 2026 UTC". G's
        # rule bans "UTC" on his pages; the time zone is a caveat, so it reads in words, never dropped. The place as
        # written stays in Technical details. Believable bugs: the swap eating part of a word or address, or the
        # time zone vanishing.
        self.assertEqual(mail_preview.plain_note("741 rows, Nov 15 to Dec 14 2026 UTC; none in Jan 1 to Nov 8"),
                         ("741 rows, Nov 15 to Dec 14 2026 (world standard time); none in Jan 1 to Nov 8", True))
        for note in ("See https://agency.example/UTC/log for the form.", "Ask UTCRecords@agency.example.",
                     "Scutcheon file 3."):
            with self.subTest(note=note):
                self.assertEqual(mail_preview.plain_note(note), (note, False))
        # An address and a bare code in one note, in both orders: only the bare code changes.
        for note, words in (("See https://agency.example/UTC/log; times in UTC.",
                              "See https://agency.example/UTC/log; times in (world standard time)."),
                            ("Times in UTC; see https://agency.example/UTC/log",
                             "Times in (world standard time); see https://agency.example/UTC/log")):
            with self.subTest(note=note):
                self.assertEqual(mail_preview.plain_note(note), (words, True))
        cite = {"source_type": "public", "source_id": "https://agency.example/portal",
                "locator": "741 rows, Nov 15 to Dec 14 2026 UTC", "verification": "verified", "as_of": "2026-12-16"}
        rendered = mail_preview.context_html({"recipient": "custodian@agency.example", "send_ready": True,
                                              "subject": "Records request", "citations": [cite], "limits": []})
        visible, tech = rendered.split('<details class="tech">', 1)
        visible += tech.split("</details>", 1)[1]
        self.assertIn("<li>741 rows, Nov 15 to Dec 14 2026 (world standard time). Public record. Checked, as of "
                      "Dec 16, 2026.</li>", visible)
        self.assertEqual(banned_words(visible), [])
        self.assertIn("locator: 741 rows, Nov 15 to Dec 14 2026 UTC", tech)

    def test_addresses_stay_whole_and_word_only_caveats_keep_their_words(self):
        # AGE-3184 #2369 RETURN: a task-number pattern or file stand-in inside an email or web address rewrote the
        # address, and a caveat like not_verified read as "one of our references", losing the warning.
        for note in ("Contact AGE-1234@agency.example for the log.", "Form at https://agency.example/AGE-77/run_2/a.md.",
                     "See www.agency.example/0e53a66c1/notes.json today.", "Mail ops_2@agency.example, not_x@b.example."):
            with self.subTest(note=note):
                self.assertEqual(mail_preview.plain_note(note), (note, False))
        words, changed = mail_preview.plain_note("The record is not_verified and must not be relied on (AGE-12).")
        self.assertEqual((words, changed), ("The record is not verified and must not be relied on.", True))
        words, _ = mail_preview.plain_note("Write to AGE-9@agency.example (AGE-12); status tracker_only, see NOTES.md.")
        self.assertEqual(words, "Write to AGE-9@agency.example; status tracker only, see our research notes.")
        # An address that opens a changed note is not capitalized either.
        self.assertEqual(mail_preview.plain_note("records@agency.example (AGE-12) has the log."),
                         ("records@agency.example has the log.", True))
        self.assertEqual(mail_preview.plain_note("Ref source_attachment_sha256 kept.")[0],
                         "Ref one of our references kept.")
        context = {"recipient": "custodian@agency.example", "send_ready": True, "subject": "Records request",
                   "why": "Contact AGE-1234@agency.example (AGE-5).", "citations": None,
                   "limits": ["The record is not_verified and must not be relied on."]}
        rendered = mail_preview.context_html(context)
        visible, tech = rendered.split('<details class="tech">', 1)
        visible += tech.split("</details>", 1)[1]
        self.assertIn("<dt>Why</dt><dd>Contact AGE-1234@agency.example.</dd>", visible)
        self.assertIn("<p>The record is not verified and must not be relied on.</p>", visible)
        self.assertNotIn("our task notes@", rendered)
        self.assertNotIn("one of our references", rendered)

    def test_playbook_uses_same_provenance_as_placement(self):
        self.build_ledger()
        row = self.row(kind="followup-playbook", item_id="route:synthetic", evidence={
            "vehicle": "reply_in_thread", "thread_item_id": received_items.item_id(DOC)})
        self.assertTrue(mail_preview.preview(self.project, row)["threaded"])
        for evidence, reason in (({}, "thread_provenance_invalid"),
                                 ({"vehicle": "reply_in_thread", "thread_item_id": "a" * 64}, "thread_provenance_unresolved"),
                                 ({"vehicle": "new_request"}, "new_request")):
            result = mail_preview.preview(self.project, {**row, "evidence": evidence})
            self.assertFalse(result["threaded"])
            self.assertIsNone(result["to"])
            self.assertIn(reason, result["to_note"])

    def test_repeated_preview_never_connects_reads_secret_or_changes_files(self):
        self.build_ledger()
        row = self.draft(approve=False)
        # A quiescent fixture avoids SQLite's transient WAL shared-memory bookkeeping.
        with md.store.ledger(self.ledger) as con:
            con.execute("PRAGMA journal_mode=DELETE")
        def snapshot():
            return {str(p.relative_to(self.root)): (p.read_bytes(), p.stat().st_mode, p.stat().st_mtime_ns)
                    for p in self.root.rglob("*") if p.is_file()}
        before = snapshot()
        with mock.patch("imaplib.IMAP4_SSL", side_effect=AssertionError("IMAP")), \
                mock.patch("smtplib.SMTP", side_effect=AssertionError("SMTP")), \
                mock.patch.object(mail_poll, "_secret", side_effect=AssertionError("secret")):
            first = mail_preview.preview(self.project, row, self.config_path)
            self.assertEqual(mail_preview.preview(self.project, row, self.config_path), first)
        self.assertEqual(snapshot(), before)
