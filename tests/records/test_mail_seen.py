"""records mail-seen against a fake IMAP server and really adopted synthetic mail: no network, mailbox or credential."""
import contextlib
from email.message import EmailMessage
from email.policy import SMTP
import hashlib
import io
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest import mock

from campaign_tool.records import approval_queue, mail_adoption, mail_seen, run_orchestrator, run_report, run_stages
from campaign_tool.records.ledger import store
from campaign_tool.records.run import Pipeline
from campaign_tool.records.original_store import Store
from tests.records.mail_fixture import legacy_export
from tests.records.test_mail_adoption import write_private

ACCOUNT, SECRET = "fixture-account", "not-a-real-secret"  # pragma: allowlist secret - synthetic fixture


class FakeIMAP:
    """INBOX, Sent and Drafts with unread sets. Any call other than those mail-seen needs is an error."""

    def __init__(self, unread, validity=900):
        self.unread = {"INBOX": set(unread), "Sent": {1}, "Drafts": {1}}
        self.validity, self.selected, self.readonly = validity, None, None
        self.log, self.refuse_store, self.drop_store, self.lose_answer, self.ignored = [], False, False, False, set()
        self.before_write_select = self.during_store = None

    def select(self, quoted, readonly=False):
        self.selected, self.readonly = quoted.strip('"'), readonly
        if not readonly and self.before_write_select:
            self.before_write_select()
        self.log.append(("SELECT", self.selected, readonly))
        return "OK", [b"3"]

    def response(self, code):
        assert code == "UIDVALIDITY"
        return "OK", [str(self.validity).encode()]

    def uid(self, command, *args):
        box = self.unread[self.selected]
        if command == "SEARCH":
            assert args == (None, "UNSEEN")
            return "OK", [b" ".join(str(uid).encode() for uid in sorted(box))]
        assert command == "STORE" and not self.readonly, (command, self.readonly)
        uids, change, flags = args
        assert flags == "(\\Seen)"
        self.log.append(("STORE", self.selected, uids, change))
        if self.during_store:
            hook, self.during_store = self.during_store, None
            hook()
        if self.drop_store:
            raise OSError("connection dropped " + SECRET)
        if self.refuse_store:
            return "NO", [b"denied"]
        numbers = {int(uid) for uid in uids.split(",")} - self.ignored
        if change == "+FLAGS.SILENT":
            box -= numbers
        else:
            assert change == "-FLAGS.SILENT"
            box |= numbers
        if self.lose_answer:
            raise OSError("connection dropped " + SECRET)
        return "OK", [None]

    def logout(self):
        return "BYE", []

    def stores(self):
        return [entry for entry in self.log if entry[0] == "STORE"]


class MailSeenTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name).resolve()
        self.project = self.base / "project"
        self.project.mkdir(mode=0o700)
        self.processing = Pipeline(self.project / "processing-v1").root.path
        self.export = self.project / "mail-history"
        self.export.mkdir(mode=0o700)
        self.adoption = self.base / "adoption.json"
        write_private(self.adoption, json.dumps({"schema": mail_adoption.CONFIG_SCHEMA, "source": "mail-history",
                                                 "adoption": "enabled", "disable_marker_sha256": None}).encode())
        self.config = self.base / "mail.json"
        write_private(self.config, json.dumps({"host": "imap.example.invalid", "username": "records", "password": SECRET,
                                               "account_id": ACCOUNT}).encode())
        for uid in (41, 42):
            self.receipt(uid)
        self.adopt()

    def receipt(self, uid, folder="INBOX", validity=900):
        """A sync receipt for one message; distinct bytes per message."""
        path, receipt = legacy_export(self.export, uid=uid, validity=validity, body=f"Synthetic {folder} {validity} {uid}\n")
        path.unlink()
        receipt["folder"] = folder
        name = hashlib.sha256(f"{folder} {validity} {uid}".encode()).hexdigest()
        write_private(self.export / "receipts" / (name + ".json"), json.dumps(receipt).encode())

    def adopt(self):
        report = mail_adoption.adopt(self.processing, self.export, config_path=self.adoption, apply=True)
        self.assertEqual((report["failures"], report["coded_gap_messages"]), ({}, 0))

    def run_cli(self, server, command="mark", *extra):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = mail_seen.main([command, "--project", str(self.project), "--config", str(self.config), *extra],
                                  factory=lambda config: server)
        self.assertNotIn(SECRET, out.getvalue())
        self.assertNotIn(str(self.base), out.getvalue())
        return code, json.loads(out.getvalue())

    def lists(self):
        return sorted((self.processing / "runs").glob("mail-seen-*.json"))

    def filed(self, routes, project=None):
        """The private correspondence input beside the project: {uid: agencies the records owner filed it under}."""
        shas = {}
        for path in (self.export / "receipts").glob("*.json"):
            receipt = json.loads(path.read_text())
            shas[receipt["uid"]] = receipt["original_eml"]["sha256"]
        evidence = self.base / "project-draft-evidence"
        evidence.mkdir(mode=0o700, exist_ok=True)
        (evidence / "correspondence.json").unlink(missing_ok=True)
        write_private(evidence / "correspondence.json", json.dumps({
            "source_project_id": project or approval_queue._project_id(self.project),
            "agencies": {"example-pd": "Example Police"},
            "mail": {shas[uid]: [{"agency": name} for name in names] for uid, names in routes.items()}}).encode())

    def test_a_filed_message_whose_export_is_not_whole_stays_unread(self):
        for uid in (43, 44):
            self.receipt(uid)  # saved by the export, not in the ledger
        self.filed({43: ["example-pd"], 44: ["example-pd"]})
        lost = self.export / "receipts" / (hashlib.sha256(b"INBOX 900 43").hexdigest() + ".json")
        (self.export / json.loads(lost.read_text())["attachments"][0]["path"]).unlink()
        short = self.export / "receipts" / (hashlib.sha256(b"INBOX 900 44").hexdigest() + ".json")
        short.write_text(json.dumps({**json.loads(short.read_text()), "attachments": []}))  # the message has one
        code, report = self.run_cli(FakeIMAP({41, 42, 43, 44}), "mark", "--apply")
        self.assertEqual((code, report["flagged"], report["filed_not_in_ledger"]), (0, [41, 42], 0))

    def test_an_export_that_changes_before_the_write_is_not_marked(self):
        self.receipt(43)
        self.filed({43: ["example-pd"]})
        receipt = self.export / "receipts" / (hashlib.sha256(b"INBOX 900 43").hexdigest() + ".json")
        attachment = self.export / json.loads(receipt.read_text())["attachments"][0]["path"]
        server = FakeIMAP({41, 42, 43})
        server.before_write_select = attachment.unlink
        code, report = self.run_cli(server, "mark", "--apply")
        self.assertEqual((code, report["flagged"], report["failed"], server.unread["INBOX"]), (0, [41, 42], [], {43}))

    def test_an_export_that_changes_during_the_write_is_marked_unread_again(self):
        self.receipt(43)
        self.filed({43: ["example-pd"]})
        receipt = self.export / "receipts" / (hashlib.sha256(b"INBOX 900 43").hexdigest() + ".json")
        attachment = self.export / json.loads(receipt.read_text())["attachments"][0]["path"]
        server = FakeIMAP({41, 42, 43})
        server.during_store = attachment.unlink  # after the last check, before the server takes the flag
        code, report = self.run_cli(server, "mark", "--apply")
        self.assertEqual((code, report["flagged"], report["failed"], server.unread["INBOX"]), (0, [41, 42], [], {43}))
        self.assertEqual(json.loads(self.lists()[0].read_text())["flagged"], [41, 42])

    def test_a_cut_off_write_gives_back_a_mark_whose_export_changed(self):
        # Believable bug: the server took the flag, its answer was lost, and the check after the write never ran.
        self.run_cli(FakeIMAP({41, 42}), "mark", "--apply")  # the backfill, so that the records step runs
        self.receipt(43)
        self.filed({43: ["example-pd"]})
        receipt = self.export / "receipts" / (hashlib.sha256(b"INBOX 900 43").hexdigest() + ".json")
        attachment = self.export / json.loads(receipt.read_text())["attachments"][0]["path"]
        kept = attachment.read_bytes()
        server = FakeIMAP({43})
        server.during_store, server.lose_answer = attachment.unlink, True
        step = ("mark", "--apply", "--after-backfill")
        self.assertEqual(self.run_cli(server, *step)[1]["refused"], "imap_failed")
        self.assertEqual(server.unread["INBOX"], set())
        server.lose_answer = False
        report = self.run_cli(server, *step)[1]
        self.assertEqual((report["given_back"], report["flagged"], server.unread["INBOX"]), ([43], [], {43}))
        write_private(attachment, kept)  # whole again: a later run takes it
        self.assertEqual(self.run_cli(server, *step)[1]["flagged"], [43])

    def test_a_filed_message_is_flagged_listed_and_undone_like_any_other(self):
        self.receipt(43)
        self.receipt(44)
        self.filed({43: ["example-pd"], 44: []})
        server = FakeIMAP({41, 42, 43, 44})
        code, report = self.run_cli(server, "mark", "--apply")
        self.assertEqual((code, report["flagged"], report["filed_not_in_ledger"], report["unread_saved_not_in_ledger"]),
                         (0, [41, 42, 43], 1, 1))
        self.run_cli(server, "undo", "--list", str(self.lists()[0]), "--apply")
        self.assertEqual(server.unread["INBOX"], {41, 42, 43, 44})

    def test_a_filing_input_of_another_project_marks_nothing(self):
        self.filed({41: ["example-pd"]}, project="0" * 16)
        server = FakeIMAP({41, 42})
        code, report = self.run_cli(server, "mark", "--apply")
        self.assertEqual((code, report["refused"], server.stores()), (1, "catalog_invalid", []))

    def signed(self, uid, *, logo, disposition="inline"):
        """A saved agency message with a signature picture and a document."""
        message = EmailMessage()
        message["From"], message["To"] = "records@agency.example.invalid", "organizer@campaign.example.invalid"
        message["Subject"] = "Synthetic release %d" % uid
        message.set_content("The record is attached.\n")
        message.add_attachment(logo, maintype="image", subtype="png", filename="logo.png", disposition=disposition,
                               cid="<logo@agency.example.invalid>")
        message.add_attachment(("%%PDF-1.4\nSynthetic record %d\n%%%%EOF\n" % uid).encode(), maintype="application",
                               subtype="pdf", filename="record.pdf")
        path, receipt = legacy_export(self.export, uid=uid, message=(message, message.as_bytes(policy=SMTP)))
        path.unlink()
        receipt["folder"] = "INBOX"
        name = hashlib.sha256(f"INBOX 900 {uid}".encode()).hexdigest()
        write_private(self.export / "receipts" / (name + ".json"), json.dumps(receipt).encode())

    def declare(self, data):
        """An old import named this file and kept no copy of it."""
        with store.ledger(self.processing / "ledger.sqlite") as con:
            con.execute("INSERT INTO originals VALUES(?,?,?,?,?,?,?,?,?,?)",
                        (hashlib.sha256(data).hexdigest(), len(data), None, "2026-01-01T00:00:00+00:00",
                         "unresolved", "unresolved", None, "captured", "png", "{}"))
            con.commit()

    def test_a_declared_signature_picture_alone_does_not_hold_back_a_message(self):
        logo = b"\x89PNG synthetic signature"
        self.declare(logo)
        self.signed(43, logo=logo)
        self.adopt()  # saved with its document, no gap
        again = mail_adoption.adopt(self.processing, self.export, config_path=self.adoption, apply=True)
        self.assertEqual((again["already_adopted"], again["pending_messages"], again["identity_conflicts"],
                          mail_adoption.blocking(again)), (3, 0, {}, False))
        with store.ledger(self.processing / "ledger.sqlite", readonly=True) as con:
            sha = hashlib.sha256(logo).hexdigest()
            self.assertEqual(tuple(con.execute("SELECT scope,storage_path FROM originals WHERE sha256=?", (sha,))
                                   .fetchone()), ("unresolved", None))  # still the reported gap
            self.assertEqual(con.execute("SELECT COUNT(*) FROM stage_state WHERE original_sha256=?", (sha,))
                             .fetchone()[0], 0)
        code, report = self.run_cli(FakeIMAP({43}), "mark", "--apply")
        self.assertEqual((code, report["flagged"]), (0, [43]))

    def test_the_same_picture_attached_as_a_file_still_holds_it_back(self):
        logo = b"\x89PNG synthetic scan"
        self.declare(logo)
        self.signed(43, logo=logo, disposition="attachment")
        report = mail_adoption.adopt(self.processing, self.export, config_path=self.adoption, apply=True)
        self.assertEqual((report["adopted_messages"], report["coded_gaps"]), (0, {"original_scope_unresolved": 1}))

    def test_a_declared_document_beside_a_declared_picture_still_holds_the_message_back(self):
        logo = b"\x89PNG synthetic signature"
        self.declare(logo)
        self.declare(b"%PDF-1.4\nSynthetic record 43\n%%EOF\n")
        self.signed(43, logo=logo)
        report = mail_adoption.adopt(self.processing, self.export, config_path=self.adoption, apply=True)
        self.assertEqual((report["adopted_messages"], report["coded_gaps"]), (0, {"original_scope_unresolved": 1}))
        code, seen = self.run_cli(FakeIMAP({43}), "mark", "--apply")
        self.assertEqual((code, seen["flagged"]), (0, []))

    def test_dry_run_is_the_default_and_changes_nothing(self):
        server = FakeIMAP({41, 42, 77})
        code, report = self.run_cli(server)
        self.assertEqual((code, report["to_flag"], report["flagged"], report["applied"]), (0, [41, 42], [], False))
        self.assertEqual((server.log, self.lists()), ([("SELECT", "INBOX", True)], []))

    def test_only_saved_inbox_mail_is_flagged_and_a_second_run_flags_nothing(self):
        # 77 has no receipt. 43 has a receipt but never reached the ledger. Sent 1 is saved and in the ledger.
        self.receipt(1, folder="Sent")
        self.adopt()
        self.receipt(43)
        server = FakeIMAP({41, 42, 43, 77})
        code, report = self.run_cli(server, "mark", "--apply")
        self.assertEqual((code, report["flagged"], report["failed"]), (0, [41, 42], []))
        self.assertEqual(server.unread, {"INBOX": {43, 77}, "Sent": {1}, "Drafts": {1}})
        self.assertEqual((report["unread_before"], report["unread_after"]), (4, 2))
        self.assertEqual((report["unread_saved_not_in_ledger"], report["unread_without_receipt"]), (1, 1))
        self.assertEqual({entry[1] for entry in server.log}, {"INBOX"})
        self.assertEqual(self.lists()[0].stat().st_mode & 0o777, 0o600)
        code, report = self.run_cli(server, "mark", "--apply")
        self.assertEqual((code, report["flagged"], len(server.stores())), (0, [], 1))

    def test_a_message_whose_preservation_is_unfinished_stays_unread(self):
        # Believable bug: the ledger row exists after an interrupted adoption, so the message counts as saved.
        self.receipt(43)
        mail_adoption.adopt(self.processing, self.export, config_path=self.adoption, apply=True,
                            backend_factory=lambda *args: Store(*args, installed_preservation=False))
        server = FakeIMAP({41, 42, 43})
        _, report = self.run_cli(server, "mark", "--apply")
        self.assertEqual((report["flagged"], report["unread_saved_not_in_ledger"]), ([41, 42], 1))
        self.adopt()
        self.assertEqual(self.run_cli(server, "mark", "--apply")[1]["flagged"], [43])

    def test_changed_uidvalidity_flags_nothing(self):
        server = FakeIMAP({41, 42}, validity=901)
        code, report = self.run_cli(server, "mark", "--apply")
        self.assertEqual((code, report["flagged"], report["other_uidvalidity"], server.stores()), (0, [], 2, []))
        # The folder is rebuilt between the read-only look and the write.
        server = FakeIMAP({41, 42})
        server.before_write_select = lambda: setattr(server, "validity", 902)
        code, report = self.run_cli(server, "mark", "--apply")
        self.assertEqual((code, report["refused"], server.stores()), (1, "uidvalidity_changed", []))

    def test_undo_clears_exactly_the_list_and_later_runs_leave_it(self):
        server = FakeIMAP({42})  # 41 was already read by a person: never ours to clear
        self.run_cli(server, "mark", "--apply")
        listed = str(self.lists()[0])
        code, report = self.run_cli(server, "undo", "--list", listed)
        self.assertEqual((code, report["to_clear"], server.unread["INBOX"]), (0, [42], set()))
        code, report = self.run_cli(server, "undo", "--list", listed, "--apply")
        self.assertEqual((code, report["cleared"], server.unread["INBOX"]), (0, [42], {42}))
        self.assertEqual(self.run_cli(server, "mark", "--apply")[1]["flagged"], [])
        server.unread["INBOX"].add(41)  # a person marks an old message unread as a reminder
        self.assertEqual(self.run_cli(server, "mark", "--apply")[1]["flagged"], [])

    def test_overlapping_callers_are_refused_until_the_first_has_finished(self):
        # Believable bug: a manual backfill and the run step both read the same lists and unread set, and both claim 41.
        # The second caller always runs inside the first one's flag write.
        busy = []

        def during(server, *command):
            server.during_store = lambda: busy.append(self.run_cli(server, *command))
        server = FakeIMAP({41, 42})
        during(server, "mark", "--apply")
        self.assertEqual(self.run_cli(server, "mark", "--apply")[1]["flagged"], [41, 42])
        self.assertEqual((busy.pop(), len(server.stores()), len(self.lists())),
                         ((1, {"schema": mail_seen.SCHEMA, "command": "mark", "refused": "mail_seen_busy"}), 1, 1))
        first = str(self.lists()[0])
        server.unread["INBOX"].add(41)  # a person marks it unread; the late second caller must not undo that
        self.assertEqual(self.run_cli(server, "mark", "--apply")[1]["flagged"], [])
        self.receipt(43)
        self.adopt()
        server.unread["INBOX"].add(43)
        during(server, "undo", "--list", first, "--apply")
        self.assertEqual(self.run_cli(server, "mark", "--apply")[1]["flagged"], [43])
        self.assertEqual((busy.pop()[1]["refused"], server.unread["INBOX"]), ("mail_seen_busy", {41}))
        for command in (("mark", "--apply"), ("undo", "--list", first, "--apply")):
            during(server, *command)
            self.assertEqual(self.run_cli(server, "undo", "--list", first, "--apply")[1]["cleared"], [41, 42])
            self.assertEqual((busy.pop()[1]["refused"], server.unread["INBOX"]), ("mail_seen_busy", {41, 42}))
        self.assertEqual(self.run_cli(server)[0], 0)  # the lock is released, and a dry run never needs it

    def test_a_write_the_server_refuses_or_ignores_is_a_code_and_is_retried(self):
        server = FakeIMAP({41, 42})
        server.refuse_store = True
        code, report = self.run_cli(server, "mark", "--apply")
        self.assertEqual((code, report["flagged"], report["failed"]), (1, [], [41, 42]))
        server.refuse_store, server.ignored = False, {42}  # the server says OK but 42 is still unread
        code, report = self.run_cli(server, "mark", "--apply")
        self.assertEqual((code, report["flagged"], report["failed"]), (1, [41], [42]))
        server.ignored = set()
        self.assertEqual(self.run_cli(server, "mark", "--apply")[1]["flagged"], [42])

    def test_an_interrupted_write_keeps_its_messages_until_undo_releases_them(self):
        # Believable bug: the retry takes over messages the first list still names, so undoing the first list clears
        # the retry's work.
        server = FakeIMAP({41, 42})
        server.drop_store = True  # the write never arrives
        code, report = self.run_cli(server, "mark", "--apply")
        self.assertEqual((code, report["refused"]), (1, "imap_failed"))
        first, server.drop_store = self.lists()[0], False
        self.assertEqual(self.run_cli(server, "mark", "--apply", "--after-backfill")[1]["refused"], "backfill_first")
        report = self.run_cli(server, "mark", "--apply")[1]
        self.assertEqual((report["flagged"], report["interrupted"], len(server.stores())), ([], [first.name], 1))
        server.unread["INBOX"].remove(42)  # read by a person meanwhile; undo --release makes both unread and gives them up
        self.assertEqual(self.run_cli(server, "undo", "--list", str(first), "--apply", "--release")[1]["cleared"], [41, 42])
        report = self.run_cli(server, "mark", "--apply")[1]
        self.assertEqual((report["flagged"], report["interrupted"]), ([41, 42], []))
        self.assertEqual(self.run_cli(server, "undo", "--list", str(first), "--apply")[1]["cleared"], [])
        self.assertEqual(server.unread["INBOX"], set())  # the first list no longer reaches the retry's messages

    def test_a_message_marked_unread_after_a_lost_answer_stays_unread(self):
        server = FakeIMAP({41, 42})
        server.lose_answer = True  # the write arrives, its answer does not
        self.assertEqual(self.run_cli(server, "mark", "--apply")[1]["refused"], "imap_failed")
        self.assertEqual(server.unread["INBOX"], set())
        first, server.lose_answer = str(self.lists()[0]), False
        server.unread["INBOX"].add(41)  # a person marks it unread before the retry
        self.assertEqual(self.run_cli(server, "mark", "--apply")[1]["flagged"], [])
        self.assertEqual((server.unread["INBOX"], len(server.stores())), ({41}, 1))
        self.assertEqual(self.run_cli(server, "undo", "--list", first, "--apply")[1]["cleared"], [41, 42])

    def test_only_messages_already_sent_are_kept_by_an_interrupted_write(self):
        self.receipt(43)
        self.adopt()
        server = FakeIMAP({41, 42, 43})
        with mock.patch.object(mail_seen, "BATCH", 1):  # the first write arrives, the second is cut off, 43 is never sent
            server.during_store = lambda: setattr(server, "during_store", lambda: setattr(server, "drop_store", True))
            self.assertEqual(self.run_cli(server, "mark", "--apply")[1]["refused"], "imap_failed")
        self.assertEqual(json.loads(self.lists()[0].read_text())["flagged"], [41, 42])
        server.drop_store = False
        self.assertEqual(self.run_cli(server, "mark", "--apply")[1]["flagged"], [43])
        # Closed again by a changed mailbox before anything was sent: no list, nothing kept.
        self.receipt(44)
        self.adopt()
        server = FakeIMAP({44})
        server.before_write_select = lambda: setattr(server, "validity", 902)
        self.assertEqual(self.run_cli(server, "mark", "--apply")[1]["refused"], "uidvalidity_changed")
        self.assertEqual(self.run_cli(FakeIMAP({44}), "mark", "--apply")[1]["flagged"], [44])

    def test_run_step_waits_for_the_backfill_then_connects_only_for_new_mail(self):
        def closed(config):
            raise AssertionError("connected")
        step = ("--apply", "--after-backfill", "--run-id", "run_1")
        self.assertEqual(self.run_cli(FakeIMAP({41}), "mark", *step)[1]["refused"], "backfill_first")
        self.run_cli(FakeIMAP({41, 42}), "mark", "--apply")
        config = mail_seen.imap_intake.load_config(self.config)
        report = mail_seen.mark(self.project, config, apply=True, run_id="run_1", after_backfill=True, factory=closed)
        self.assertEqual((report["flagged"], report["handled_before"]), ([], 2))
        self.receipt(44)
        self.adopt()
        self.assertEqual(self.run_cli(FakeIMAP({44, 77}), "mark", *step)[1]["flagged"], [44])

    def test_the_real_adoption_stage_runs_the_real_command(self):
        # Real child processes: a wrong flag name or a busy ledger would show up as MAIL_SEEN_FAILED.
        def codes():
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(run_stages.main(["adoption", "--project", str(self.project), "--timeout", "120", "--run-id", "run_1",
                                                  "--config", str(self.adoption), "--mark-seen-config", str(self.config)]), 0)
            return [item["code"] for item in json.loads(out.getvalue())["needs_g"] if item["code"].startswith("MAIL_")]
        self.assertEqual(codes(), ["MAIL_SEEN_FAILED"])  # no backfill yet
        self.run_cli(FakeIMAP({41, 42}), "mark", "--apply")
        self.assertEqual(codes(), [])  # nothing new, so no connection
        with mail_seen._exclusive(self.project):  # a manual backfill in another process is still writing
            self.assertEqual(codes(), ["MAIL_SEEN_FAILED"])

    def run_report(self, server, run_id, after=None):
        """The report file of one run: real adoption stage and mail-seen command, real result parser and report writer.

        Only the child's process boundary is replaced, so the command can be given the fake server. ``after`` runs once
        the command has ended and before the stage reads its list.
        """
        real_child = run_stages.run_child

        def child(argv, timeout):
            if "mail-seen" not in argv:
                return real_child(argv, timeout)
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = mail_seen.main(argv[argv.index("mail-seen") + 1:], factory=lambda config: server)
            if after:
                after()
            return code, out.getvalue().encode()

        def stage(argv, timeout, schema, work_dir, env):
            out = io.StringIO()
            if argv[argv.index("--stage") + 1] != "adoption":
                out.write(json.dumps(run_stages.result("ok", {})))
            else:
                with contextlib.redirect_stdout(out), mock.patch.object(run_stages, "run_child", child):
                    run_stages.main(["adoption", "--project", str(self.project), "--timeout", "120", "--run-id", run_id,
                                     "--config", str(self.adoption), "--mark-seen-config", str(self.config)])
            parsed = run_orchestrator.parse_stage_result(out.getvalue().encode(), schema)
            self.assertIsNotNone(parsed)
            return parsed["status"], dict(parsed["counts"]), parsed.get("error_code"), parsed, 1.0
        plan = [{"name": name, "argv": ["/usr/bin/python3", "-m", "campaign_tool.records.run_orchestrator", "stub-stage", "--stage",
                                        name, "--fixture", "/unused"], "timeout_seconds": 200, "on_fail": "stop"}
                for name in run_orchestrator.WORK_STAGES]
        config = run_orchestrator.validate_target_config(
            {"target_config_version": 1, "target": "TEST", "mode": "test", "stages": plan})
        path = self.base / f"{run_id}.json"
        with mock.patch.object(run_orchestrator, "run_stage", stage):
            self.assertEqual(run_orchestrator.execute(config, run_id, "test", run_orchestrator.utc_now(), time.time() + 600,
                                                      path, self.base), 0)
        text = path.read_text()
        for private in (str(self.base), ACCOUNT, SECRET, "Synthetic", "mail-seen-"):
            self.assertNotIn(private, text)
        report = run_report.validate_run_report(json.loads(text))
        self.assertFalse([s["name"] for s in report["stages"] if "mail_seen" in s and s["name"] != "adoption"])
        return report["stages"][1]

    def test_the_run_report_lists_the_flagged_ids_and_names_their_undo_list(self):
        self.run_cli(FakeIMAP({41, 42}), "mark", "--apply")  # the backfill
        self.assertNotIn("mail_seen", self.run_report(FakeIMAP(set()), "run_20261221T200000Z_00000001"))
        for uid in (43, 44):
            self.receipt(uid)
        server = FakeIMAP({43, 44, 77})
        server.ignored = {44}  # the server says OK but 44 is still unread
        run_id = "run_20261221T210000Z_00000002"
        block = self.run_report(server, run_id)["mail_seen"]
        self.assertEqual((block["uidvalidity"], block["flagged"], block["unconfirmed"]), (900, [43], [44]))
        named = self.processing / "runs" / f"mail-seen-{run_id}-{block['list_id']}.json"
        self.assertEqual(self.run_cli(server, "undo", "--list", str(named), "--apply")[1]["cleared"], [43])
        # The connection drops inside the write: the report still says which messages may have changed.
        server = FakeIMAP({44, 77})
        server.drop_store = True
        stage = self.run_report(server, "run_20261221T220000Z_00000003")
        self.assertEqual((stage["status"], stage["mail_seen"]["flagged"], stage["mail_seen"]["unconfirmed"]), ("ok", [], [44]))

    def test_undo_before_the_report_is_read_does_not_confirm_an_interrupted_write(self):
        self.run_cli(FakeIMAP({41, 42}), "mark", "--apply")  # the backfill
        for uid, release in ((43, ()), (44, ("--release",))):
            self.receipt(uid)
            run_id = f"run_20261221T230000Z_000000{uid}"
            server = FakeIMAP({uid})
            server.drop_store = True

            def undo():
                server.drop_store = False
                listed = next(path for path in self.lists() if run_id in path.name)
                self.assertEqual(self.run_cli(server, "undo", "--list", str(listed), "--apply", *release)[1]["cleared"], [uid])
            block = self.run_report(server, run_id, after=undo)["mail_seen"]
            self.assertEqual((block["flagged"], block["unconfirmed"]), ([], [uid]))

    def test_undo_of_an_interrupted_list_is_final(self):
        # Believable bug: the list never finished, so the next run marks the same messages read again after an undo.
        server = FakeIMAP({41, 42})
        server.drop_store = True
        self.run_cli(server, "mark", "--apply")
        listed, server.drop_store, server.unread["INBOX"] = str(self.lists()[0]), False, set()
        self.assertEqual(self.run_cli(server, "undo", "--list", listed, "--apply")[1]["cleared"], [41, 42])
        self.assertEqual(self.run_cli(server, "mark", "--apply")[1]["flagged"], [])
        self.assertEqual(server.unread["INBOX"], {41, 42})

    def test_one_run_is_bounded_and_the_rest_waits(self):
        self.run_cli(FakeIMAP(set()), "mark", "--apply")
        for uid in (43, 44):
            self.receipt(uid)
        self.adopt()
        server = FakeIMAP({43, 44})
        with mock.patch.object(mail_seen, "RUN_LIMIT", 1):
            for uid in (43, 44):
                self.assertEqual(self.run_cli(server, "mark", "--apply", "--after-backfill")[1]["flagged"], [uid])

    def test_refuses_a_sandbox_another_account_and_a_foreign_list(self):
        server = FakeIMAP({41})
        self.run_cli(server, "mark", "--apply")
        entry = json.loads(self.lists()[0].read_text())
        for change, code in (({"account": "other"}, "list_other_account"), ({"folder": "Sent"}, "list_invalid"),
                             ({"flagged": ["1:*"]}, "list_invalid")):
            bad = self.base / "bad.json"
            write_private(bad, json.dumps({**entry, **change}).encode())
            self.assertEqual(self.run_cli(server, "undo", "--list", str(bad), "--apply")[1]["refused"], code)
        write_private(self.base / "copy.json", json.dumps(entry).encode())
        self.assertEqual(self.run_cli(server, "undo", "--list", str(self.base / "copy.json"), "--apply")[1]["refused"],
                         "list_not_in_project")
        list_id = self.lists()[0].stem[-8:]
        self.assertEqual(self.run_cli(server, "mark", "--apply", "--list-id", list_id)[1]["refused"], "list_exists")
        self.assertEqual(len(server.stores()), 1)
        (self.project / mail_seen.SANDBOX_MARKER).touch()
        self.assertEqual(self.run_cli(server)[1]["refused"], "sandbox_project")
        os.unlink(self.project / mail_seen.SANDBOX_MARKER)
        self.lists()[0].unlink()
        write_private(self.config, json.dumps({"host": "imap.example.invalid", "username": "records", "password": SECRET,
                                               "account_id": "someone-else"}).encode())
        self.assertEqual(self.run_cli(server)[1]["refused"], "account_has_no_receipts")


if __name__ == "__main__":
    unittest.main()
