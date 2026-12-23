"""A console edit saved from an older page is refused (409) under the writer lock; nothing is overwritten or reopened."""
from unittest import mock

from campaign_tool.records import admin_panel as ap, approval_queue as aq
from tests.records.export_console import exported
from tests.records.test_admin_panel import RUN, ServerCase, journal, sha
from tests.records.test_correspondence_delegated import dir_sync_fails_after_rename

STALE_MARK = "STALE-TAB-SENTINEL"
FIELD = 'name="expected_revision"'


class EditConflictTests(ServerCase):
    on_project = "test_an_unsynced"

    def save(self, revision, body, ident=None, review=True, **extra):
        fields = {"csrf_token": self.tok, "id": ident or self.draft_row["id"], "body": body,
                  "expected_revision": revision, **extra}
        if review:
            fields["return"] = "review"
        return self.http.post("/approvals/edit", fields)

    def review(self, ident=None):
        return "/review?id=" + (ident or self.draft_row["id"])

    def assert_conflict(self, response, ident=None):
        status, headers, page = response
        self.assertEqual(status, 409)
        self.assertNotIn("location", headers)
        self.assertEqual(headers["cache-control"], "no-store")
        self.assertIn("default-src 'none'", headers["content-security-policy"])
        self.assertIn('<a href="%s">Reload the draft</a>' % self.review(ident), page)
        self.assertIn("not saved", page)
        for leak in (STALE_MARK, self.tok, "<form"):
            self.assertNotIn(leak, page)

    def test_two_captured_pages_second_save_conflicts(self):
        tab_a, tab_b = (self.form_revision(path=self.review()) for _ in range(2))  # both captured before either save
        self.assertEqual((tab_a, tab_b), ("0", "0"))
        status, headers, _ = self.save(tab_a, "Operator A winning text")
        self.assertEqual((status, headers["location"]), (303, self.review()))
        self.assertEqual(self.server.saved(), [("edit", self.draft_row["id"], 0, "operator-1", "Operator A winning text")])
        self.assertEqual(self.server.apply(), ["APPLIED"])
        before = self.server.kept()
        for _ in range(2):  # the duplicate stale retry is refused the same way
            self.assert_conflict(self.save(tab_b, STALE_MARK + " Operator B text", review=False))
            self.assertEqual(self.server.kept(), before)

    def test_old_pending_page_cannot_reopen_decided_draft(self):
        other = self.draft(2, body="second draft")
        approved_tab, rejected_tab = (self.form_revision(row["id"], self.review(row["id"])) for row in (self.draft_row, other))
        self.approve_in_queue()
        aq.reject(self.project, other["id"], "operator-1", "not needed")
        before = self.server.kept()
        with mock.patch("campaign_tool.records.mail_drafts.place") as place, mock.patch("smtplib.SMTP") as send:
            self.assert_conflict(self.save(approved_tab, STALE_MARK + " reopen approved"))
            self.assert_conflict(self.save(rejected_tab, STALE_MARK + " reopen rejected", ident=other["id"],
                                           review=False), other["id"])
        place.assert_not_called()
        send.assert_not_called()
        self.assertEqual(self.server.kept(), before)

    def test_revise_stale_approved_tab_409_no_journal_or_hooks(self):
        self.approve_in_queue()
        revision, text = self.form_revision(path=self.review()), "Current approved revision intentionally revised"
        self.assertEqual(revision, "1")
        with mock.patch("campaign_tool.records.mail_drafts.place") as place, mock.patch("smtplib.SMTP") as send:
            self.assertEqual(self.save(revision, text)[0], 303)
            self.assertEqual(self.server.saved(), [("edit", self.draft_row["id"], 1, "operator-1", text)])
            self.assertEqual(self.server.apply(), ["APPLIED"])
            before = self.server.kept()
            for _ in range(2):
                self.assert_conflict(self.save(revision, STALE_MARK))
                self.assertEqual(self.server.kept(), before)
        place.assert_not_called()
        send.assert_not_called()

    def test_an_unsynced_edit_of_an_approved_draft_is_not_success_and_runs_no_hook(self):
        """#2232 RETURN x4: the edit is committed (pending at the new revision) but its directory sync failed, so the
        page says it was saved but not confirmed (never "Nothing was saved", never a 303) and no hook runs."""
        ident = self.draft_row["id"]
        aq.approve(self.project, ident, {"kind": "ssh", "signature": self.signer.sign(aq.approval_payload(self.project, ident))})
        revision = self.form_revision(path=self.review())
        calls = []
        with mock.patch.object(ap, "_place_after_approve") as place, mock.patch("smtplib.SMTP") as send, \
                dir_sync_fails_after_rename(calls):
            status, headers, page = self.save(revision, "Corrected approved letter")
        self.assertEqual(calls, ["dir"])
        self.assertEqual(status, 503)
        self.assertNotIn("location", headers)
        self.assertIn("Saved, not yet confirmed", page)
        self.assertNotIn(ap.NOTHING, page)
        place.assert_not_called()
        send.assert_not_called()
        self.assertEqual((self.row()["status"], self.row()["revision"], self.row()["body"]),
                         ("pending", 2, "Corrected approved letter"))

    def test_placement_after_approve_does_not_relabel_an_unsynced_placement_as_failed(self):
        with mock.patch.object(ap.mail_drafts, "load_config", return_value={}), \
                mock.patch.object(ap.mail_drafts, "place", side_effect=ap.mail_drafts.MailDraftError("journal_unsynced")), \
                mock.patch.object(ap.mail_drafts, "record_failure") as record:
            ap._place_after_approve(self.project, "config", self.draft_row["id"])
        record.assert_not_called()
        with mock.patch.object(ap.mail_drafts, "load_config", return_value={}), \
                mock.patch.object(ap.mail_drafts, "place", side_effect=ap.mail_drafts.MailDraftError("journal_io")), \
                mock.patch.object(ap.mail_drafts, "record_failure") as record:
            ap._place_after_approve(self.project, "config", self.draft_row["id"])
        record.assert_called_once_with(self.project, self.draft_row["id"], "journal_io")

    def test_revision_zero_and_fresh_reload_save(self):
        for number, text in enumerate(("First saved text", "Second saved text")):
            revision = self.form_revision(path=self.review())
            self.assertEqual(revision, str(number))  # zero is a real precondition, not an omission
            self.assertEqual(self.save(revision, text)[0], 303)
            self.assertEqual(self.server.saved()[number:], [("edit", self.draft_row["id"], number, "operator-1", text)])
            self.assertEqual(self.server.apply()[number:], ["APPLIED"])
        before = self.server.kept()
        # the current body resubmitted from the older page still conflicts: revision binding, not body equality
        self.assert_conflict(self.save(revision, text))
        self.assertEqual(self.server.kept(), before)

    def test_edit_revision_admission(self):
        before = self.server.kept()
        bad = ("", " ", "-1", "+1", "01", "00", "1.0", "0 ", " 0", "0x1", "1e3", "\u0661", "\uff11",
               "1" + "0" * 20)
        for value in bad:
            with self.subTest(value=value):
                self.assertEqual(self.save(value, STALE_MARK)[0], 400)
        missing = {"csrf_token": self.tok, "id": self.draft_row["id"], "body": STALE_MARK, "return": "review"}
        self.assertEqual(self.http.post("/approvals/edit", missing)[0], 400)
        duplicate = [*missing.items(), ("expected_revision", "0"), ("expected_revision", "0")]
        self.assertEqual(self.http.post("/approvals/edit", duplicate)[0], 400)
        # twenty digits is the admitted bound: well formed, and simply stale
        self.assert_conflict(self.save("1" + "0" * 19, STALE_MARK))
        unknown = self.save("0", STALE_MARK, ident=sha(77))
        self.assertEqual(unknown[0], 404)
        # AGE-3184 P0: a stale token on the review page is the letter page again (400) with the text, nothing recorded
        wrong = self.save("0", STALE_MARK, csrf_token="wrong")
        self.assertEqual(wrong[0], 400)
        self.assertIn("The console was updated while this page was open.", wrong[2])
        foreign = self.http.post("/approvals/edit", {**missing, "expected_revision": "0"},
                                 headers={"Origin": "http://foreign.invalid"})
        self.assertEqual(foreign[0], 403)
        for _, _, page in (unknown, foreign):
            self.assertNotIn(STALE_MARK, page)
        self.assertEqual(self.server.kept(), before)

    def test_guard_is_checked_under_writer_lock(self):
        ident, real_lock, calls = self.draft_row["id"], aq._lock, []

        def lock(dir_fd, exclusive):
            # The winning save lands exactly when the guarded caller asks for the writer lock, so any revision
            # it read earlier (unlocked or under a separate shared lock) is already stale.
            if exclusive and not calls:
                calls.append("winner")
                aq.edit(self.project, ident, "winner", "Winning text", expected_revision=0)
            return real_lock(dir_fd, exclusive)

        with mock.patch.object(aq, "_lock", side_effect=lock):
            with self.assertRaises(aq.ApprovalQueueError) as caught:
                aq.edit(self.project, ident, "stale", STALE_MARK, expected_revision=0)
        self.assertEqual((caught.exception.code, calls), ("stale_revision", ["winner"]))
        row = self.row()
        self.assertEqual((row["revision"], row["body"], row["actor"]), (1, "Winning text", "winner"))
        self.assertNotIn(STALE_MARK.encode(), journal(self.project))

    def test_guarded_api_and_legacy_compatibility(self):
        ident = self.draft_row["id"]
        lines = journal(self.project).count(b"\n")
        self.assertEqual(aq.edit(self.project, ident, "op", "Guarded", expected_revision=0)["revision"], 1)
        self.assertEqual(journal(self.project).count(b"\n"), lines + 1)
        before = journal(self.project)
        for value, code in ((0, "stale_revision"), (2, "stale_revision"), (-1, "invalid_draft"),
                            (True, "invalid_draft"), (False, "invalid_draft"), ("1", "invalid_draft"),
                            (1.0, "invalid_draft")):
            with self.subTest(value=value):
                with self.assertRaises(aq.ApprovalQueueError) as caught:
                    aq.edit(self.project, ident, "op", "Refused", expected_revision=value)
                self.assertEqual(caught.exception.code, code)
        self.assertEqual(journal(self.project), before)
        old_signature = self.signer.sign(aq.approval_payload(self.project, ident))
        self.assertEqual(aq.approve(self.project, ident, {"kind": "ssh", "signature": old_signature})["status"],
                         "approved")
        # omitted keyword: the intentional unconditional edit still reopens a decided draft
        reopened = aq.edit(self.project, ident, "op", "Reopened")
        self.assertEqual((reopened["status"], reopened["revision"]), ("pending", 3))
        self.assertNotIn("approval_evidence", reopened)
        with self.assertRaises(aq.ApprovalQueueError) as caught:  # the old signature no longer approves
            aq.approve(self.project, ident, {"kind": "ssh", "signature": old_signature})
        self.assertEqual(caught.exception.code, "approval_required")

    def test_both_form_surfaces_bind_same_rendered_revision(self):
        aq.edit(self.project, self.draft_row["id"], "op", "Edited once")
        for path in (self.review(), "/dashboard"):
            with self.subTest(path=path):
                self.assertEqual(self.form_revision(path=path), "1")
                page = self.http.send("GET", path)[2]
                forms = 1 + page.count('action="/approvals/phone-approve"')  # an approval by phone is for this text too
                self.assertEqual((page.count(FIELD), page.count(FIELD + ' value="1"')), (forms, forms))
                for form in page.split("<form")[1:]:
                    if 'action="/approvals/edit"' not in form and 'action="/approvals/phone-approve"' not in form:
                        self.assertNotIn(FIELD, form)
        self.assertNotIn(FIELD, self.http.send("GET", "/next-steps")[2])
        self.assertNotIn(FIELD, ap.render_dashboard(self.load(**exported(self, self.project, RUN))))  # static snapshot stays form-free


