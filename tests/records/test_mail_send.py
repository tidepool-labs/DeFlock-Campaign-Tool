"""The record of sent letters is read as before, and only mail_send.py can send one, when letter_send.py says so."""
import ast
import contextlib
import io
import json
import re
import smtplib
import socket
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from campaign_tool.records import approval_queue as aq, draft_import as di, mail_drafts as md, mail_send as ms
from campaign_tool.records.outcomes import received_items
from tests.records import test_mail_drafts
from tests.records.test_draft_import import document
from tests.records.test_mail_drafts import Base, DOC

ENGINE = Path(ms.__file__).resolve().parent


class ResultsTests(Base):
    def setUp(self):
        super().setUp()
        self.log = self.project / "approvals" / ms.RESULTS

    def write(self, *rows):
        self.log.parent.mkdir(mode=0o700, exist_ok=True)
        self.log.write_text("".join(json.dumps(row) + "\n" for row in rows))

    def row(self, ident, revision, state, **extra):
        return {"schema": ms.SCHEMA, "at": "2026-11-05T12:00:00Z", "queue_id": ident, "revision": revision, "state": state, **extra}

    def test_the_last_row_of_each_letter_and_revision_counts(self):
        first, other = self.row("a", 1, "attempt"), self.row("b", 1, "refused", code="kill_switch")
        sent, newer = self.row("a", 1, "sent", message_id="<m@example.invalid>"), self.row("a", 2, "unknown")
        self.write(first, other, sent, newer)
        for strict in (False, True):
            self.assertEqual(ms.results(self.project, strict=strict), [sent, other, newer])

    def test_a_missing_log_is_empty_and_a_missing_project_is_refused_when_strict(self):
        with self.assertRaisesRegex(ms.MailSendError, "^approvals_missing$"):
            ms.results(self.project, strict=True)
        self.log.parent.mkdir(mode=0o700)
        self.assertEqual(ms.results(self.project, strict=True), [])
        self.assertEqual(ms.results(self.root / "nowhere"), [])
        with self.assertRaisesRegex(ms.MailSendError, "^send_io$"):
            ms.results(self.root / "nowhere", strict=True)

    def test_a_log_others_can_read_or_one_too_long_is_refused_when_strict(self):
        self.write(self.row("a", 1, "sent"))
        with mock.patch.object(ms, "MAX_RESULTS", 1), self.assertRaisesRegex(ms.MailSendError, "^send_results_invalid$"):
            ms.results(self.project, strict=True)
        self.log.chmod(0o644)
        self.assertEqual(ms.results(self.project), [])
        with self.assertRaisesRegex(ms.MailSendError, "^send_io$"):
            ms.results(self.project, strict=True)


class NothingSendsTests(Base):
    def test_one_module_of_the_records_engine_can_send_and_no_other_calls_it(self):
        found, callers, files = [], [], sorted(ENGINE.rglob("*.py"))
        for path in files:
            text = path.read_text(encoding="utf-8")
            if re.search(r"mail_send(\.| import .*\b)(send|main)\b|[\"']mail-send[\"']|letter_send( as |\.(run|deliver|main|_ask)\b)|letter_send import", text):
                callers.append(path.name)
            for node in ast.walk(ast.parse(text)):
                names = [a.name for a in node.names] if isinstance(node, (ast.Import, ast.ImportFrom)) else []
                names += [node.module or ""] if isinstance(node, ast.ImportFrom) else []
                if {name.rpartition(".")[2] for name in names} & {"smtplib", "outbox"}:
                    found.append(path.name)
        self.assertGreater(len(files), 100)
        self.assertEqual((found, callers), (["mail_send.py"], ["cli.py"]))  # cli.py: the command that the unit names

    def test_a_click_approval_goes_to_drafts_and_sends_nothing(self):
        path = self.root / "click-draft.json"
        path.write_text(json.dumps(document()), encoding="utf-8")
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(di.main(["--project", str(self.project), "--file", str(path), "--apply"]), 0)
        ident = json.loads(out.getvalue())["id"]
        claims = {"sub": "test", "email": "test@example.invalid", "iat": 123, "token_sha256": "a" * 64}
        with mock.patch.object(smtplib, "SMTP") as plain, mock.patch.object(smtplib, "SMTP_SSL") as tls:
            approved = aq.edit_and_click_approve(self.project, ident, "test via Access", document()["body"], claims,
                                                 expected_revision=0)
            self.assertEqual(approved["status"], "approved")
            self.assertEqual(self.place()["placed"], 1)
        plain.assert_not_called()
        tls.assert_not_called()
        self.assertEqual([p["queue_id"] for p in md.placements(self.project)], [ident])
        self.assertFalse((self.project / "approvals" / ms.RESULTS).exists())


