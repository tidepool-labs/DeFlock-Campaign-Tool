"""A placed draft the organizer sent from a mail program shows as sent (AGE-893). Synthetic receipts only."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from campaign_tool.records import admin_panel, console_export, console_review, console_snapshot
from campaign_tool.records import mail_drafts as md
from campaign_tool.records.console_page_approve import receipt

MID = "<rec-0123456789abcdef0123456789abcdef@campaign.example>"
TO, SUBJECT = "Records Desk <records-desk@agency.example>", "Public Records Act request: camera logs"
PLACED_AT = "2026-12-12T22:30:42Z"


def row(queue_id="q" * 64, revision=2, state="placed", message_id=MID, at=PLACED_AT):
    return {"schema": md.SCHEMA, "queue_id": queue_id, "revision": revision, "state": state, "at": at,
            "message_id": message_id, "folder": "Drafts", "fingerprint": "f" * 64, "threaded": False}


class SentFromMail(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="sentmail-")
        self.addCleanup(self.tmp.cleanup)
        self.project = self.tmp.name
        self.receipts = Path(self.project, md.MAIL_HISTORY, "receipts")
        self.receipts.mkdir(parents=True)

    def receipt(self, name, folder, uid, *, to=TO, subject=SUBJECT, message_id=None,
                internaldate="13-Dec-2026 08:09:28 -0800", cc=None):
        headers = {"To": [to], "Subject": [subject], "Message-ID": [message_id or "<%s-%d@mail.example>" % (folder, uid)]}
        if cc:
            headers["Cc"] = [cc]
        Path(self.receipts, name + ".json").write_text(json.dumps(
            {"folder": folder, "uid": uid, "internaldate": internaldate, "headers": headers}))

    def drafts_copy(self, message_id=MID, **kw):
        self.receipt("draft-%d" % len(os.listdir(self.receipts)), "Drafts", 23, message_id=message_id,
                     internaldate="12-Dec-2026 14:30:45 -0800", **kw)

    def test_same_recipients_and_subject_after_placement_is_sent(self):
        self.drafts_copy()
        self.receipt("sent-65", "Sent", 65, to="records-desk@AGENCY.example", subject="  Public Records Act  request: camera logs")
        [out] = md.sent_from_mail(self.project, [row()])
        self.assertEqual(out["sent_from_mail"], {"folder": "Sent", "uid": 65, "at": "2026-12-13T16:09:28Z"})
        self.assertEqual(md.sent_note(out), "Sent from your mail on Dec 13, 2026 at 8:09 AM.")

    def test_no_match_leaves_the_draft_unsent(self):
        cases = {
            "sent before the placement (an older letter)": dict(internaldate="12-Dec-2026 14:00:00 -0800"),
            "another office at the same agency domain": dict(to="clerk@agency.example"),
            "another subject": dict(subject="Re: " + SUBJECT),
            "an added Cc": dict(cc="counsel@agency.example"),
            "the To address moved to Cc": dict(to="clerk@agency.example", cc=TO),
            "no filing time": dict(internaldate=None),
        }
        for label, sent in cases.items():
            with self.subTest(label):
                for name in os.listdir(self.receipts):
                    os.unlink(Path(self.receipts, name))
                self.drafts_copy()
                self.receipt("sent-65", "Sent", 65, **sent)
                self.assertNotIn("sent_from_mail", md.sent_from_mail(self.project, [row()])[0])

    def test_same_cc_matches(self):
        self.drafts_copy(cc="Counsel <counsel@agency.example>")
        self.receipt("sent-65", "Sent", 65, cc="COUNSEL@agency.example")
        self.assertEqual(md.sent_from_mail(self.project, [row()])[0]["sent_from_mail"]["uid"], 65)

    def test_a_different_cc_copy_beside_the_real_one_is_ignored_in_either_order(self):
        for first, second in (("a", "b"), ("b", "a")):
            with self.subTest(first=first):
                for name in os.listdir(self.receipts):
                    os.unlink(Path(self.receipts, name))
                self.drafts_copy()
                self.receipt(first + "-sent-64", "Sent", 64, cc="counsel@agency.example")
                self.receipt(second + "-sent-65", "Sent", 65, internaldate="13-Dec-2026 08:10:00 -0800")
                self.assertEqual(md.sent_from_mail(self.project, [row()])[0]["sent_from_mail"]["uid"], 65)

    def test_mailbox_cell_never_says_drafts_or_unsent_for_a_sent_copy(self):
        sent = dict(row(revision=2), sent_from_mail={"folder": "Sent", "uid": 65, "at": "2026-12-13T16:09:28Z"})
        model = {"mail_drafts": {"state": "ok", "rows": [sent]}}
        draft = {"id": "q" * 64, "revision": 2, "status": "approved"}
        cell = admin_panel._mailbox_cell(model, draft)
        self.assertIn("Revision 2: Sent from your mail on Dec 13, 2026 at 8:09 AM.", cell)
        self.assertNotIn("In Drafts", cell)
        self.assertNotIn("Nothing has been sent", cell)
        edited = dict(draft, revision=3, status="pending")
        cell = admin_panel._mailbox_cell(model, edited)
        self.assertIn("Revision 2: Sent from your mail on Dec 13, 2026 at 8:09 AM.", cell)
        self.assertNotIn("in Drafts", cell)
        self.assertNotIn("Nothing has been sent", cell)
        unsent = {"mail_drafts": {"state": "ok", "rows": [row(revision=2)]}}
        cell = admin_panel._mailbox_cell(unsent, edited)
        self.assertIn("Earlier revision 2 is in Drafts", cell)
        self.assertIn("Nothing has been sent", cell)
        self.assertEqual(admin_panel._mailbox_cell(unsent, edited, logged=True), cell.replace("<br>Draft only. Nothing has been sent.", ""))

    def test_sent_copy_matching_two_drafts_marks_neither(self):
        other = "<rec-fedcba9876543210fedcba9876543210@campaign.example>"
        self.drafts_copy()
        self.drafts_copy(message_id=other)
        self.receipt("sent-65", "Sent", 65)
        out = md.sent_from_mail(self.project, [row(), row(queue_id="p" * 64, message_id=other)])
        self.assertEqual([r.get("sent_from_mail") for r in out], [None, None])

    def test_a_follow_up_with_the_same_subject_as_a_sent_letter_is_sent(self):
        # Live 12-19: the 12-11 letter (placed, sent as Sent 64) and the 12-19 follow-up (same To and subject) both
        # claimed the follow-up's Sent copy, so it stayed "Approved". A draft is sent once.
        later = "<rec-fedcba9876543210fedcba9876543210@campaign.example>"
        self.drafts_copy()
        self.drafts_copy(message_id=later)
        self.receipt("sent-64", "Sent", 64, internaldate="13-Dec-2026 08:09:28 -0800")
        self.receipt("sent-76", "Sent", 76, internaldate="19-Dec-2026 13:02:42 -0800")
        rows = [row(), row(queue_id="p" * 64, message_id=later, at="2026-12-19T20:53:32Z")]
        for order in (rows, rows[::-1]):
            out = {r["queue_id"][0]: r["sent_from_mail"]["uid"] for r in md.sent_from_mail(self.project, order)}
            self.assertEqual(out, {"q": 64, "p": 76})
        # Without the earlier Sent copy, the older letter is still open, so the one copy matches both: neither.
        os.unlink(Path(self.receipts, "sent-64.json"))
        self.assertEqual([r.get("sent_from_mail") for r in md.sent_from_mail(self.project, rows)], [None, None])

    def test_a_second_copy_of_the_older_letter_never_marks_the_unsent_follow_up(self):
        # Review RETURN on #2630: the older letter went out twice (the later copy keeps its Message-ID) and the
        # follow-up with the same To and subject was placed but never sent. The second copy is the older letter's.
        later = "<rec-fedcba9876543210fedcba9876543210@campaign.example>"
        self.drafts_copy()
        self.drafts_copy(message_id=later)
        self.receipt("sent-64", "Sent", 64, internaldate="13-Dec-2026 08:09:28 -0800")
        self.receipt("sent-76", "Sent", 76, message_id=MID, internaldate="19-Dec-2026 13:02:42 -0800")
        rows = [row(), row(queue_id="p" * 64, message_id=later, at="2026-12-19T20:53:32Z")]

        def uids(order):
            return {r["queue_id"][0]: (r.get("sent_from_mail") or {}).get("uid")
                    for r in md.sent_from_mail(self.project, order)}
        for order in (rows, rows[::-1]):
            self.assertEqual(uids(order), {"q": 64, "p": None})
        # The follow-up's own send after that still marks it.
        self.receipt("sent-77", "Sent", 77, internaldate="19-Dec-2026 13:10:00 -0800")
        self.assertEqual(uids(rows), {"q": 64, "p": 77})

    def test_without_our_drafts_copy_only_a_kept_message_id_counts(self):
        self.receipt("sent-65", "Sent", 65)
        self.assertNotIn("sent_from_mail", md.sent_from_mail(self.project, [row()])[0])
        self.receipt("sent-66", "Sent", 66, to="someone@else.example", subject="changed", message_id=MID)
        self.assertEqual(md.sent_from_mail(self.project, [row()])[0]["sent_from_mail"]["uid"], 66)

    def test_inbox_cannot_supply_a_missing_drafts_copy(self):
        self.receipt("inbox", "INBOX", 64, message_id=MID)
        self.receipt("sent", "Sent", 65)
        self.assertNotIn("sent_from_mail", md.sent_from_mail(self.project, [row()])[0])

    def test_superseded_and_failed_rows_are_never_marked(self):
        self.drafts_copy()
        self.receipt("sent-65", "Sent", 65)
        for state in ("superseded", "failed"):
            self.assertNotIn("sent_from_mail", md.sent_from_mail(self.project, [row(state=state)])[0])

    def test_missing_or_unreadable_history_changes_nothing(self):
        rows = [row()]
        Path(self.receipts, "bad.json").write_text("{not json")
        os.symlink("/etc/hostname", Path(self.receipts, "link.json"))
        self.assertIs(md.sent_from_mail(self.project, rows), rows)
        self.assertIs(md.sent_from_mail(os.path.join(self.project, "absent"), rows), rows)
        self.assertIsNone(md.sent_note(row()))

    def test_live_source_and_export_carry_it_and_every_page_says_sent(self):
        with md._Journal(self.project, True) as journal:
            journal.append([row()])
        self.drafts_copy()
        self.receipt("sent-65", "Sent", 65)
        live = console_snapshot.LiveSource(self.project).mail_drafts()
        self.assertEqual(live[0]["sent_from_mail"]["uid"], 65)
        self.assertEqual(console_export._model_mail_drafts(self.project, None)["rows"], live)
        draft = {"id": "q" * 64, "revision": 2, "status": "approved", "kind": "reply-extension",
                 "agency_id": "agency-1", "request_id": "req-1"}
        cell = admin_panel._mailbox_cell({"mail_drafts": {"state": "ok", "rows": live}}, draft)
        self.assertIn("Sent from your mail on Dec 13, 2026 at 8:09 AM.", cell)
        self.assertNotIn("Nothing has been sent", cell)
        source = mock.Mock()
        source.send_results.return_value = []
        source.mail_drafts.return_value = live
        self.assertEqual(receipt(source, draft), "Sent from your mail on Dec 13, 2026 at 8:09 AM.")
        self.assertEqual(console_review.approval_status(self.project, draft, source=source),
                         "Sent from your mail on Dec 13, 2026 at 8:09 AM.")
        self.assertEqual(console_review.delivery_context(source, draft)[0], False)
        source.mail_drafts.return_value = [row()]
        self.assertIn("Nothing has been sent", admin_panel._mailbox_cell(
            {"mail_drafts": {"state": "ok", "rows": [row()]}}, draft))
        self.assertIn("In your mail Drafts", receipt(source, draft))
        self.assertEqual(console_review.delivery_context(source, draft)[0], True)


if __name__ == "__main__":
    unittest.main()
