"""The two halves of taking in mail, joined: `records mail-poll` downloads a mailbox, `records adopt-mail` saves that store.

A made-up mailbox (the stand-in of test_mail_poll) and a made-up project. No network, no real mailbox or credential.
"""
import argparse
import contextlib
import hashlib
import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from campaign_tool import cli as campaign_cli
from campaign_tool.records import mail_poll, project_init
from tests.records.test_mail_poll import ADDRESS, SYNTHETIC_CREDENTIAL, Box, message, notice

REPO = Path(__file__).resolve().parents[2]


def private(path, text):
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "w") as out:
        out.write(text)
    return path


class MailPollAdoptionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        campaign_cli.initialize(argparse.Namespace(name="Fictland Records", county="Fictland", state="ca"),
                                self.base / "campaign")
        project_init.init_project(self.base / "project", self.base / "campaign")
        self.root = self.base / "project" / "processing-v1"
        self.store = self.base / "store"
        password = private(self.base / "password", SYNTHETIC_CREDENTIAL + "\n")
        self.mail_config = private(self.base / "mail.json", json.dumps(
            {"host": "imap.example.invalid", "user": ADDRESS, "password_file": str(password)}))
        self.adoption_config = private(self.base / "adoption.json", json.dumps(
            {"schema": "mail-history-adoption-v1", "source": "mail-history", "adoption": "enabled",
             "disable_marker_sha256": None}))

    def poll(self, box):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = mail_poll.main(["--config", str(self.mail_config), "--store", str(self.store)], factory=box.factory)
        self.assertEqual(code, 0)
        return out.getvalue().strip()

    def adopt(self):
        done = subprocess.run([sys.executable, "-B", "-m", "campaign_tool.records", "adopt-mail", "--root", str(self.root),
                               "--mail-history", str(self.store / "mail-poll" / "mail"),
                               "--config", str(self.adoption_config), "--apply"],
                              cwd=REPO, capture_output=True, text=True, timeout=120)
        self.assertEqual((done.returncode, done.stderr), (0, ""), done.stdout)
        return json.loads(done.stdout)

    def rows(self, sql):
        with contextlib.closing(sqlite3.connect((self.root / "ledger.sqlite").as_uri() + "?mode=ro", uri=True)) as con:
            return con.execute(sql).fetchall()

    def saved(self):
        """Every row of the ledger, and name, bytes and mode of every file the two commands keep."""
        tables = [name for name, in self.rows("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
        files = {str(path.relative_to(self.base)): (path.stat().st_mode, path.read_bytes())
                 for folder in (self.store / "mail-poll" / "mail", self.store / "mail-poll" / "receipts", self.root)
                 for path in folder.rglob("*") if path.is_file() and ".sqlite" not in path.name}
        return {name: self.rows('SELECT * FROM "%s"' % name) for name in tables}, files

    def test_a_polled_mailbox_is_saved_once(self):
        mails = {1: message(1), 2: message(2, attachments=(("log.csv", b"day,searches\n1,2\n"),)), 3: notice(3)}
        box = Box(mails)
        self.assertEqual(self.poll(box), mail_poll.status_line(dict(new=2, already=0, conflict=0, notices=1, skipped=0)))
        report = self.adopt()
        self.assertEqual((report["adopted_messages"], report["adopted_attachments"], report["failures"]), (3, 2, {}))
        self.assertEqual(self.rows("SELECT account,folder,uidvalidity,uid,eml_sha256 FROM mail_messages ORDER BY uid"),
                         [("records-inbox", "INBOX", 7, uid, hashlib.sha256(raw).hexdigest())
                          for uid, raw in mails.items()])
        wanted = {hashlib.sha256(raw).hexdigest() for raw in (*mails.values(), b"%PDF-1.4 synthetic", b"day,searches\n1,2\n")}
        originals = self.rows("SELECT sha256,storage_path FROM originals")
        self.assertEqual({sha for sha, _ in originals}, wanted)
        for sha, path in originals:
            self.assertEqual(hashlib.sha256(Path(path).read_bytes()).hexdigest(), sha)

        before = self.saved()
        self.assertEqual(self.poll(box), mail_poll.status_line(dict(new=0, already=3, conflict=0, notices=0, skipped=0)))
        again = self.adopt()
        self.assertEqual((again["adopted_messages"], again["pending_messages"], again["already_adopted"]), (0, 0, 3))
        self.assertEqual(self.saved(), before)

    def test_only_the_new_mail_of_the_next_round_is_saved(self):
        box = Box({1: message(1)})
        self.poll(box)
        self.adopt()
        box.messages[2] = message(2)
        self.poll(box)
        report = self.adopt()
        self.assertEqual((report["adopted_messages"], report["already_adopted"]), (1, 1))
        self.assertEqual(self.rows("SELECT uid FROM mail_messages ORDER BY uid"), [(1,), (2,)])


if __name__ == "__main__":
    unittest.main()
