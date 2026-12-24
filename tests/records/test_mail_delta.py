"""One receipt and its message: what the binding of the two accepts, and what a save then writes. Synthetic only."""
from contextlib import closing
from email.message import EmailMessage
import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from campaign_tool.records.intake import mail_delta
from campaign_tool.records.ledger import store
from campaign_tool.records.original_store import load_item
from tests.records.mail_fixture import open_store


def sha(data):
    return hashlib.sha256(data).hexdigest()


class MailDeltaTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name).resolve()
        self.root = self.base / "export"
        self.root.mkdir(mode=0o700)
        self.step = open_store(self.root, self.base / "records")
        self.out = self.step.output
        message = EmailMessage()
        message["From"] = "synthetic@example.invalid"
        message["To"] = "recipient@example.invalid"
        message["Subject"] = "Synthetic fixture"
        message.set_content("Synthetic body")
        self.attachment = b"%PDF-1.4\nsynthetic attachment bytes\n"
        message.add_attachment(self.attachment, maintype="application", subtype="pdf",
                               filename="synthetic.pdf")
        self.eml = message.as_bytes()
        (self.root / "mail").mkdir()
        (self.root / "mail" / "message.eml").write_bytes(self.eml)
        (self.root / "mail" / "attachment.pdf").write_bytes(self.attachment)
        self.receipt = {
            "account_id": "synthetic-account", "folder": "INBOX",
            "uidvalidity": 9, "uid": 64, "complete": True,
            "bytes": len(self.eml), "headers": {"subject": "ignored raw narrative"},
            "internaldate": "2026-01-01T00:00:00Z",
            "original_eml": {"path": "mail/message.eml", "bytes": len(self.eml),
                             "sha256": sha(self.eml)},
            "attachments": [{"part": "2", "path": "mail/attachment.pdf",
                             "bytes": len(self.attachment), "sha256": sha(self.attachment),
                             "filename": "synthetic.pdf",
                             "original_filename": "synthetic.pdf",
                             "content_type": "application/pdf"}],
        }
        self.receipt_path = self.base / "receipt.json"
        self._write_receipt()

    def _write_receipt(self):
        self.receipt_path.write_text(json.dumps(self.receipt))

    def _import(self):
        """Save the message of the receipt file; True if it was saved before."""
        return self.step.save(load_item(self.receipt_path))

    def rows(self, sql, *values):
        with store.ledger(self.step.database, readonly=True) as con:
            return [tuple(row) for row in con.execute(sql, values)]

    def state(self):
        """The whole ledger, and every file of the store."""
        with store.ledger(self.step.database, readonly=True) as con:
            ledger = list(con.iterdump())
        return ledger, {str(path): path.read_bytes() for path in self.out.rglob("*")
                      if path.is_file() and path.name != "writer.lock" and ".sqlite" not in path.name}

    def assert_refused(self, code):
        """The save is refused with this code and leaves no row and no file."""
        before = self.state()
        with self.assertRaisesRegex(mail_delta.Rejected, "^" + code + "$"):
            self._import()
        self.assertEqual(self.state(), before)

    def places(self):
        """{position in the message: (original, original of the parent)} of the message with the receipt's uid."""
        rows = self.rows("SELECT o.source_ref,o.original_sha256,p.original_sha256 FROM occurrences o "
                         "LEFT JOIN occurrences p ON p.id=o.parent_occurrence_id")
        found = [(json.loads(source), original, parent) for source, original, parent in rows]
        mine = [(source["mime_path"], (original, parent)) for source, original, parent in found if source["uid"] == self.receipt["uid"]]
        self.assertEqual(len(dict(mine)), len(mine))
        return dict(mine)

    def bound(self):
        """{position in the message: the part that the receipt names}, as the binding of receipt and message sees it."""
        receipt, _, items = mail_delta.load_receipt(self.receipt_path)
        return {item["mime"]: item["part_value"] for item in mail_delta.read_message(receipt, items, self.root, self.out)[1][1:]}

    def quarantine(self, path):
        with closing(sqlite3.connect(self.out / "intake.sqlite")) as con, con:
            con.execute("INSERT INTO scope_exclusions VALUES(?,'','synthetic','now')", (path,))

    def test_one_eml_attachment_and_replay(self):
        self.assertFalse(self._import())
        self.assertEqual(self.places(), {None: (sha(self.eml), None), "1.2": (sha(self.attachment), sha(self.eml))})
        self.assertEqual(self.bound(), {"1.2": "2"})
        self.assertEqual({(self.out / "blobs" / name).read_bytes() for name in (sha(self.eml), sha(self.attachment))},
                         {self.eml, self.attachment})
        before = self.state()
        self.assertTrue(self._import())
        self.assertEqual(self.state(), before)

    def test_message_row_comes_from_the_message_not_from_the_receipt(self):
        self._import()
        row, = self.rows("SELECT account,folder,uidvalidity,uid,eml_sha256,account_provenance_status,headers FROM mail_messages")
        self.assertEqual(row[:6], ("synthetic-account", "INBOX", 9, 64, sha(self.eml), "configured_namespace_unattested"))
        headers = json.loads(row[6])
        self.assertEqual(dict(headers["fields"])["Subject"], "Synthetic fixture")
        self.assertIs(headers["provider_attested"], False)
        self.assertNotIn(self.receipt["headers"]["subject"], row[6])

    def test_the_same_receipt_at_another_path_keeps_the_first_path(self):
        """The first export may be pruned after the save."""
        self._import()
        before, first = self.state(), self.receipt_path
        self.receipt_path = first.rename(self.base / "moved.json")
        self.assertTrue(self._import())
        self.assertEqual(self.state(), before)
        self.assertEqual({json.loads(text)["export_receipt_path"] for text, in self.rows("SELECT evidence FROM occurrences")}, {str(first)})

    def test_another_place_with_the_same_bytes_adds_occurrences_not_originals(self):
        """Another number, another folder, or the same number after the mailbox was numbered anew (UIDVALIDITY)."""
        self._import()
        originals = self.rows("SELECT * FROM originals")
        for messages, change in enumerate(({"uid": 65}, {"folder": "Archive"}, {"uidvalidity": 10}), 2):
            with self.subTest(change=change):
                self.receipt_path.write_text(json.dumps(dict(self.receipt, **change)))
                self.assertFalse(self._import())
                self.assertEqual(self.rows("SELECT count(*) FROM mail_messages"), [(messages,)])
                self.assertEqual(self.rows("SELECT count(*) FROM occurrences"), [(2 * messages,)])
                self.assertEqual(self.rows("SELECT * FROM originals"), originals)

    def test_malformed_hash_escape_and_symlink_rejected_without_mutation(self):
        variants = [
            ({"complete": False}, "incomplete_receipt"),
            ({"original_eml": {**self.receipt["original_eml"], "sha256": "bad"}}, "invalid_sha256"),
            ({"original_eml": {**self.receipt["original_eml"], "sha256": "0" * 64}}, "source_hash_mismatch"),
            ({"original_eml": {**self.receipt["original_eml"], "path": "../outside.eml"}}, "source_path_escape"),
        ]
        for patch, code in variants:
            with self.subTest(patch=patch):
                self.receipt_path.write_text(json.dumps(dict(self.receipt, **patch)))
                self.assert_refused(code)
        link = self.root / "mail" / "linked.eml"
        link.symlink_to(self.root / "mail" / "message.eml")
        self.receipt["original_eml"]["path"] = "mail/linked.eml"
        self._write_receipt()
        self.assert_refused("mail_delta_io_or_ledger_error")

    def test_path_only_exclusion_blocks_import(self):
        self.quarantine(str(self.root / "mail" / "message.eml"))
        self.assert_refused("quarantined_path")

    def test_relative_exclusion_blocks_absolute_receipt_path(self):
        self.receipt["original_eml"]["path"] = str(self.root / "mail" / "message.eml")
        self.quarantine("mail/message.eml")
        self._write_receipt()
        self.assert_refused("quarantined_path")

    def test_sanitized_exporter_metadata_and_absolute_paths(self):
        self.receipt["original_eml"]["path"] = str(self.root / "mail" / "message.eml")
        self.receipt["attachments"][0]["path"] = str(self.root / "mail" / "attachment.pdf")
        self.receipt["attachments"][0]["part"] = "1.2"
        self._write_receipt()
        self._import()
        self.assertEqual((set(self.places()), self.bound()), ({None, "1.2"}, {"1.2": "1.2"}))

    def test_ambiguous_unnamed_inline_text_fails_closed(self):
        for subtype in ("calendar", "csv"):
            with self.subTest(subtype=subtype):
                message = EmailMessage()
                message["From"] = "synthetic@example.invalid"
                message.set_content("Synthetic body")
                message.add_alternative("synthetic,structured,text", subtype=subtype)
                message.add_attachment(self.attachment, maintype="application",
                                       subtype="pdf", filename="synthetic.pdf")
                raw = message.as_bytes()
                (self.root / "mail" / "message.eml").write_bytes(raw)
                self.receipt["original_eml"].update(bytes=len(raw), sha256=sha(raw))
                self.receipt["bytes"] = len(raw)
                self._write_receipt()
                self.assert_refused("ambiguous_inline_text_part")

    def test_extra_inline_plain_or_html_under_mixed_fails_closed(self):
        for subtype in ("plain", "html"):
            with self.subTest(subtype=subtype):
                message = EmailMessage()
                message["From"] = "synthetic@example.invalid"
                message.set_content("Primary body")
                message.make_mixed()
                extra = EmailMessage()
                extra.set_content("Extra inline record", subtype=subtype)
                message.attach(extra)
                message.add_attachment(self.attachment, maintype="application",
                                       subtype="pdf", filename="synthetic.pdf")
                raw = message.as_bytes()
                (self.root / "mail" / "message.eml").write_bytes(raw)
                self.receipt["original_eml"].update(bytes=len(raw), sha256=sha(raw))
                self.receipt["bytes"] = len(raw)
                self._write_receipt()
                self.assert_refused("ambiguous_inline_body_part")

    def test_alternative_body_with_attachment_is_allowed(self):
        message = EmailMessage()
        message["From"] = "synthetic@example.invalid"
        message.set_content("Primary body")
        message.add_alternative("<p>Primary body</p>", subtype="html")
        message.add_attachment(self.attachment, maintype="application",
                               subtype="pdf", filename="synthetic.pdf")
        raw = message.as_bytes()
        (self.root / "mail" / "message.eml").write_bytes(raw)
        self.receipt["original_eml"].update(bytes=len(raw), sha256=sha(raw))
        self.receipt["bytes"] = len(raw)
        self._write_receipt()
        self._import()
        self.assertEqual(self.bound(), {"1.2": "2"})
        self.assertEqual(self.places()["1.2"], (sha(self.attachment), sha(raw)))

    def test_attachment_metadata_must_match_mime(self):
        for field, value, code in (("filename", "wrong.csv", "export_filename_mismatch"),
                                   ("original_filename", "wrong.csv", "mime_filename_mismatch"),
                                   ("content_type", "text/csv", "mime_content_type_mismatch")):
            with self.subTest(field=field):
                original = self.receipt["attachments"][0][field]
                self.receipt["attachments"][0][field] = value
                self._write_receipt()
                self.assert_refused(code)
                self.receipt["attachments"][0][field] = original

    def test_safe_filename_contract_and_exporter_name_binding(self):
        self.assertEqual(mail_delta.safe_filename("../folder\\record report?.pdf"),
                         "record_report_.pdf")
        self.assertEqual(mail_delta.safe_filename("..."), "attachment.bin")
        self.assertEqual(mail_delta.safe_filename(None), "attachment.bin")
        self.assertEqual(mail_delta.safe_filename("a" * 120 + ".pdf"), "a" * 100)
        original_name = "folder\\record report?.pdf"
        export_name = mail_delta.safe_filename(original_name)
        message = EmailMessage()
        message["From"] = "synthetic@example.invalid"
        message.set_content("Synthetic body")
        message.add_attachment(self.attachment, maintype="application",
                               subtype="pdf", filename=original_name)
        raw = message.as_bytes()
        (self.root / "mail" / "message.eml").write_bytes(raw)
        (self.root / "mail" / export_name).write_bytes(self.attachment)
        self.receipt["original_eml"].update(bytes=len(raw), sha256=sha(raw))
        self.receipt["bytes"] = len(raw)
        self.receipt["attachments"][0].update(path="mail/" + export_name,
                                              filename=export_name,
                                              original_filename=original_name)
        self._write_receipt()
        self._import()
        self.assertEqual(self.places()["1.2"], (sha(self.attachment), sha(raw)))

    def test_unicode_original_filename_uses_exporter_sanitization(self):
        original_name = "R\u00e9sum\u00e9 2026?.pdf"
        export_name = mail_delta.safe_filename(original_name)
        self.assertEqual(export_name, "R_sum__2026_.pdf")
        message = EmailMessage()
        message["From"] = "synthetic@example.invalid"
        message.set_content("Synthetic body")
        message.add_attachment(self.attachment, maintype="application",
                               subtype="pdf", filename=original_name)
        raw = message.as_bytes()
        (self.root / "mail" / "message.eml").write_bytes(raw)
        (self.root / "mail" / export_name).write_bytes(self.attachment)
        self.receipt["original_eml"].update(bytes=len(raw), sha256=sha(raw))
        self.receipt["bytes"] = len(raw)
        self.receipt["attachments"][0].update(path="mail/" + export_name,
                                              filename=export_name,
                                              original_filename=original_name)
        self._write_receipt()
        self._import()
        kept, = (self.out / "verification-receipts").iterdir()
        attachment, = json.loads(kept.read_bytes())["attachments"]
        self.assertEqual((attachment["original_filename"], attachment["filename"]), (original_name, export_name))

    def test_identical_bytes_at_two_parts_keep_distinct_provenance(self):
        message = EmailMessage()
        message["From"] = "synthetic@example.invalid"
        message.set_content("Synthetic body")
        names = ("copy-one.pdf", "copy-two.pdf")
        for name in names:
            message.add_attachment(self.attachment, maintype="application",
                                   subtype="pdf", filename=name)
            (self.root / "mail" / name).write_bytes(self.attachment)
        raw = message.as_bytes()
        (self.root / "mail" / "message.eml").write_bytes(raw)
        self.receipt["original_eml"].update(bytes=len(raw), sha256=sha(raw))
        self.receipt["bytes"] = len(raw)
        self.receipt["attachments"] = [
            {"part": part, "path": "mail/" + name, "bytes": len(self.attachment),
             "sha256": sha(self.attachment), "filename": name,
             "original_filename": name, "content_type": "application/pdf"}
            for part, name in enumerate(names, 2)
        ]
        self._write_receipt()
        self._import()
        self.assertEqual(self.places(), {None: (sha(raw), None), **dict.fromkeys(("1.2", "1.3"), (sha(self.attachment), sha(raw)))})
        self.assertEqual(self.bound(), {"1.2": 2, "1.3": 3})
        self.assertEqual(self.rows("SELECT count(*) FROM originals"), [(2,)])
        before = self.state()
        self.assertTrue(self._import())
        self.assertEqual(self.state(), before)

    def test_exact_source_sha_and_size_mismatches_reject_without_promotion(self):
        cases = (("eml_sha", "source_hash_mismatch"),
                 ("eml_size", "source_size_mismatch"),
                 ("attachment_sha", "source_hash_mismatch"),
                 ("attachment_size", "source_size_mismatch"))
        for case, code in cases:
            with self.subTest(case=case):
                original = json.loads(json.dumps(self.receipt))
                if case == "eml_sha":
                    self.receipt["original_eml"]["sha256"] = "0" * 64
                elif case == "eml_size":
                    self.receipt["original_eml"]["bytes"] += 1
                    self.receipt["bytes"] += 1
                elif case == "attachment_sha":
                    self.receipt["attachments"][0]["sha256"] = "0" * 64
                else:
                    self.receipt["attachments"][0]["bytes"] += 1
                self._write_receipt()
                self.assert_refused(code)
                self.receipt = original

    def test_store_open_to_others_is_refused(self):
        self.out.chmod(0o755)
        self.assert_refused("output_not_owner_only")

    def test_refusal_is_a_fixed_code_without_words_of_the_mail(self):
        marker = "SYNTHETIC-PRIVATE-NARRATIVE-MARKER"
        self.receipt["headers"]["subject"] = marker
        self.receipt["original_eml"]["path"] = "../" + marker + ".eml"
        self._write_receipt()
        self.assert_refused("source_path_escape")

    def test_conflicting_identity_fails_closed(self):
        self._import()
        changed = self.eml + b"\nsynthetic extra byte"
        (self.root / "mail" / "changed.eml").write_bytes(changed)
        self.receipt["original_eml"] = {"path": "mail/changed.eml",
                                        "bytes": len(changed), "sha256": sha(changed)}
        self.receipt["bytes"] = len(changed)
        self._write_receipt()
        self.assert_refused("existing_blob_invalid")

    def test_no_attachment_receipt(self):
        message = EmailMessage()
        message["From"] = "synthetic@example.invalid"
        message.set_content("Synthetic body only")
        raw = message.as_bytes()
        (self.root / "mail" / "message.eml").write_bytes(raw)
        self.receipt["original_eml"].update(bytes=len(raw), sha256=sha(raw))
        self.receipt["bytes"] = len(raw)
        self.receipt["attachments"] = []
        self._write_receipt()
        self._import()
        self.assertEqual(self.places(), {None: (sha(raw), None)})

    def test_complete_receipt_cannot_omit_mime_attachment(self):
        self.receipt["attachments"] = []
        self._write_receipt()
        self.assert_refused("unlisted_mime_attachment")

    def test_message_body_cannot_be_attachment(self):
        body = b"Synthetic body\n"
        (self.root / "mail" / "body.txt").write_bytes(body)
        self.receipt["attachments"] = [{"part": "1", "path": "mail/body.txt",
                                        "bytes": len(body), "sha256": sha(body),
                                        "filename": "body.txt"}]
        self._write_receipt()
        self.assert_refused("missing_or_mismatched_mime_part")

    def test_nested_full_walk_integer_parts_and_wrong_index(self):
        message = EmailMessage()
        message["From"] = "synthetic@example.invalid"
        message.make_mixed()
        related = EmailMessage()
        related.make_related()
        alternative = EmailMessage()
        alternative.make_alternative()
        body = EmailMessage()
        body.make_alternative()
        plain = EmailMessage()
        plain.set_content("Synthetic body")
        body.attach(plain)
        alternative.attach(body)
        related.attach(alternative)
        entries = []
        for n in range(6):
            data = b"\x89PNG\r\n\x1a\nsynthetic-" + bytes([n])
            name = "inline-" + str(n) + ".png"
            image = EmailMessage()
            image.set_content(data, maintype="image", subtype="png")
            image.add_header("Content-Disposition", "inline", filename=name)
            related.attach(image)
            entries.append((data, name, "image/png"))
        message.attach(related)
        for n in range(2):
            data = b"%PDF-1.4\nsynthetic-" + bytes([n])
            name = "record-" + str(n) + ".pdf"
            pdf = EmailMessage()
            pdf.set_content(data, maintype="application", subtype="pdf")
            pdf.add_header("Content-Disposition", "attachment", filename=name)
            message.attach(pdf)
            entries.append((data, name, "application/pdf"))
        walk = list(enumerate(message.walk()))
        self.assertEqual([n for n, part in walk if part.get_content_type() in
                          {"image/png", "application/pdf"}], list(range(5, 13)))
        raw = message.as_bytes()
        (self.root / "mail" / "message.eml").write_bytes(raw)
        self.receipt["original_eml"].update(bytes=len(raw), sha256=sha(raw))
        self.receipt["bytes"] = len(raw)
        attachments = []
        for part, (data, name, content_type) in enumerate(entries, 5):
            (self.root / "mail" / name).write_bytes(data)
            attachments.append({"part": part, "path": "mail/" + name,
                                "bytes": len(data), "sha256": sha(data),
                                "filename": name, "original_filename": name,
                                "content_type": content_type})
        self.receipt["attachments"] = attachments
        self._write_receipt()
        self._import()
        wanted = {**{"1.1." + str(n + 2): n + 5 for n in range(6)}, "1.2": 11, "1.3": 12}
        self.assertEqual(self.bound(), wanted)
        self.assertEqual(self.places(), {None: (sha(raw), None), **{
            place: (attachments[part - 5]["sha256"], sha(raw)) for place, part in wanted.items()}})
        self.receipt["uid"] = 65
        self.receipt["attachments"][0]["part"] = 99
        self._write_receipt()
        self.assert_refused("missing_or_mismatched_mime_part")

    def test_wrong_part_cannot_bind_by_hash(self):
        self.receipt["attachments"][0]["part"] = "99"
        self._write_receipt()
        self.assert_refused("missing_or_mismatched_mime_part")

    def test_receipt_bytes_must_equal_eml_bytes(self):
        self.receipt["bytes"] = 0
        self._write_receipt()
        self.assert_refused("receipt_bytes_mismatch")

    def test_blob_seal_conflict_is_safe_rejection(self):
        blob = self.out / "blobs" / sha(self.attachment)
        blob.write_bytes(b"corrupt synthetic preexisting blob")
        blob.chmod(0o400)
        self.assert_refused("existing_blob_invalid")
        self.assertFalse((self.out / "blobs" / sha(self.eml)).exists())
        self.assertEqual(blob.read_bytes(), b"corrupt synthetic preexisting blob")

    def test_replay_must_reverify_existing_blob(self):
        self._import()
        blob = self.out / "blobs" / sha(self.eml)
        blob.chmod(0o600)
        blob.write_bytes(b"corrupt synthetic blob")
        self.assert_refused("existing_blob_invalid")

    def test_replay_must_reverify_the_receipt_copy(self):
        self._import()
        copy, = (self.out / "verification-receipts").iterdir()
        copy.chmod(0o600)
        copy.write_bytes(b"changed proof")
        before = self.state()
        with self.assertRaisesRegex(ValueError, "^verification_receipt_conflict$"):
            self._import()
        self.assertEqual(self.state(), before)

    def test_large_original_leaves_only_its_evidence_in_the_ledger(self):
        """The stage takes 4 MiB of content at most; a bigger original is hashed in the store."""
        self.attachment = b"synthetic large bytes\n" * 300000
        self.assertGreater(len(self.attachment), 4 * 1024 * 1024)
        message = EmailMessage()
        message.set_content("Synthetic body")
        message.add_attachment(self.attachment, maintype="application", subtype="pdf", filename="synthetic.pdf")
        raw = message.as_bytes()
        (self.root / "mail" / "message.eml").write_bytes(raw)
        (self.root / "mail" / "attachment.pdf").write_bytes(self.attachment)
        self.receipt.update(bytes=len(raw), original_eml={"path": "mail/message.eml", "bytes": len(raw), "sha256": sha(raw)})
        self.receipt["attachments"][0].update(bytes=len(self.attachment), sha256=sha(self.attachment))
        self._write_receipt()
        self._import()
        self.assertEqual(self.rows("SELECT count(*) FROM stage_state WHERE stage='preserve' AND status='done'"), [(2,)])
        self.assertLess(self.rows("SELECT max(length(payload)) FROM stage_artifacts")[0][0], 64 * 1024)

    def test_replay_missing_blob_fails_closed(self):
        self._import()
        (self.out / "blobs" / sha(self.attachment)).unlink()
        self.assert_refused("existing_blob_invalid")


if __name__ == "__main__":
    unittest.main()
