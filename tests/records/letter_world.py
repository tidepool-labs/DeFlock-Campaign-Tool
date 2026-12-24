"""A made-up project with the real draft check, letters to one office, a console journal and a served copy, for the sender's tests."""
import contextlib
import fcntl
import io
import json
import multiprocessing
import os
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from campaign_tool.records import approval_queue as aq, console_apply, console_export, console_journal as cj
from campaign_tool.records import letter_send as ls, mail_drafts as md, mail_send as ms, writer_lease
from tests.records import test_ask_gate, test_ask_ledger
from tests.records.export_console import MEMORY
from tests.records.test_draft_import import document

CLAIMS = {"sub": "g", "email": "g@example.invalid", "iat": 1, "token_sha256": "a" * 64}
NEW_CLAIMS = {**CLAIMS, "iat": 2, "token_sha256": "b" * 64}
ACTOR, OFFICE, TEST = "g@example.invalid via Access", "custodian@agency.example", "test@example.invalid"
CANARIES = ("synthetic-secret", OFFICE, TEST, "disposal register", "Records follow-up")  # password, addresses, text, subject
fork = multiprocessing.get_context("fork")


def later(minute):
    return datetime.now(timezone.utc) + timedelta(minutes=minute)


@contextlib.contextmanager
def clock(minute):
    """The host half and its journal at ``minute`` after the tap."""
    shifted = type("Clock", (datetime,), {"now": classmethod(lambda cls, tz=None: later(minute))})
    with mock.patch.object(ls, "_now", lambda: later(minute)), mock.patch.object(cj, "datetime", shifted):
        yield


class Project(test_ask_gate.Review):
    """The fixture of the draft check with ``count`` letters, each with its review receipt."""

    def make(self, count, envelope):
        self.setUp()
        receipts, rows = {}, []
        for n in range(count):
            self.row = aq.add_draft(self.project, item_id="item-%d" % n, agency_id="city", request_id="A", kind=aq.CORRESPONDENCE,
                                    source_run_id="r%d" % n, body=test_ask_gate.BODY, evidence={"envelope": envelope})
            self.make_receipt()
            receipts[self.row["id"]] = self.receipt
            rows.append(self.row)
        test_ask_ledger.write(self.root / "draft-reviews.json", receipts)
        return rows

    def own_letter_unfiled(self):
        self.receipts.append({"folder": "Sent", "uidvalidity": 91, "uid": 7, "sha256": "9" * 64})
        self.sync["messages"], self.sync["folders"][0]["messages"] = 4, 3
        self.save()

    def filed(self, office):
        self.catalog["mail"]["9" * 64] = [dict(agency=office, request="B", date="2026-03-20", text="Dear office, thank you.")]
        self.save()