class AudienceBoundaryTests(Base):
    NOW = datetime(2026, 11, 5, 12, tzinfo=timezone.utc)
    TARGET = "desk@office.invalid"
    SECOND = "clerk@office.invalid"
    OTHER = "extra@different.invalid"
    TEST = "test@sender.invalid"
    CONFIG = {"from_addr": "records@sender.invalid", "user": "records@sender.invalid", "test_recipient": TEST}

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.project = self.root / "project"
        self.ledger = self.project / "processing-v1" / "ledger.sqlite"
        self.project.mkdir(mode=0o700)
        guard = mock.patch.object(socket, "socket", side_effect=AssertionError("network"))
        guard.start()
        self.addCleanup(guard.stop)

    def imported(self, target, *more):
        doc = document()
        doc["envelope"]["to"] = [target, *more] if more else target
        return {**di.validate(doc), "id": "a" * 64, "revision": 2, "status": "approved", "approval_evidence": {"send": True}}

    def reply(self, reply_to=TARGET):
        mid = "<parent@office.invalid>"
        headers = f"From: {self.TARGET}\r\nReply-To: {reply_to}\r\nSubject: Reply\r\nMessage-ID: {mid}\r\n\r\n"
        with mock.patch.object(test_mail_drafts, "AGENCY_MID", mid):
            self.build_ledger(headers)
        return {**self.imported(self.TARGET), "kind": "reply-extension", "item_id": received_items.item_id(DOC), "evidence": {}}

    def deliver(self, row, *, mode="live", render=None, earlier=None):
        shown = earlier if earlier is not None else row
        digest = md.letter_digest(shown, md._thread_for(self.project, shown)[0])
        press = {"source_project_id": aq._project_id(self.project), "target_id": row["id"], "revision_seen": row["revision"],
                 "value": json.dumps({"mode": mode, "letter": digest, "mail": self.NOW.isoformat()}), "actor": "synthetic"}
        box = mock.Mock()
        box.select.return_value = "OK", [b"1"]
        box.uid.return_value = "OK", [b""]
        self.smtp = mock.Mock()
        self.smtp.noop.return_value = 250, b"OK"
        self.smtp.sendmail.return_value = {}
        self.imap_factory = mock.Mock(return_value=box)
        self.smtp_factory = mock.Mock(return_value=self.smtp)
        self.attempt_log = mock.Mock()
        self.hear = mock.Mock(return_value="GO")
        said = []
        original = md.build_message

        def build(row, thread, sender, *, now):
            raw = original(row, thread, sender, now=now)
            return render(raw) if render is not None and sender == self.CONFIG["from_addr"] else raw

        with (mock.patch.object(aq, "load_queue", return_value=[row]), mock.patch.object(ms, "_handed_over", return_value=False),
              mock.patch.object(md, "build_message", side_effect=build), mock.patch.object(ms.mail_poll, "_secret", return_value="fake"),
              mock.patch.object(ms, "_log", self.attempt_log), mock.patch.object(ms, "_keep_copy", return_value="SENT"),
              mock.patch.object(ms.ssl, "create_default_context")):
            self.assertEqual(md.letter_digest(shown, md._thread_for(self.project, shown)[0]), digest)
            try:
                ms.send(self.project, {"press": press, "due": True}, self.hear, said.append, config=self.CONFIG,
                        imap_factory=self.imap_factory, smtp_factory=self.smtp_factory, now=self.NOW)
            except ms.No as error:
                said.append("NO " + str(error))
        return said

    def assert_refused(self, row, **kwargs):
        self.assertEqual(self.deliver(row, **kwargs), ["NO changed"])
        for untouched in (self.imap_factory, self.smtp_factory, self.attempt_log, self.hear, self.smtp.sendmail):
            untouched.assert_not_called()

    def test_changed_final_target_or_role_is_refused_even_with_matching_review_digest(self):
        row = self.imported(self.TARGET)
        for replacement in (f"To: {self.OTHER}\r\n", f"Cc: {self.TARGET}\r\n"):
            with self.subTest(replacement=replacement):
                self.assert_refused(row, render=lambda raw: raw.replace(f"To: {self.TARGET}\r\n".encode(), replacement.encode(), 1))

    def test_test_mode_still_refuses_a_corrupt_letter(self):
        self.assert_refused(self.imported(self.TARGET), mode="test",
                            render=lambda raw: b"Bcc: " + self.OTHER.encode() + b"\r\n" + raw)

    def test_missing_current_import_verification_is_refused(self):
        row = self.imported(self.TARGET)
        self.assert_refused({**row, "evidence": {}}, earlier=row)

    def test_permissive_reply_with_an_ambiguous_source_is_refused(self):
        self.assert_refused(self.reply(f"{self.TARGET}, {self.OTHER}"))

    def test_matching_imported_envelope_and_test_override(self):
        row = self.imported(self.TARGET, self.SECOND)
        for mode, expected in (("live", [self.TARGET, self.SECOND]), ("test", [self.TEST])):
            with self.subTest(mode=mode):
                self.assertEqual(self.deliver(row, mode=mode), ["READY", "SENT"])
                self.assertEqual(self.smtp.sendmail.call_args.args[1], expected)
                if mode == "test":
                    self.assertNotIn(self.TARGET.encode(), self.smtp.sendmail.call_args.args[2])
                    self.attempt_log.assert_not_called()

    def test_matching_verified_reply(self):
        self.assertEqual(self.deliver(self.reply()), ["READY", "SENT"])
        self.assertEqual(self.smtp.sendmail.call_args.args[1], [self.TARGET])


if __name__ == "__main__":
    unittest.main()
