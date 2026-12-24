"""The container half of the sender alone: one look at one letter, in this process, with a made-up mailbox and mail server."""
import contextlib
import fcntl
import io
import json
import sqlite3
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from campaign_tool.records import approval_queue as aq, draft_import, mail_drafts as md, mail_poll, mail_preview, mail_send as ms
from campaign_tool.records.intake.imap_intake import IntakeError
from tests.records import test_draft_import, test_mail_filing
from tests.records.letter_container import Box, Smtp
from tests.records.letter_world import ACTOR, CLAIMS, NEW_CLAIMS, OFFICE, World
from tests.records.test_draft_import import document

NOW = datetime.now(timezone.utc)


def look(project, config, box, smtp, press, *, due=True, go="GO", now=None):
    """-> what the container half says, as the host would hear it."""
    said = []
    try:
        ms.send(str(project), {"press": press, "due": due}, lambda: go, said.append, config=config, imap_factory=box, smtp_factory=smtp,
                now=now or datetime.now(timezone.utc))
    except ms.No as no:
        said.append("NO " + str(no))
    return said


def tap(project, row, thread=None, *, mode="live", claims=CLAIMS, mail=6):
    return {"source_project_id": aq._project_id(project), "target_id": row["id"], "revision_seen": row["revision"], "actor": ACTOR,
            "value": json.dumps({"letter": md.letter_digest(row, thread), "claims": claims, "mode": mode,
                                 "mail": (NOW - timedelta(minutes=mail)).isoformat()})}


class Case(unittest.TestCase):
    def setUp(self):
        self.world = World()
        self.addCleanup(self.world.close)
        self.config, self.took = ms.load_config(self.world.project), []

    def look(self, press=None, how="ok", **kw):
        self.smtp = Smtp(how, lambda rcpt, raw: self.took.append((rcpt, raw)))
        return look(self.world.project, self.config, Box(self.world.root, how), self.smtp, press or tap(self.world.project, self.world.rows[0]), **kw)

    def inbox(self, *mails):
        Path(self.world.root, "inbox.json").write_text(json.dumps(mails))