class ApprovalConflictTests(ServerCase):
    on_project = "test_approval_guard"

    save = EditConflictTests.save
    review = EditConflictTests.review
    def approve_visible(self, revision, body, signature):
        return self.http.post("/approvals/approve", {
            "csrf_token": self.tok, "id": self.draft_row["id"], "expected_revision": str(revision),
            "body": body, "signature": signature, "return": "review"})

    def test_unsaved_text_and_stale_tab_never_verify_or_append(self):
        original = self.row()
        sig = self.signer.sign(aq.approval_payload(self.project, original["id"]))
        before = self.server.kept()
        with mock.patch.object(aq.approval, "verify", side_effect=AssertionError("must refuse before verifying")):
            for revision, body, code in (("0", "Unsaved browser words", "approve_unsaved_text"),
                                         ("9", original["body"], "Draft changed")):
                response = self.approve_visible(revision, body, sig)
                self.assertEqual(response[0], 409)
                self.assertIn(code, response[2])
                self.assertEqual(self.server.kept(), before)
        aq.edit(self.project, original["id"], "operator-2", "Concurrent winning edit", expected_revision=0)
        before = self.server.kept()
        self.assertEqual(self.approve_visible("0", original["body"], sig)[0], 409)
        self.assertEqual(self.server.kept(), before)

    def test_approval_guard_runs_under_writer_lock(self):
        original = self.row()
        sig = self.signer.sign(aq.approval_payload(self.project, original["id"]))
        real_lock, calls = aq._lock, []
        def lock(fd, exclusive):
            if exclusive and not calls:
                calls.append("winner")
                aq.edit(self.project, original["id"], "other", "Winning concurrent text", expected_revision=0)
            return real_lock(fd, exclusive)
        with mock.patch.object(aq, "_lock", side_effect=lock):
            self.assertEqual(self.approve_visible("0", original["body"], sig)[0], 409)
        self.assertEqual(self.row()["body"], "Winning concurrent text")
        self.assertNotIn(b'"type":"approve"', journal(self.project))
        self.assertEqual(self.row()["status"], "pending")

    def test_crlf_only_difference_accepts_and_shared_buttons_carry_editor(self):
        row = aq.edit(self.project, self.draft_row["id"], "operator-2", "First line\nSecond line", expected_revision=0)
        signature = self.signer.sign(aq.approval_payload(self.project, row["id"]))
        page = self.http.send("GET", self.review())[2]
        form = next(f for f in page.split("<form")[1:] if 'action="/approvals/edit"' in f).split("</form>")[0]
        for field in ('name="body"', 'name="expected_revision"', 'name="signature"', 'formaction="/approvals/approve"'):
            self.assertIn(field, form)
        self.assertEqual(self.approve_visible("1", row["body"].replace("\n", "\r\n"), signature)[0], 303)
        self.assertEqual(self.server.saved(), [("approve", row["id"], 1, "operator-1", signature)])

    def test_missing_duplicate_and_malformed_approval_fields(self):
        base = {"csrf_token": self.tok, "id": self.draft_row["id"], "signature": "junk",
                "body": self.row()["body"], "expected_revision": "0"}
        before = self.server.kept()
        for field in ("body", "expected_revision"):
            fields = {k: v for k, v in base.items() if k != field}
            self.assertEqual(self.http.post("/approvals/approve", fields)[0], 400)
            self.assertEqual(self.http.post("/approvals/approve", [*base.items(), (field, base[field])])[0], 400)
        for revision in ("", "01", "-1", "１"):
            self.assertEqual(self.http.post("/approvals/approve", {**base, "expected_revision": revision})[0], 400)
        self.assertEqual(self.server.kept(), before)