class World:
    def __init__(self, count=1, word="live"):
        with mock.patch.object(tempfile, "tempdir", MEMORY):
            self.case, self.tmp, self.log = Project("setUp"), tempfile.TemporaryDirectory(prefix="letter-"), io.StringIO()
            self.rows = self.case.make(count, document()["envelope"])
        self.project, self.ids, self.ident = str(self.case.project), [r["id"] for r in self.rows], self.rows[0]["id"]
        self.root = str(Path(self.tmp.name).resolve())
        self.j, self.lease, self.exports = os.path.join(self.root, "journal"), os.path.join(self.root, "writer.lease"), 0
        os.mkdir(self.j, 0o700)
        self.private(self.lease, "")
        self.private(self.root + "/password", "synthetic-secret\n")
        self.private(self.root + "/mail.json", json.dumps({"host": "imap.example.invalid", "user": "me@example.invalid", "folder": "Drafts",
                                                          "password_file": self.root + "/password"}))
        self.settings = self.project + "/approvals/send.json"
        self.private(self.settings, json.dumps({"smtp_host": "mail.example.invalid", "smtp_port": 587, "test_recipient": TEST,
                                                "imap_config": self.root + "/mail.json"}))
        self.switch(word)
        self.export()

    def close(self):
        """No password, address, subject or text in a line of ours, an answer or the log."""
        said = [line["value"] for line in cj.read(self.j) if line["action"] in cj.LETTER_ACTIONS] + self.file("answers") + [self.log.getvalue()]
        self.case.doCleanups()
        self.tmp.cleanup()
        assert not [c for c in CANARIES if c in "\n".join(said)], "CANARY"

    @staticmethod
    def private(path, text):
        with open(path, "w", opener=lambda p, flags: os.open(p, flags, 0o600)) as stream:
            stream.write(text)

    def switch(self, word):
        Path(self.j, "SEND-ON").unlink(missing_ok=True) if word is None else Path(self.j, "SEND-ON").write_text(word)

    def export(self):
        """The console serves a new copy: the queue as it is now, and the receipts of the hourly run."""
        self.exports += 1
        path = "%s/export-%d" % (self.root, self.exports)
        os.mkdir(path, 0o700)
        self.private(path + "/EXPORT.json", json.dumps(console_export._applied(self.project)))
        self.rows = [self.row(ident) for ident in self.ids]
        self.pin = SimpleNamespace(source_project_id=aq._project_id(self.project), run_id="run", name="export", path=path)

    def hourly(self):
        """The real decisions-apply over the whole journal, then a new copy. -> how each line ended"""
        with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()):
            assert console_apply.main(["--project", self.project, "--from-journal", self.j + "/" + cj.FILE]) == 0
        self.export()
        return [line.split(" ", 2)[2] for line in out.getvalue().splitlines()]

    def tap(self, minute=0, mode="live", *, ident=None, seen=None, claims=CLAIMS):
        """-> taken? The page is the last served copy; ``seen`` is what a page opened earlier would send."""
        row = next(r for r in self.rows if r["id"] == (ident or self.ident))
        value = {"letter": md.letter_digest(row, None), "claims": claims, "mode": mode, "mail": later(minute - 6).isoformat()}
        with clock(minute):
            return self.taken(ls.press, self.j, self.pin, ACTOR, row["id"], row["revision"], value,
                              seen=ls.last_line(cj.read(self.j), row["id"]) if seen is None else seen)

    def cancel(self, minute):
        with clock(minute):
            return self.taken(ls.cancel, self.j, self.pin, ACTOR, self.ident, ls.last_line(cj.read(self.j), self.ident))

    def choose(self, action, minute, check=None):
        """Another choice on the letter as the console, or a program, writes it."""
        body = {"reject": "not now", "edit": "Other words, please.", "approve": "no signature", "phone_approve": "{}",
                "edit_click_approve": json.dumps({"body": self.rows[0]["body"], "claims": CLAIMS})}[action]
        with clock(minute):
            return self.taken(cj.append, self.j, self.pin, ACTOR, "/approvals/" + action, action, self.ident, self.rows[0]["revision"], body, check=check)

    @staticmethod
    def taken(call, *args, **kw):
        try:
            return bool(call(*args, **kw))
        except cj.JournalError:
            return False

    def tick(self, minute, how="ok", *, before_line=None, dies=None):
        """One start of the timer. ``before_line`` runs between READY and the lock; ``dies``: "after_line" or "after_go"."""
        append, ask = cj.append, ls._ask

        def slow(*args, **kw):
            line = args[4] == ls.SENDING
            if line and before_line:
                before_line()
            done = append(*args, **kw)
            if line and dies == "after_line":
                os._exit(9)
            return done

        def last(child, line):
            if line == "GO" and dies == "after_go":
                child.stdin.write(b"GO\n")
                child.stdin.flush()
                os._exit(9)
            return ask(child, line)
        with clock(minute), mock.patch.object(cj, "append", slow), mock.patch.object(ls, "_ask", last), contextlib.redirect_stdout(self.log):
            assert ls.main(["--decisions-dir", self.j, "--", "env", "RECORDS_WRITER_LEASE=" + self.lease, sys.executable, "-B", "-m",
                            "tests.records.letter_container", self.project, self.root, how, str(minute)]) == 0

    def aside(self, call, *args, **kw):
        """The same in a process of its own."""
        job = fork.Process(target=call, args=args, kwargs=kw)
        job.start()
        return job

    def settle(self):
        """A container half whose host half died goes on alone: wait until it holds the writer lease no more."""
        while True:
            with contextlib.suppress(writer_lease.LeaseError):
                return os.close(writer_lease._take(self.lease, fcntl.LOCK_EX))
            time.sleep(0.02)

    def state(self, minute, ident=None):
        letter = ls.letters(cj.read(self.j), self.pin.source_project_id, later(minute)).get(ident or self.ident, {})
        return " ".join(filter(None, (letter.get("state", "ready"), letter.get("code"))))

    def row(self, ident=None):
        return next(r for r in aq.load_queue(self.project) if r["id"] == (ident or self.ident))

    def lines(self):
        return [line["action"] for line in cj.read(self.j)]

    def file(self, name):
        path = Path(self.root, name)
        return path.read_text().splitlines() if path.exists() else []

    def mails(self):
        """[(addresses, message)] the mail server took."""
        return [tuple(json.loads(line)) for line in self.file("outbox")]

    def results(self, ident=None):
        return [r["state"] for r in ms.results(self.project) if r["queue_id"] == (ident or self.ident)]

    def files(self):
        """What a refused choice must leave byte for byte as it was."""
        return [Path(p).read_bytes() for p in (self.j + "/" + cj.FILE, self.project + "/approvals/queue.jsonl") if os.path.exists(p)]