class Looks(Case):
    def test_what_goes_out_is_what_is_kept_and_what_the_tap_named(self):
        self.assertEqual(self.look(), ["READY", "SENT"])
        (to, raw), = self.took
        self.assertEqual(to, [OFFICE])
        self.assertEqual(raw.decode(), "\n".join(self.world.file("copies")).replace("\n", "\r\n"))
        row, (placed,) = self.world.row(), md.placements(self.world.project)
        self.assertEqual((placed["folder"], placed["fingerprint"], placed["message_id"]),
                         ("Sent", md.fingerprint(raw), md.message_id(row["id"], row["revision"], "me@example.invalid")))
        self.assertIn(placed["message_id"], raw.decode())
        self.assertEqual(self.look(), ["NO already"])
        self.assertEqual(self.look(tap(self.world.project, self.world.rows[0], mode="test")), ["NO already"])
        aq.edit(self.world.project, row["id"], "lane", row["body"] + " More.")  # a new revision of a letter that went out
        self.assertEqual(self.look(tap(self.world.project, self.world.row())), ["NO already"])

    def test_the_look_before_the_hand_over_is_under_the_lock_of_the_record(self):
        def looked(project, ident):
            with ms._Dir(project) as other, self.assertRaises(BlockingIOError):
                fcntl.flock(other.dir_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        with mock.patch.object(ms, "_handed_over", looked), self.assertRaisesRegex(ms.No, "already"):
            ms._log(self.world.project, {"queue_id": self.world.ident, "revision": 0, "state": "attempt"}, NOW, first=True)

    def test_a_letter_with_draft_residue_does_not_go(self):
        with mock.patch.object(ms.draft_residue, "codes", return_value=["x"]):
            self.assertEqual(self.look(), ["NO changed"])

    def test_the_digest_is_exported_and_names_everything_the_agency_gets(self):
        row = self.world.rows[0]
        exported = mail_preview.review_context(self.world.project, row)["letter"]
        self.assertEqual(exported, json.loads(tap(self.world.project, row)["value"])["letter"])
        self.assertEqual(exported, md.letter_digest({**row, "revision": 7}, None))
        for field, value in (("to", "other@agency.example"), ("subject", "Other")):
            other = {**row, "evidence": {"envelope": {**row["evidence"]["envelope"], field: value}}}
            self.assertNotEqual(exported, md.letter_digest(other, None))
        self.assertNotEqual(exported, md.letter_digest({**row, "body": row["body"] + "."}, None))
        self.assertIsNone(mail_preview.review_context(self.world.project, {**row, "evidence": {}})["letter"])  # no address: never a tap

    def test_only_the_mark_or_the_revision_he_saw_goes_on(self):
        project, row = self.world.project, self.world.rows[0]
        self.assertEqual(self.look(due=False), ["READY"])
        self.assertEqual((self.world.file("mailbox"), self.world.row()["approval_evidence"]["send"]), ([], True))
        lines = self.world.files()
        self.assertEqual(self.look(tap(project, row, claims=NEW_CLAIMS), due=False), ["READY"])  # Cancel, a new sign-in, the old page
        self.assertEqual(self.world.files(), lines)
        aq.edit(project, row["id"], "lane", row["body"])
        self.assertEqual(self.look(due=False), ["NO changed"])
        aq.edit_and_click_approve(project, row["id"], ACTOR, row["body"], CLAIMS, expected_revision=3)
        self.assertEqual(self.look(), ["NO changed"])  # approved for Drafts
        self.assertEqual(self.took, [])

    def test_turned_down_edited_text_or_another_project(self):
        project, row = self.world.project, self.world.rows[0]
        press = tap(project, row)
        with self.assertRaisesRegex(ms.MailSendError, "project_mismatch"):
            self.look({**press, "source_project_id": "0" * 16})
        aq.edit(project, row["id"], "lane", "Other words.")
        self.assertEqual(self.look({**press, "revision_seen": 1}), ["NO changed"])
        aq.reject(project, row["id"], "lane", "no")
        self.assertEqual(self.look(tap(project, self.world.row())), ["NO changed"])
        self.assertEqual(self.look({**press, "target_id": "0" * 64}), ["NO changed"])

    def test_two_looks_at_once_the_second_approval_waits_a_minute(self):
        real, row = aq.load_queue, self.world.rows[0]

        def slow(project):
            rows = real(project)
            aq.edit_and_click_approve(project, row["id"], ACTOR, row["body"], CLAIMS, expected_revision=0, send=True)
            return rows
        with mock.patch.object(aq, "load_queue", slow):
            self.assertEqual(self.look(tap(self.world.project, row, claims=NEW_CLAIMS)), ["LATER"])
        self.assertEqual(self.look(tap(self.world.project, row, claims=NEW_CLAIMS)), ["READY", "SENT"])

    def test_anything_but_go_sends_nothing(self):
        for word in ("", "GO now", "STOP"):
            self.assertEqual(self.look(go=word), ["READY"])
        self.assertEqual((self.took, self.world.results()), ([], []))

    def test_go_is_awaited_for_30_seconds_and_then_the_sender_leaves(self):
        self.assertEqual(ms.GO_SECONDS, 30)
        with mock.patch.object(ms, "GO_SECONDS", 0.2), mock.patch.object(mail_poll, "default_connect", Box(self.world.root)), \
                mock.patch.object(ms.smtplib, "SMTP", Smtp(took=lambda *a: self.took.append(a))), contextlib.redirect_stdout(io.StringIO()) as out:
            order = io.StringIO(json.dumps({"press": tap(self.world.project, self.world.rows[0]), "due": True}) + "\n")
            with mock.patch.object(ms.sys, "stdin", order), mock.patch.object(ms.select, "select", side_effect=lambda r, w, x, t: ([], [], [])) as wait:
                self.assertEqual(ms.main(["--project", self.world.project]), 0)
        self.assertEqual((out.getvalue(), wait.call_args.args[3], self.took), ("READY\n", 0.2, []))


class NewMail(Case):
    def test_this_office_or_this_thread_since_the_mail_check(self):
        def at(minute):
            return (NOW - timedelta(minutes=minute)).isoformat()
        for held in (True, False):
            if held:
                self.world.case.own_letter_unfiled()
            for mails, code in (((["clerk@agency.example", at(7)], ["x@elsewhere.example", at(1)]), None),
                                ((["clerk@AGENCY.example".lower(), at(3)],), "NO new_mail")):  # also before the tap itself
                self.inbox(*mails)
                self.assertEqual(self.look(go=""), [code or ("LATER" if held else "READY")])
            if held:
                self.world.case.filed("park")

    def test_mail_filed_to_this_office_or_a_running_sync_is_never_sent_unread(self):
        self.world.case.own_letter_unfiled()
        self.world.case.filed("city")
        self.assertEqual(self.look(), ["LATER"])
        self.world.case.filed("park")
        self.world.case.sync["in_progress"] = True
        self.world.case.save()
        self.assertEqual(self.look(), ["LATER"])


class Server(Case):
    def test_one_of_two_addresses_taken_is_unknown(self):
        for how, state in (("one_of_two", "unknown"), ("rcpt", "failed"), ("ok", "sent")):
            smtp = Smtp(how)
            with contextlib.closing(smtp()):
                self.assertEqual(ms._hand_over(smtp, "me@example.invalid", ["a@x.example", "b@x.example"], b"Subject: x\r\n\r\nHi\r\n"), state)

    def test_one_sign_in_per_look_and_no_quit(self):
        self.assertEqual(self.look(how="auth"), ["NO sign_in"])
        self.assertEqual(self.smtp.seen, "EHLO STARTTLS EHLO AUTH AUTH".split())  # smtplib tries both methods offered
        self.look()
        self.assertNotIn("QUIT", self.smtp.seen)

    def test_a_placement_line_that_cannot_be_written_does_not_make_the_letter_unsent(self):
        with mock.patch.object(md._Journal, "append", side_effect=OSError("disk full")):
            self.assertEqual(self.look(), ["READY", "SENT nocopy"])


class Settings(Case):
    def test_four_fields_and_no_other(self):
        good = json.loads(Path(self.world.settings).read_text())
        self.assertEqual((self.config["user"], self.config["from_addr"]), ("me@example.invalid",) * 2)
        self.assertNotIn("synthetic-secret", json.dumps(self.config))
        for bad in ({"smtp_port": "587"}, {"smtp_port": True}, {"smtp_port": 0}, {"smtp_host": " "}, {"test_recipient": "me"}, {"enabled": True}):
            Path(self.world.settings).write_text(json.dumps({**good, **bad}))
            with self.assertRaises(ms.MailSendError, msg=bad):
                ms.load_config(self.world.project)
        for name in good:
            Path(self.world.settings).write_text(json.dumps({k: v for k, v in good.items() if k != name}))
            with self.assertRaises(ms.MailSendError, msg=name):
                ms.load_config(self.world.project)
        Path(self.world.settings).chmod(0o644)
        with self.assertRaises((mail_poll.Refused, IntakeError)):
            ms.load_config(self.world.project)

    def test_a_fault_is_silence_for_the_host_and_names_no_value(self):
        Path(self.world.root, "password").unlink()
        order = io.StringIO(json.dumps({"press": tap(self.world.project, self.world.rows[0]), "due": True}) + "\n")
        with mock.patch.object(ms.sys, "stdin", order), contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(ms.main(["--project", self.world.project]), 1)
        self.assertEqual(out.getvalue(), "")
        self.assertNotIn(self.world.root, err.getvalue())


class Thread(test_draft_import.ImportTests):
    """A letter that answers a message, over the mail history of the import tests."""

    def setUp(self):
        super().setUp()
        self.build_ledger()
        self.thread_envelope()
        self.row = self.imported()
        self.reply, _ = md._thread_for(self.project, self.row)
        patcher = mock.patch.object(aq, "_require_ask_review")
        patcher.start()
        self.addCleanup(patcher.stop)

    def look(self, *mails, **kw):
        (self.root / "inbox.json").write_text(json.dumps(mails))
        return look(self.project, self.config, Box(str(self.root)), mock.Mock(side_effect=AssertionError("mail server")),
                    tap(self.project, self.row, self.reply), **kw)

    def test_an_answer_in_the_thread_from_another_address(self):
        self.assertIsNotNone(self.reply)
        with self.assertRaisesRegex(AssertionError, "mail server"):  # nothing new: it goes on to the mail server
            self.look()
        self.assertEqual(self.look(["lawyer@elsewhere.example", NOW.isoformat(), self.reply["message_id"]]), ["NO new_mail"])

    def test_a_locked_mail_history_is_silence_not_changed(self):
        with mock.patch.object(md.store, "ledger", side_effect=sqlite3.OperationalError("database is locked")), \
                self.assertRaisesRegex(md.MailDraftError, "thread_provenance"):
            self.look()
        self.assertEqual(aq.load_queue(self.project)[0]["status"], "pending")


for name in [n for n in dir(Thread) if n.startswith("test_") and n not in vars(Thread)]:
    setattr(Thread, name, None)  # the import tests themselves run in their own file


class Timeline(test_mail_filing.Filing):
    def test_the_copy_in_sent_stands_on_the_timeline_of_its_request(self):
        doc = document()
        doc["envelope"].update(to="desk@agency.example", subject="Copy")
        row = aq.add_draft(self.project, **draft_import.validate(doc))
        sent_at = datetime(2026, 11, 6, 12, 0, 1, tzinfo=timezone.utc)
        with mock.patch.object(aq, "_require_ask_review"), mock.patch("smtplib.SMTP", Smtp):
            press = tap(self.project, row)
            self.assertEqual(look(self.project, self.config, Box(str(self.root)), Smtp(), press, now=sent_at), ["READY", "SENT"])
        placed, = md.placements(self.project)
        self.receipts("<unrelated@campaign.example>")
        path = self.history / "receipts" / "2.json"
        receipt = json.loads(path.read_text())
        receipt["headers"]["Message-ID"] = placed["message_id"]
        path.write_text(json.dumps(receipt))
        found, = md.sent_from_mail(self.project, [placed])
        self.assertEqual(found["sent_from_mail"]["folder"], "Sent")
        request, = self.project_run()["mail_filing"]["requests"]
        self.assertEqual((request["request_id"], request["sources"][0]["draft_id"]), ("req-1", row["id"]))


for name in [n for n in dir(Timeline) if n.startswith("test_") and n not in vars(Timeline)]:
    setattr(Timeline, name, None)


if __name__ == "__main__":
    unittest.main()
