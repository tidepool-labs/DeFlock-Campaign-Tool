"""console_snapshot.Delivery: one answer to "was this letter sent, and is it in Drafts?", and the pages that ask it."""
import re
import unittest
from pathlib import Path
from unittest import mock

from campaign_tool.records import console_home, console_page_approve, console_page_drafts, console_review, console_snapshot
from campaign_tool.records.mail_drafts import MailDraftError
from campaign_tool.records.mail_send import MailSendError

LETTER = {"id": "q", "revision": 2, "status": "approved", "kind": "reply-extension", "agency_id": "alpha-pd"}
MAIL = {"folder": "Sent", "uid": 7, "at": "2026-12-21T19:05:00Z"}
ALREADY = "This letter, or an earlier version of it, was already sent. Check Draft history before sending again."
UNCHECKED = "Approved. We could not check whether it is in your mail Drafts."


def entry(state, revision=2, ident="q", **extra):
    return {"queue_id": ident, "revision": revision, "state": state, "at": "2026-12-20T18:00:00Z", **extra}


def source(sends=(), copies=()):
    """Each history is a list of rows, or the error that reading it raises."""
    return mock.Mock(**{name + ".side_effect": rows if isinstance(rows, Exception) else lambda rows=rows: rows
                        for name, rows in (("send_results", sends), ("mail_drafts", copies))})


def drafts_row(histories):
    return console_page_drafts._mark_sent([{"id": "q", "revision": 2, "state": "approved"}], histories)[0].get("sent")


def home(histories, rows=(LETTER,)):
    state = console_home.in_drafts_model({"queue": {"state": "ok", "rows": list(rows)}}, histories)
    return len(state["rows"]) if state["state"] == "ok" else state["code"]


class LetterDelivery(unittest.TestCase):
    def test_approve_says_that_an_older_version_went_out_from_his_own_mail(self):
        mailed = entry("placed", 1, sent_from_mail=MAIL)
        for newer in ([], [entry("placed")], [entry("failed")]):
            with self.subTest(newer=newer):
                histories = source([], [mailed, *newer])
                self.assertEqual(console_page_approve.receipt(histories, LETTER), ALREADY)
                self.assertTrue(console_review.delivery_context(histories, LETTER)[1].startswith("Already sent from your mail."))
                self.assertEqual((drafts_row(histories), home(histories)), ("Sent from your mail", 0))
        self.assertEqual(console_page_approve.receipt(source([], [dict(mailed, revision=2)]), LETTER),
                         "Sent from your mail on Dec 21, 2026 at 11:05 AM.")  # this version: his mail's own words
        unclear = source([entry("attempt")], [mailed])  # an open attempt of this version comes first, as before
        self.assertIn("We do not know yet whether this letter was sent.", console_page_approve.receipt(unclear, LETTER))

    def test_a_history_that_cannot_be_read_never_says_not_sent(self):
        bare = {k: v for k, v in entry("sent").items() if k != "revision"}
        cases = [  # sends, copies, what Approve says; the letter's page fails, Draft history keeps its words, Home cannot tell
            (MailSendError("console_model_missing"), [], UNCHECKED), ([], MailDraftError("console_model_invalid"), UNCHECKED),
            ([entry("sent")], MailDraftError("console_model_missing"), ALREADY),
            ([entry("attempt")], MailDraftError("console_model_missing"), "We do not know yet whether this letter was sent."),
            ([bare], [], ALREADY), ([entry("sent", "2")], [], ALREADY), ([entry(None)], [], "We do not know yet whether"),
            ([], [{"queue_id": "q", "state": "placed"}, entry("placed")], UNCHECKED), ([], [entry("placed", "2")], "We do not know yet"),
            ([], [{"queue_id": "q", "revision": 2}, entry("placed")], UNCHECKED), (["text"], [], UNCHECKED), ([{}], [], UNCHECKED)]
        for sends, copies, said in cases:
            with self.subTest(sends=sends, copies=copies):
                histories = source(sends, copies)
                self.assertIn(said, console_page_approve.receipt(histories, LETTER))
                with self.assertRaises((MailSendError, MailDraftError, ValueError, KeyError, TypeError)):
                    console_review.delivery_context(histories, LETTER)
                self.assertEqual((drafts_row(histories), home(histories)), (None, "in_drafts_unreadable"))
                if isinstance(sends, Exception) or isinstance(copies, Exception):  # said even while no letter is approved
                    self.assertEqual(home(histories, []), "in_drafts_unreadable")
        refused = {"queue_id": "q", "state": "refused"}  # refused before the letter was read: no version, and nothing went out
        self.assertEqual(home(source([refused], [entry("placed")])), 1)

    def test_a_broken_row_of_another_letter_stops_the_pages_that_it_stopped(self):
        """The letter's page and Home ask the whole Drafts history; Approve and Draft history never looked at another letter's rows."""
        broken = {"queue_id": "other", "state": "placed"}
        for copies in ([entry("placed"), broken], [broken, entry("placed")], [broken]):
            with self.subTest(copies=copies):
                histories = source([], copies)
                with self.assertRaises(KeyError):
                    console_review.approval_status(LETTER, histories)
                self.assertEqual(home(histories), "in_drafts_unreadable")
                self.assertEqual(console_review.delivery_context(histories, LETTER)[0], True)
        self.assertIn("In your Drafts. Send it when ready.",
                      console_page_approve.receipt(source([], [entry("placed"), broken]), LETTER))
        self.assertEqual(drafts_row(source([], [entry("placed", sent_from_mail=MAIL), broken])), "Sent from your mail")

    def test_a_copy_with_an_unknown_end_is_not_offered(self):
        histories = source([], [entry("moved", 1), entry("placed")])
        self.assertEqual((console_review.delivery_context(histories, LETTER), home(histories)), (
            (False, "We cannot tell what happened to the copy in your mailbox. Check it before you change this draft."), 0))

    def test_a_history_that_broke_off_is_not_taken_for_a_whole_one(self):
        mail = console_snapshot.Delivery(source([entry("sent"), {}]), LETTER)
        for _ in range(2):
            with self.assertRaises(KeyError):
                mail.sent

    def test_a_list_goes_through_each_history_once(self):
        class Rows(list):
            passes = 0

            def __iter__(self):
                Rows.passes += 1
                return super().__iter__()
            __reversed__ = __iter__
        letters = [dict(LETTER, id="%064x" % n, state="approved") for n in range(200)]
        histories = source(Rows(entry("failed", ident=r["id"]) for r in letters), Rows(entry("placed", ident=r["id"]) for r in letters))
        for ask in (lambda: self.assertEqual(home(histories, letters), 200), lambda: console_page_drafts._mark_sent(letters, histories)):
            Rows.passes = 0
            ask()
            self.assertEqual(Rows.passes, 2)

    def test_no_other_module_reads_the_histories(self):
        """Each of the others asks another question: every send (Calendar), the newest copy of all (Settings), what the button may still do
        (letter_send), one exact version (denials, also from the project's own log), one export against its manifest (golive)."""
        found = {path.name for path in Path(console_snapshot.__file__).parent.glob("*.py")
                 if re.search(r"\.(send_results|mail_drafts)\(", path.read_text(encoding="utf-8"))}
        self.assertEqual(found, {"console_snapshot.py", "console_calendar.py", "console_settings.py", "letter_send.py",
                                 "denial_log.py", "golive_followup_join.py"})


if __name__ == "__main__":
    unittest.main()
