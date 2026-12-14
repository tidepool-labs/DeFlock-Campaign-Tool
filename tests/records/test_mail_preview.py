"""Synthetic, offline inspection of the headers placement actually builds."""
import email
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
