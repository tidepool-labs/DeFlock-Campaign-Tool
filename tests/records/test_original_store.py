"""The one check of saved mail (campaign_tool/records/original_store.py) and what a dry run says before a save.

Every code below is the one that `records adopt-mail` gave before the check had a place of its own, but for the lines that
name a difference of AGE-8009. Synthetic mail only; no mailbox or network.
"""
import contextlib
import hashlib
import json
import os
import shutil
import sqlite3
import tempfile
import unittest
from unittest import mock

from campaign_tool.records import mail_adoption, original_store, run_stages
from campaign_tool.records.intake import mail_delta, mail_wire, rfc822_adapter
from tests.records import native_msg_fixtures
from tests.records.mail_fixture import PDFS
from tests.records.test_mail_path_parity import LETTER, Project, mail, part, pdf, text

SET, ROWS, MESSAGE = "identity_attachment_set_changed", "identity_occurrence_mismatch", "identity_message_id_mismatch"
EVIDENCE, HEADERS = "identity_evidence_mismatch", "identity_mail_row_changed"
NOT_COMPARED = None


def saved_project(base, name="saved"):
    """A plain mail with the same file twice, an Outlook item inside a mail and a second plain mail, all saved."""
    project = Project(base, name)
    inside = mail("inside", text("Inside."), pdf("D", "scan.pdf"))
    outlook = native_msg_fixtures.message(embedded=True, attachment=inside)
    project.receive("plain", mail("plain", text("Three files."), pdf("A", "one.pdf"), pdf("C", "map.pdf"), pdf("C", "again.pdf")))
    project.receive("outlook", mail("outlook", text("Item."), part("application/vnd.ms-outlook", outlook, "item.msg")), receipt="wire")
    project.receive("forwarded", mail("forwarded", text("Forward."), part("message/rfc822", inside)), receipt="wire")
    project.receive("bystander", mail("bystander", text("One file."), pdf("B", "other.pdf")))
    return project


def adopt(project, **options):
    return mail_adoption.adopt(project.root, project.export, config_path=project.setting, **options)


def occurrences(project, uid):
    """The rows of one message by position in it; None is the message itself."""
    with project.connect("ledger.sqlite") as con:
        rows = [dict(row) for row in con.execute("SELECT * FROM occurrences")]
    return {json.loads(row["source_ref"])["mime_path"]: row for row in rows if json.loads(row["source_ref"])["uid"] == uid}


def change(row, **fields):
    return "UPDATE occurrences SET %s WHERE id=?" % ",".join(name + "=?" for name in fields), (*fields.values(), row["id"])


def copy(row, **fields):
    row = dict(row, **fields)
    return "INSERT INTO occurrences(%s) VALUES(%s)" % (",".join(row), ",".join("?" * len(row))), tuple(row.values())


def source(row, spaces=(",", ":"), **fields):
    return json.dumps({**json.loads(row["source_ref"]), **fields}, sort_keys=True, separators=spaces)


def evidence(row, *without, **fields):
    value = {**json.loads(row["evidence"]), **fields}
    return json.dumps({key: item for key, item in value.items() if key not in without})


def new_id(row, position, kind="attachment"):
    """The id that a row must have at this position of its message."""
    ref = json.loads(row["source_ref"])
    mid = original_store.message_id((ref["account"], ref["folder"], ref["uidvalidity"], ref["uid"]))
    return hashlib.sha256(json.dumps([kind, mid, position], separators=(",", ":")).encode()).hexdigest()


