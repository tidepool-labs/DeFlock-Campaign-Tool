"""records mail-seen against a fake IMAP server and really adopted synthetic mail: no network, mailbox or credential."""
import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest

from campaign_tool.records import mail_adoption, mail_seen, run_stages
from campaign_tool.records.run import Pipeline
from campaign_tool.records.runner.canonical_mail import CanonicalMailBackend
from tests.records.test_export_bridge import legacy_export
from tests.records.test_mail_adoption import write_private

ACCOUNT, SECRET = "fixture-account", "not-a-real-secret"  # pragma: allowlist secret - synthetic fixture


class FakeIMAP:
    """INBOX, Sent and Drafts with unread sets. Any call other than those mail-seen needs is an error."""

    def __init__(self, unread, validity=900):
        self.unread = {"INBOX": set(unread), "Sent": {1}, "Drafts": {1}}
        self.validity, self.selected, self.readonly = validity, None, None
        self.log, self.refuse_store, self.drop_store, self.ignored = [], False, False, set()
        self.before_write_select = None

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
                            backend_factory=lambda *args: CanonicalMailBackend(*args, installed_preservation=False))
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

    def test_failed_write_is_a_code_can_be_undone_and_is_retried(self):
        for fault, code_name in (("refuse_store", "imap_store_failed"), ("drop_store", "imap_failed")):
            server = FakeIMAP({41, 42})
            setattr(server, fault, True)
            code, report = self.run_cli(server, "mark", "--apply")
            self.assertEqual((code, report["refused"]), (1, code_name))
            entry = json.loads(self.lists()[-1].read_text())
            self.assertEqual((entry["state"], entry["flagged"]), ("started", [41, 42]))
        self.assertEqual(self.run_cli(server, "mark", "--apply", "--after-backfill")[1]["refused"], "backfill_first")
        server = FakeIMAP({41, 42})
        server.ignored = {42}  # the server says OK but 42 is still unread
        code, report = self.run_cli(server, "mark", "--apply")
        self.assertEqual((code, report["flagged"], report["failed"]), (1, [41], [42]))
        server.ignored = set()
        self.assertEqual(self.run_cli(server, "mark", "--apply")[1]["flagged"], [42])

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

    def test_refuses_a_sandbox_another_account_and_a_foreign_list(self):
        server = FakeIMAP({41})
        self.run_cli(server, "mark", "--apply")
        entry = json.loads(self.lists()[0].read_text())
        for change, code in (({"account": "other"}, "list_other_account"), ({"folder": "Sent"}, "list_invalid"),
                             ({"flagged": ["1:*"]}, "list_invalid")):
            bad = self.base / "bad.json"
            write_private(bad, json.dumps({**entry, **change}).encode())
            self.assertEqual(self.run_cli(server, "undo", "--list", str(bad), "--apply")[1]["refused"], code)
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
