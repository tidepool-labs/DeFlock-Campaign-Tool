"""From a saved mail export to the ledger: what `records adopt-mail` writes and reports, compared with a stored result.

A change that is meant to keep behaviour leaves tests/records/mail_path_parity.txt as it is. A change that is meant to
alter the result writes it again and shows the difference in the same pull request:

    python3 -B -m tests.records.test_mail_path_parity --write

Two synthetic projects. "all" holds every kind of message that is saved or is a reported gap. "refused" holds mail that a save
would refuse: quarantined, or not what its receipt says. Until AGE-8009 the dry run called it eligible and every apply started
a run for it; now it is a blocking gap from the start, and an apply for it alone writes nothing.

How to read the stored result: each line is project, step, what. "+" is a row or file that the step added, "-" one that it
removed or changed, "13 x" that many equal ones. A long row has one line per JSON column, all with the start of its id.
JSON text is shown as data; "spaced" marks one that was not written in the compact form, because old rows are compared as text.
"message" lines say what became of each message, at first and whenever that changes; its code is in the report of the step.
Values that differ from run to run are masked by field name (VARIES, "table field" where only that table's varies), never by
what they look like. A new time or id in the output therefore fails the test until somebody names it here. Hashes are cut to
eight characters: enough to see a change, and the secret scan does not take them for keys. No mailbox or network is used.
"""
import base64
from collections import Counter
import contextlib
import difflib
from email import message_from_bytes, policy
import hashlib
import importlib
import io
import json
from pathlib import Path
import re
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock

from campaign_tool.records import mail_adoption
from campaign_tool.records.intake import eml_export
from campaign_tool.records.ledger import store
from campaign_tool.records.run import Pipeline
from tests.records import native_msg_fixtures
from tests.records.mail_fixture import PDFS, legacy_export, private_dirs

STORED = Path(__file__).with_name("mail_path_parity.txt")
VARIES = frozenset((
    # the clock
    "acquired_at", "created_at", "created_at_tz", "ended_at", "expires_at", "first_seen_at", "leased_at", "started_at", "updated_at",
    # random ids, the version and hash of our code, and hashes of content that holds one of these, the clock or a folder
    "run_id", "claim_id", "code_sha256", "engine_version", "content_sha256", "profile_id", "profile_sha256",
    "receipts sha256", "receipts path", "stage_artifacts sha256", "stage_attempts id", "stage_attempts receipt_sha256",
    "stage_events receipt_sha256", "stage_state receipt_sha256", "stage_transitions receipt_sha256",
    "stage_validation_authority receipt_sha256",
    # the size of a backup, which holds the paths of this folder; 0 is shown, because it says that there was none
    "backup_bytes"))
# Rows that the stage controller writes alike for every original: shown once, with their number instead of the original.
# Which original was accepted is in the tables "receipts" and "stage_artifacts".
ALIKE = frozenset(("stage_attempts", "stage_claims", "stage_content", "stage_events", "stage_state", "stage_transitions",
                   "stage_validation_authority", "work_leases"))
ORIGINAL = frozenset(("original", "original_sha256", "subject_sha256", "item_key", "sequence", "event_sequence"))
# Every name and word that a report may hold. A new gap code or counter is added here by the change that brings it.
REPORT_WORDS = frozenset("""
    adopted_attachments adopted_messages after already_adopted ambiguous_inline_body_part apply attachments backup_bytes
    coded_gap_attachments coded_gap_messages coded_gaps delivery_status_report dry-run duplicate_receipt_identity
    eligible_new_messages enabled failures gaps gate identity_conflicts identity_original_blob_changed incomplete_messages
    incomplete_receipt invalid_receipt_file mail-history mail_wire_receipt_mismatch marker_present marker_sha256 mode
    new_attachments new_messages open original_scope_unresolved pending_attachments pending_messages quarantined_hash
    quarantined_path receipts resumed_messages rfc822_missing_receipt run_id source source_hash_mismatch stage_or_input_rejected state
    unaccepted_coded_gaps unfinalized_runs unlisted_mime_attachment unsupported_rfc822_part""".split())
ACCOUNT = "fixture-account"
AGENCY, OURS, GONE = "clerk.roe@agency.example.invalid", "organizer@campaign.example.invalid", "gone@agency.example.invalid"