def edits(project):
    """(name, code, statements) for every field of the three kinds of row, a row too many and a row missing."""
    rows = occurrences(project, 1)
    itself, one, twin, again = rows[None], rows["1.2"], rows["1.3"], rows["1.4"]
    other = occurrences(project, 4)["1.2"]
    for column, value, code in (
            ("id", "f" * 64, MESSAGE), ("account", "another", MESSAGE), ("folder", "Another", MESSAGE), ("uidvalidity", 901, MESSAGE),
            ("uid", 77, MESSAGE), ("message_id", "<x@example.invalid>", HEADERS), ("eml_sha256", one["original_sha256"], "identity_eml_changed"),
            ("headers", "{}", HEADERS), ("received_at", "2026-01-02T03:04:06Z", HEADERS), ("account_provenance_status", "proven", HEADERS)):
        yield "mail_messages." + column, code, [("UPDATE mail_messages SET %s=? WHERE id=?" % column, (value, itself["id"]))]
    for where, row in (("message", itself), ("attachment", one)):
        for column, value, code in (
                ("sha256", "e" * 64, "identity_original_missing"), ("bytes", 7, EVIDENCE), ("storage_path", "/elsewhere", "identity_original_storage_elsewhere"),
                ("scope", "unresolved", "identity_original_scope_unresolved"), ("scope", "excluded", "identity_original_scope_not_in_scope"),
                ("mime_detected", "text/x", NOT_COMPARED), ("first_seen_at", None, NOT_COMPARED), ("role", "copy", NOT_COMPARED),
                ("preservation_status", "x", NOT_COMPARED), ("legacy_format", "x", NOT_COMPARED), ("provenance_json", "{}", NOT_COMPARED)):
            yield "originals.%s of the %s: %s" % (column, where, value), code, [
                ("UPDATE originals SET %s=? WHERE sha256=?" % column, (value, row["original_sha256"]))]
    for name, code, row, fields in (
            ("id", ROWS, one, {"id": "f" * 64}), ("original", SET, one, {"original_sha256": other["original_sha256"]}),
            ("kind", SET, one, {"kind": "mail"}), ("kind, not mail", SET, one, {"kind": "local"}),
            ("position", "identity_locator_changed", one, {"source_ref": source(one, mime_path="9")}),
            ("position of the message", "identity_locator_changed", one, {"source_ref": source(one, mime_path="0")}),
            ("position as a number", "identity_locator_changed", one, {"source_ref": source(one, mime_path=2)}),
            ("position not a number", "identity_locator_changed", one, {"source_ref": source(one, mime_path=float("nan"))}),
            ("position of another attachment", "identity_locator_changed", one, {"source_ref": twin["source_ref"]}),
            ("position of its double", "identity_locator_changed", twin, {"source_ref": again["source_ref"]}),
            ("spelling of the position", "identity_locator_changed", one, {"source_ref": source(one, (", ", ": "))}),
            ("message", SET, one, {"source_ref": source(one, uid=99)}), ("parent", "identity_parent_changed", one, {"parent_occurrence_id": twin["id"]}),
            ("no parent", "identity_parent_changed", one, {"parent_occurrence_id": None}), ("time", NOT_COMPARED, one, {"acquired_at": None}),
            ("method", ROWS, one, {"acquisition_method": "captured_legacy_mail"}),
            ("evidence, receipt", "identity_receipt_changed", one, {"evidence": evidence(one, receipt_sha256="a" * 64)}),
            ("evidence, original", EVIDENCE, one, {"evidence": evidence(one, cas_sha256="a" * 64)}),
            ("evidence, bytes", EVIDENCE, one, {"evidence": evidence(one, bytes=7)}),
            ("evidence, export path", NOT_COMPARED, one, {"evidence": evidence(one, export_receipt_path="/moved")}),
            ("evidence, export path not a text", EVIDENCE, one, {"evidence": evidence(one, export_receipt_path=7)}),
            ("evidence, receipt copy", "identity_verification_path_changed", one, {"evidence": evidence(one, verification_receipt_path="/moved")}),
            ("evidence, no receipt copy", EVIDENCE, one, {"evidence": evidence(one, "verification_receipt_path")}),
            ("evidence, one more", EVIDENCE, one, {"evidence": evidence(one, note="x")}),
            ("evidence, a list", "identity_receipt_changed", one, {"evidence": "[]"}),
            ("evidence, no JSON", "identity_evidence_unreadable", one, {"evidence": "{"}),
            ("the message's id", ROWS, itself, {"id": "f" * 64}), ("the message's original", ROWS, itself, {"original_sha256": one["original_sha256"]}),
            ("the message's position", "identity_locator_changed", itself, {"source_ref": source(itself, mime_path="1")}),
            ("the message's parent", "identity_parent_changed", itself, {"parent_occurrence_id": one["id"]}),
            ("the message's evidence", EVIDENCE, itself, {"evidence": evidence(itself, bytes=7)})):
        yield "occurrences: " + name, code, [change(row, **fields)]
    yield "two attachments change places, evidence left", ROWS, [
        change(one, original_sha256=twin["original_sha256"]), change(twin, original_sha256=one["original_sha256"])]
    yield "attachment twice", SET, [copy(one, id="d" * 64)]
    yield "double three times", SET, [copy(twin, id="d" * 64)]
    yield "message twice", ROWS, [copy(itself, id="c" * 64)]
    for name, row, code in (("attachment", one, SET), ("one of the doubles", again, SET), ("message", itself, ROWS)):
        yield name + " missing", code, [("DELETE FROM occurrences WHERE id=?", (row["id"],))]
    rows = occurrences(project, 2)
    native = next(row for row in rows.values() if "native_item" in json.loads(row["evidence"]))
    under = next(row for row in rows.values() if row["parent_occurrence_id"] == native["id"])
    item = json.loads(native["evidence"])["native_item"]
    for name, code, row, fields in (
            ("item", EVIDENCE, native, {"evidence": evidence(native, native_item=dict(item, representation="x"))}),
            ("no item", EVIDENCE, native, {"evidence": evidence(native, "native_item")}), ("item's id", ROWS, native, {"id": "f" * 64}),
            ("parent of a file in the item", "identity_parent_changed", under, {"parent_occurrence_id": native["parent_occurrence_id"]}),
            ("id and position of a file in the item", ROWS, under, {"id": new_id(under, "9"), "source_ref": source(under, mime_path="9")})):
        yield "extended receipt: " + name, code, [change(row, **fields)]


