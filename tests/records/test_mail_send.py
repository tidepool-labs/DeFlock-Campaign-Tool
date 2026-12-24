"""The record of sent letters is read as before, and only mail_send.py can send one, when letter_send.py says so."""
import ast
import contextlib
import io
import json
import re
import smtplib
import unittest
from pathlib import Path
from unittest import mock

from campaign_tool.records import approval_queue as aq, draft_import as di, mail_drafts as md, mail_send as ms
from tests.records.test_draft_import import document
from tests.records.test_mail_drafts import Base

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


if __name__ == "__main__":
    unittest.main()