def part(kind, body, name=None):
    """One MIME part. A file is sent as base64."""
    head = "Content-Type: %s\r\n" % kind + ('Content-Disposition: attachment; filename="%s"\r\n' % name if name else "")
    if kind.startswith("application/"):
        head, body = head + "Content-Transfer-Encoding: base64\r\n", base64.b64encode(body)
    return head.encode() + b"\r\n" + body + b"\r\n"


def text(words):
    return part("text/plain; charset=utf-8", words.encode())


def pdf(letter, name):
    return part("application/pdf", PDFS[letter], name)


def mail(subject, *parts, sender=AGENCY, to=OURS, kind="multipart/mixed"):
    """One message, written by hand so that no Python version folds or encodes it differently."""
    edge = subject.replace(" ", "-")
    head = ('From: %s\r\nTo: %s\r\nSubject: Synthetic %s\r\nDate: Fri, 02 Jan 2026 03:04:05 +0000\r\nMessage-ID: <%s@parity.example.invalid>\r\n'
            'MIME-Version: 1.0\r\nContent-Type: %s; boundary="%s"\r\n\r\n' % (sender, to, subject, edge, kind, edge)).encode()
    return head + b"".join(b"--%s\r\n%s" % (edge.encode(), item) for item in parts) + b"--%s--\r\n" % edge.encode()


LETTER = mail("own letter", text("Synthetic request."), sender=OURS, to=GONE)


def bounce(subject):
    """A mail server's report that LETTER did not arrive."""
    status = "Reporting-MTA: dns;relay.example.invalid\r\n\r\nFinal-Recipient: rfc822;%s\r\nAction: failed\r\nStatus: 5.1.10\r\n" % GONE
    return mail(subject, text("Delivery has failed."), part("message/delivery-status", status.encode()), part("message/rfc822", LETTER),
                sender="postmaster@relay.example.invalid", kind="multipart/report; report-type=delivery-status")