def after_edit(project, statements):
    """The report of a dry run after these statements; the ledger is put back."""
    ledger, kept = project.root / "ledger.sqlite", project.base / "kept.sqlite"
    shutil.copy2(ledger, kept)
    try:
        with contextlib.closing(sqlite3.connect(ledger)) as con, con:
            for (guard,) in con.execute("SELECT name FROM sqlite_master WHERE type='trigger' AND tbl_name='originals'").fetchall():
                con.execute('DROP TRIGGER "%s"' % guard)
            for statement, values in statements:
                assert con.execute(statement, values).rowcount == 1
        return adopt(project)
    finally:
        os.replace(kept, ledger)


class Case(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = directory.name


@unittest.skipUnless(native_msg_fixtures.available(), "optional native MSG parser unavailable")
class SavedMailTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        directory = tempfile.TemporaryDirectory()
        cls.addClassCleanup(directory.cleanup)
        cls.project = saved_project(directory.name)
        cls.report = adopt(cls.project, apply=True)
        shutil.copytree(cls.project.root, cls.project.base / "as saved")

    def setUp(self):
        self.assertEqual((self.report["adopted_messages"], self.report["failures"], self.report["after"]["already_adopted"]), (4, {}, 4))
        shutil.rmtree(self.project.root)
        shutil.copytree(self.project.base / "as saved", self.project.root)

    def test_every_edited_field_keeps_its_code(self):
        for name, code, statements in edits(self.project):
            with self.subTest(name):
                report = after_edit(self.project, statements)
                self.assertEqual(report["identity_conflicts"], {code: 1} if code else {})
                self.assertEqual(report["already_adopted"], 3 if code else 4)
                self.assertEqual(mail_adoption.blocking(report), bool(code))

    def test_plain_attachments_whose_rows_agree_with_themselves_are_not_noticed(self):
        """Listed difference 6: the second database, which no code compares any more, would have disagreed."""
        rows = occurrences(self.project, 1)
        one, twin = ({name: rows[place][name] for name in ("id", "source_ref", "original_sha256", "evidence")} for place in ("1.2", "1.3"))
        files = [{name: row[name] for name in ("original_sha256", "evidence")} for row in (one, twin)]
        for name, statements in (("id and position", [change(one, id=new_id(one, "9"), source_ref=source(one, mime_path="9"))]),
                                 ("files exchanged with their evidence", [change(one, **files[1]), change(twin, **files[0])])):
            with self.subTest(name):
                report = after_edit(self.project, statements)
                self.assertEqual((report["already_adopted"], report["identity_conflicts"]), (4, {}))

    def test_an_edited_row_and_a_damaged_message_still_block(self):
        """The message cannot be parsed to name the edit, so the code says that the rows do not fit."""
        rows = occurrences(self.project, 1)
        self.project.spoil(self.project.root / "intake/blobs" / rows[None]["original_sha256"])
        report = after_edit(self.project, [change(rows["1.2"], source_ref=source(rows["1.2"], mime_path="9"))])
        self.assertEqual(report["identity_conflicts"], {ROWS: 1})

    def test_a_run_with_nothing_new_parses_no_stored_message_and_writes_nothing(self):
        before = self.project.state()
        with contextlib.ExitStack() as stack:
            parsers = [stack.enter_context(mock.patch.object(module, name, side_effect=AssertionError("a stored message was parsed")))
                       for module, name in ((mail_delta, "mime_candidates"), (mail_delta, "BytesParser"), (mail_wire, "prepare"),
                                            (rfc822_adapter, "prepare_rfc822_intake"))]
            for apply in (False, True):
                report = adopt(self.project, apply=apply)
                self.assertEqual((report["already_adopted"], report["identity_conflicts"], report["pending_messages"]), (4, {}, 0))
            self.assertEqual([parser.call_count for parser in parsers], [0, 0, 0, 0])  # the check itself would catch the error
        self.assertEqual(self.project.state(), before)

    def test_every_stored_original_is_hashed_in_every_run(self):
        """Also a second delivery of the same bytes: a changed file blocks each message that holds it."""
        for path in sorted((self.project.root / "intake/blobs").iterdir()):
            whole, mode = path.read_bytes(), path.stat().st_mode
            with self.project.connect("ledger.sqlite") as con:
                holders = {json.loads(row[0])["uid"] for row in con.execute("SELECT source_ref FROM occurrences WHERE original_sha256=?", (path.name,))}
            for data, code in ((bytes([whole[0] ^ 1]) + whole[1:], "identity_original_blob_changed"), (None, "identity_original_blob_missing")):
                with self.subTest(path.name[:8], code=code):
                    path.unlink()
                    if data:
                        path.write_bytes(data)
                    self.assertEqual(adopt(self.project)["identity_conflicts"], {code: len(holders)})
                    path.write_bytes(whole)
                    path.chmod(mode)

    def test_without_the_intake_database_the_run_is_refused(self):
        (self.project.root / "intake/intake.sqlite").unlink()
        with self.assertRaisesRegex(mail_adoption.AdoptionError, "^intake_missing$"):
            adopt(self.project)


class BeforeASaveTests(Case):
    """Listed difference 1: what a save would refuse is said by the dry run, and starts no backup and no run."""

    def refused(self, project, codes):
        before = project.state()
        for apply in (False, True):
            report = adopt(project, apply=apply)
            self.assertEqual((report["coded_gaps"], report["unaccepted_coded_gaps"]), (codes, codes))
            self.assertEqual((report["pending_messages"], report["incomplete_messages"], report["failures"]), (0, 0, {}))
            self.assertEqual(report["receipts"], report["already_adopted"] + report["coded_gap_messages"])
            self.assertNotIn("run_id", report)
            self.assertTrue(mail_adoption.blocking(report))
            self.assertFalse(run_stages._adoption_needs_backup(report))
        self.assertEqual(project.state(), before)

    def test_plain_receipts(self):
        project = Project(self.directory, "plain")

        def receive(name):
            raw = mail(name, text("Text."), part("application/pdf", PDFS["A"] + name.encode(), name + ".pdf"))
            return project.receive(name, raw)
        project.quarantine(sha=receive("quarantined message")["original_eml"]["sha256"])
        project.quarantine(sha=receive("quarantined attachment")["attachments"][0]["sha256"])
        project.quarantine(path=project.export / receive("quarantined path")["original_eml"]["path"])
        project.quarantine(path=receive("quarantined relative path")["attachments"][0]["path"])
        project.rewrite("not listed", attachments=receive("not listed")["attachments"][:0])
        for name, field, value in (("wrong part", "part", 1), ("wrong name", "original_filename", "x.pdf"), ("wrong saved name", "filename", "x.pdf"),
                                   ("wrong type", "content_type", "text/csv"), ("wrong path", "path", "../x")):
            project.rewrite(name, attachments=[dict(receive(name)["attachments"][0], **{field: value})])
        project.spoil(project.export / receive("changed attachment")["attachments"][0]["path"])
        (project.export / receive("missing attachment")["attachments"][0]["path"]).unlink()
        project.receive("long headers", mail("long", text("Text."), sender="a" * 70000))
        project.receive("long message id", LETTER.replace(b"Message-ID: <", b"Message-ID: <" + b"a" * 4100))
        self.refused(project, {
            "quarantined_hash": 2, "quarantined_path": 2, "unlisted_mime_attachment": 1, "missing_or_mismatched_mime_part": 1,
            "mime_filename_mismatch": 1, "export_filename_mismatch": 1, "mime_content_type_mismatch": 1, "source_path_escape": 1,
            "source_hash_mismatch": 1, "mail_delta_io_or_ledger_error": 1, "mail_header_bound": 1, "mail_header_identity_bound": 1})

    @unittest.skipUnless(native_msg_fixtures.available(), "optional native MSG parser unavailable")
    def test_extended_receipts(self):
        project = Project(self.directory, "extended")

        def receive(name, version, change_it):
            inside = mail(name, text("Inside."), pdf("D", "scan.pdf"))
            if version == 2:
                inside = part("application/vnd.ms-outlook", native_msg_fixtures.message(embedded=True, attachment=inside), "item.msg")
            else:
                inside = part("message/rfc822", inside)
            value = project.receive(name, mail(name + " outside", text("Text."), inside), receipt="wire")
            change_it(value)
            project.rewrite(name, **value)
        self.assertEqual(rfc822_adapter.SCHEMA, "rfc822-wire-receipt-v1")
        receive("v1 part missing", 1, lambda value: value["attachments"].pop())
        receive("v1 field changed", 1, lambda value: value["attachments"][0].update(wire_start=1))
        receive("v1 budget changed", 1, lambda value: value["budget"].update(messages=9))
        receive("v2 part missing", 2, lambda value: value["attachments"].pop())
        receive("v2 field changed", 2, lambda value: value["attachments"][0].update(filename="x"))
        receive("v2 item without its file", 2, lambda value: value["native_items"][0].pop("manifest_path"))
        receive("v2 file of the item gone", 2, lambda value: value["native_items"][0].update(manifest_path="objects/none"))
        receive("v2 message file changed", 2, lambda value: project.spoil(project.export / value["original_eml"]["path"]))
        self.refused(project, {"rfc822_missing_receipt": 1, "rfc822_receipt_mismatch": 1, "invalid_receipt_shape": 1,
                               "mail_wire_receipt_mismatch": 3, "mail_delta_io_or_ledger_error": 1, "source_hash_mismatch": 1})

    def test_a_reported_gap_keeps_its_code_when_the_mail_is_quarantined_too(self):
        """An accepted gap must not start to block: a row that names its place and the quarantine list are asked later."""
        project = Project(self.directory, "both")
        receipt = project.receive("unresolved", mail("unresolved", text("Known.")))
        project.declare(receipt["original_eml"])
        project.quarantine(sha=receipt["original_eml"]["sha256"])
        place = {name: receipt[key] for name, key in (("account", "account_id"), ("folder", "folder"), ("uidvalidity", "uidvalidity"), ("uid", "uid"))}
        with contextlib.closing(sqlite3.connect(project.root / "ledger.sqlite")) as con, con:  # the old import names its place too
            con.execute("INSERT INTO occurrences VALUES('old',?,'mail',?,NULL,NULL,'captured_legacy_mail','{}')", (receipt["original_eml"]["sha256"], json.dumps(place)))
        report = adopt(project)
        self.assertEqual((report["coded_gaps"], mail_adoption.blocking(report)), ({"original_scope_unresolved": 1}, False))

    def test_an_unfinished_message_that_a_resume_would_refuse_is_a_gap(self):
        project = Project(self.directory, "unfinished")
        receipt = project.receive("half saved", mail("half saved", text("Half."), pdf("A", "one.pdf")))
        adopt(project, apply=True, backend_factory=lambda *a: original_store.Store(*a, installed_preservation=False))
        self.assertEqual((adopt(project)["incomplete_messages"], adopt(project)["coded_gaps"]), (1, {}))
        with mock.patch.object(mail_adoption, "save_refusal", return_value="unsupported_rfc822_part"):
            self.assertEqual((adopt(project)["incomplete_messages"], adopt(project)["coded_gaps"]), (1, {}))  # an accepted code never hides it
        project.quarantine(sha=receipt["attachments"][0]["sha256"])
        self.refused(project, {"quarantined_hash": 1})

    def test_a_message_without_an_outcome_stops_the_report(self):
        project = Project(self.directory, "lost")
        project.receive("plain", mail("plain", text("Text.")))
        with mock.patch.object(mail_adoption, "classify_receipts", side_effect=lambda ledger, receipts, *a, **k: (
                {item["identity"]: ("lost", None) for item in receipts}, [])), \
                self.assertRaisesRegex(mail_adoption.AdoptionError, "^adoption_count_mismatch$"):
            adopt(project)


if __name__ == "__main__":
    unittest.main()