class Project:
    """A records project as adopt-mail finds it: an empty ledger, a mail export and an adoption setting."""

    def __init__(self, base, name):
        self.name, self.base = name, Path(base).resolve() / name
        self.base.mkdir(mode=0o700)
        self.root = Pipeline(self.base / "processing").root.path
        self.export, self.setting = self.base / "saved mail", self.base / "adoption.json"
        private_dirs(self.base, "saved mail/receipts")
        eml_export._ensure_private(self.setting, json.dumps({"schema": mail_adoption.CONFIG_SCHEMA, "source": "mail-history",
                                                             "adoption": "enabled", "disable_marker_sha256": None}).encode())
        self.messages, self.outcomes, self.printed, self.found = {}, {}, [], []
        # Two texts that depend on the temporary folder: its name, and the hash of two paths that is part of the validator id.
        folders = json.dumps([str(self.root / "ledger.sqlite"), str(self.root / "intake")], separators=(",", ":"))
        self.names = {hashlib.sha256(folders.encode()).hexdigest(): "<folders>", str(self.base): "<base>"}

    def receive(self, name, raw, folder="Records", receipt="plain"):
        """Put a message into the export and return its receipt. "plain" lists the parts of the message; "wire" and "msg" are
        the receipts of our own exporter, which name every nested part."""
        uid = len(self.messages) + 1
        if receipt == "plain":
            path, value = legacy_export(self.export, uid=uid, folder=folder, message=(message_from_bytes(raw, policy=policy.default), raw))
        else:
            made = eml_export.export_message(raw, mail_root=self.export, account=ACCOUNT, mailbox=folder, uidvalidity=900, uid=uid,
                                             original_format="msg" if receipt == "msg" else "eml").read_bytes()
            path, value = self.export / "receipts" / ("wire-%d.json" % uid), json.loads(made)
            eml_export._ensure_private(path, made)
        self.messages[name] = (folder, uid, raw, path, value)
        return value

    def rewrite(self, name, **changes):
        """Change fields in the receipt of a message."""
        path, value = self.messages[name][3:]
        path.write_text(json.dumps(dict(value, **changes)), encoding="utf-8")

    def add_receipt(self, name, data):
        eml_export._ensure_private(self.export / "receipts" / name, data)

    @staticmethod
    def spoil(path):
        """Change one letter in a file."""
        path.chmod(0o600)
        path.write_bytes(path.read_bytes().replace(b"Synthetic", b"synthetic", 1))
        path.chmod(0o400)

    def declare(self, item):
        """An original that the ledger knows from an old import, without a copy of its bytes."""
        with store.ledger(self.root / "ledger.sqlite") as con:
            con.execute("INSERT INTO originals VALUES(?,?,NULL,'2026-01-01T00:00:00+00:00','unresolved','unresolved',NULL,'captured','eml','{}')",
                        (item["sha256"], item["bytes"]))
            con.commit()

    def quarantine(self, path="", sha=""):
        with contextlib.closing(sqlite3.connect(self.root / "intake/intake.sqlite")) as con, con:
            con.execute("INSERT INTO scope_exclusions VALUES(?,?,'unrelated_personal_record','2026-01-01T00:00:00+00:00')", (str(path), sha))

    def step(self, name, *flags):
        """Run the command as the records run does and note its exit code, its report and everything it changed."""
        out, before, databases = io.StringIO(), self.state(), self.databases()
        argv = ["adopt-mail", "--root", str(self.root), "--mail-history", str(self.export), "--config", str(self.setting), *flags]
        with mock.patch.object(sys, "argv", argv), contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = mail_adoption.main()
        self.printed.append(out.getvalue())
        after, now = self.state(), self.databases()
        with self.connect("ledger.sqlite") as db:
            saved = {(row["folder"], row["uid"]) for row in db.execute("SELECT folder,uid FROM mail_messages")}
        with self.connect("intake/intake.sqlite") as db:
            catalog = {table: db.execute('SELECT count(*) FROM "%s"' % table).fetchone()[0]
                       for (table,) in db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        lines = ["exit code %d" % code, "databases written %s" % json.dumps([name for name in now if now[name] != databases[name]]),
                 "rows in intake.sqlite %s" % json.dumps({table: count for table, count in sorted(catalog.items()) if count})]
        lines += ["report %s %s" % line for line in pieces("", json.loads(out.getvalue()), self.names)]
        outcomes = {kind: "saved" if (folder, uid) in saved else "not saved" for kind, (folder, uid, *_) in self.messages.items()}
        lines += ["message %s, sha256 %s: %s" % (kind, hashlib.sha256(self.messages[kind][2]).hexdigest()[:8], outcome)
                  for kind, outcome in outcomes.items() if outcome != self.outcomes.get(kind)]
        self.outcomes = outcomes
        for sign, rows in (("+", after - before), ("-", before - after)):
            lines += ["%s %s%s" % (sign, "%d x " % count if count > 1 else "", line) for line, count in rows.items()]
        self.found += ["%s, %s: %s" % (self.name, name, line) for line in lines]

    @contextlib.contextmanager
    def connect(self, name):
        """Read a database without creating a file beside it."""
        with contextlib.closing(sqlite3.connect((self.root / name).as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
            db.row_factory = sqlite3.Row
            yield db

    def databases(self):
        return {name: (self.root / name).read_bytes() for name in ("ledger.sqlite", "intake/intake.sqlite")}

    def state(self):
        """Every row of the ledger and every file of the project, as counted lines."""
        found = Counter()
        with self.connect("ledger.sqlite") as db:
            for (table,) in db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall():
                for row in db.execute('SELECT * FROM "%s"' % table):
                    found.update("%s %s" % line for line in pieces(table, dict(row), self.names))
        for path in self.root.rglob("*"):
            name = re.sub("^backups/mail-history-[0-9a-f]{32}", "backups/<run_id>", str(path.relative_to(self.root)))
            if name.startswith("backups/") and name.endswith(("-shm", "-wal")):
                continue  # left by the look at the copy; which of them is up to SQLite
            if path.is_dir():
                found["folder %s, mode %o" % (name, path.stat().st_mode & 0o777)] += 1
            else:
                data = "" if ".sqlite" in path.name or name == "backups/<run_id>/manifest.json" else ", %d bytes, sha256 %s" % (path.stat().st_size, hashlib.sha256(path.read_bytes()).hexdigest())
                found[short("file %s, mode %o%s" % (name, path.stat().st_mode & 0o777, data))] += 1
        return found

    def private(self):
        """Every subject, address, file name and path of this project."""
        found = {ACCOUNT, str(self.base), self.export.name, "Synthetic outer", "Synthetic embedded", "embedded.msg"}
        for folder, _, raw, path, receipt in self.messages.values():
            found |= {folder, path.name}
            for item in [receipt["original_eml"], *receipt["attachments"]]:
                found |= {item["path"], item.get("filename"), item.get("original_filename")}
            for item in message_from_bytes(raw).walk():
                found |= {item["Subject"], item["From"], item["To"], item["Message-ID"], item.get_filename()}
        return found - {None}


def short(line):
    return re.sub(r"\b([0-9a-f]{8})[0-9a-f]{24,}\b", r"\1", line)


def pieces(table, row, names):
    """(label, value) of one row, or of a report if there is no table. A long row is cut at its JSON columns."""
    def masked(key, value):
        if value not in (None, 0) and (key in VARIES or "%s %s" % (table, key) in VARIES or table in ALIKE and key in ORIGINAL):
            return "<%s>" % key
        value = value.decode() if isinstance(value, bytes) else value
        if isinstance(value, str) and value[:1] in ("{", "["):
            with contextlib.suppress(ValueError):
                written, value = value, json.loads(value)
                if written != json.dumps(value, sort_keys=True, separators=(",", ":")):
                    value = {"spaced": value}
        if isinstance(value, dict):
            return {name: masked(name, item) for name, item in value.items()}
        return [masked(None, item) for item in value] if isinstance(value, list) else value

    def line(value):
        written = json.dumps(value, sort_keys=True, ensure_ascii=False)
        for name, shown in names.items():
            written = written.replace(name, shown)
        return short(written)
    row = masked(None, row)
    if not table:
        return [(key, line(value)) for key, value in row.items()]
    if len(line(row)) < 600:
        return [(table, line(row))]
    known = {**row, **row.get("payload", {}).get("spaced", {})}
    label = "%s %s" % (table, next((known[key][:8] for key in ("id", "subject_sha256", "original_sha256", "sha256") if key in known), "-"))
    nested = {key: value for key, value in row.items() if isinstance(value, (dict, list))}
    return [(label, line({key: value for key, value in row.items() if key not in nested}))] + [
        ("%s %s" % (label, key), line(value)) for key, value in nested.items()]


def every_kind(base):
    """Mail that is saved, and mail and receipts that are reported gaps from the dry run on."""
    project = Project(base, "all")
    scan = mail("scan inside", text("Inside."), pdf("D", "scan.pdf"))
    same = mail("same bytes", text("Same."), pdf("C", "map.pdf"), pdf("C", "map again.pdf"))
    outlook = native_msg_fixtures.message(embedded=True, attachment=scan)
    listed = bounce("bounce listed")
    project.receive("plain mail", mail("plain", text("Nothing attached.")))
    project.receive("two attachments", mail("two files", text("Two."), pdf("A", "policy.pdf"), pdf("B", "log.pdf")))
    project.rewrite("two attachments", internaldate="02-Jan-2026 03:04:05 +0000")  # as the live exporter writes it: no received date in the ledger
    project.receive("same bytes twice in one mail, first folder", same)
    project.receive("same bytes twice in one mail, second folder", same, folder="Archive")
    project.receive("nested mail, attached file", mail("nested file", text("File."), part("application/octet-stream", scan, "nested.eml")), receipt="wire")
    project.receive("nested mail, forwarded", mail("nested forward", text("Forward."), part("message/rfc822", scan)), receipt="wire")
    project.receive("nested mail, plain receipt", mail("nested plain", text("Forward."), part("message/rfc822", scan)))
    project.receive(".msg as the message", outlook, receipt="msg")
    project.receive(".msg as an attachment", mail("outlook", text("Item."), part("application/vnd.ms-outlook", outlook, "item.msg")), receipt="wire")
    project.receive("our letter in Sent", LETTER, folder="Sent")
    project.receive("bounce of our letter, listed", listed)
    project.receive("bounce of our letter, not listed", bounce("bounce not listed"))
    project.declare(project.receive("unresolved original", mail("unresolved", text("Known before.")))["original_eml"])
    project.declare(project.receive("unresolved attachment", mail("unresolved file", text("File known before."), pdf("E", "old.pdf")))["attachments"][0])
    first = project.messages["plain mail"][4]
    project.add_receipt("zz-duplicate.json", json.dumps(dict(first, internaldate="2026-02-02T03:04:05Z")).encode())
    project.add_receipt("damaged.json", json.dumps(first).encode()[:-20])
    project.add_receipt("unfinished.json", json.dumps(dict(first, complete=False)).encode())
    with mock.patch.object(mail_adoption, "REVIEWED_DELIVERY_REPORTS", frozenset((hashlib.sha256(listed).hexdigest(),))):
        project.step("1 dry run")
        project.step("2 first apply", "--apply")
        project.step("3 apply without news", "--apply")
        project.receive("one more message", mail("late", text("One more."), pdf("A", "policy.pdf")))
        project.step("4 apply with one more", "--apply")
        project.messages["bounce of our letter, not listed"][3].unlink()
        project.step("5 dry run without the bounce that is not listed")
        for name in ("zz-duplicate.json", "damaged.json", "unfinished.json"):
            (project.export / "receipts" / name).unlink()
        project.step("6 dry run with accepted gaps only")
    return project


def refused(base):
    """Mail that a save would refuse, which the dry run says, beside one message that is saved all the same."""
    project = Project(base, "refused")

    def receive(name, letter, inside=None):
        raw = mail(name, text("Refused."), pdf(letter, letter + " file.pdf"))
        if inside:
            raw = mail(name + " outside", text("Refused."), part(inside, raw, "inside.eml" if inside != "message/rfc822" else None))
        return project.receive(name, raw, receipt="wire" if inside else "plain")
    good = receive("good mail", "A")
    project.quarantine(sha=receive("quarantined hash", "B")["attachments"][0]["sha256"])
    project.quarantine(path=project.export / receive("quarantined path", "C")["original_eml"]["path"])
    project.quarantine(path=receive("quarantined relative path", "D")["attachments"][0]["path"])
    for name, letter, inside in (("receipt without the attachment", "E", None), ("receipt without a part of the forwarded mail", "F", "message/rfc822"),
                                 ("receipt without a part of the attached mail", "I", "application/octet-stream")):
        project.rewrite(name, attachments=receive(name, letter, inside)["attachments"][:-1])
    project.spoil(project.export / receive("changed attachment file", "G")["attachments"][0]["path"])
    project.spoil(project.export / receive("changed message file", "H")["original_eml"]["path"])
    project.step("1 dry run")
    project.step("2 first apply", "--apply")
    project.quarantine(sha=good["original_eml"]["sha256"])
    project.step("3 apply after the saved mail was quarantined", "--apply")
    project.spoil(project.root / "intake/blobs" / good["attachments"][0]["sha256"])
    project.step("4 dry run after a stored copy was changed")
    return project


def projects():
    with tempfile.TemporaryDirectory() as directory:
        return every_kind(directory), refused(directory)


def result(found):
    return "".join(line + "\n" for project in found for line in sorted(project.found))


class MailPathParityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.projects = projects()

    def test_adopt_mail_gives_the_stored_result(self):
        stored, now = STORED.read_text(encoding="utf-8").splitlines(), result(self.projects).splitlines()
        difference = [line for line in difflib.unified_diff(stored, now, "stored", "now", lineterm="", n=0) if not line.startswith("@@")]
        if difference:
            self.fail("adopt-mail gives another result than the stored one (see the module text)\n" + "\n".join(difference))

    def test_reports_hold_counts_and_fixed_words_only(self):
        """A report goes to logs and to the console: no subject, address, file name or path from the mail may be in it."""
        for project in self.projects:
            private = project.private()
            self.assertLessEqual({"policy.pdf", "map again.pdf", "Archive", OURS} if project.name == "all" else {"A file.pdf"}, private)
            for printed in project.printed:
                self.assertEqual([value for value in private if value in printed], [])
                words = re.findall(r'"([^"]*)"', re.sub(r'"mail-history-[0-9a-f]{32}"', "", printed))
                self.assertEqual(set(words) - REPORT_WORDS, set())

    def test_the_kept_adoption_tests_load_without_the_old_writer(self):
        """A later pull request deletes records/runner/. What these two files test stays."""
        gone = {"campaign_tool.records.runner": None}
        with mock.patch.dict(sys.modules, gone):
            for name in [name for name in sys.modules if name.split(".")[0] in ("campaign_tool", "tests") and name not in gone]:
                del sys.modules[name]
            for name in ("test_mail_adoption", "test_fa03_receipt_read_binding"):
                importlib.import_module("tests.records." + name)


if __name__ == "__main__":
    if sys.argv[1:] == ["--write"]:
        STORED.write_text(result(projects()), encoding="utf-8")
    else:
        unittest.main()
