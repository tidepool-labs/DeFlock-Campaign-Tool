"""T13 receipt tooling (G D3-A / D4-A, 2026-10-20). Synthetic fixtures only.

* ``FailureManifestTests``: ``scripts/extract_failure_manifest.py`` itemizes the
  failed documents of the newest extract run by hashes, ledger ids, uid numbers, a
  UTC date and a fixed sender-domain class, with no address, domain or text.
* ``LegacyReceiptFormTests``: pre-T4 identities bind ``export_receipt_path`` to the
  intake verification copy of the receipt, with no ``objects`` beside it. The
  format of their attachments comes from the receipt entry and the canonical
  original (``eml_export.attachment_forms(heads=)``, ``Pipeline._form``) instead of
  an EXTRACT_ERROR.

No Docker, network, mailbox, TEST copy or live data is used.
"""
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile
import unittest

from campaign_tool.records import mail_adoption
from campaign_tool.records.intake import eml_export
from campaign_tool.records.run import Pipeline
from tests.records.test_t12_harness_strictness import make_project, write_private, write_receipt
from tests.runner.helpers import tiny_pdf

SPEC = importlib.util.spec_from_file_location(
    "extract_failure_manifest", Path(__file__).resolve().parents[2] / "scripts" / "extract_failure_manifest.py")
manifest = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(manifest)


def sha256_file(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def adopt(project):
    root = Pipeline(project / "processing-v1").root.path
    return mail_adoption.adopt(root, project / "mail-history", apply=True,
                               config_path=project / ".t4-adoption-config-v1.json")


def query(ledger, sql, *args):
    con = sqlite3.connect(Path(ledger).as_uri() + "?mode=ro&immutable=1", uri=True)
    try:
        return con.execute(sql, args).fetchall()
    finally:
        con.close()


def make_manifest_project(base, documents, mails, occurrences):
    project = base / "records-project"
    runs = project / "processing-v1" / "runs"
    runs.mkdir(parents=True, mode=0o700)
    con = sqlite3.connect(project / "processing-v1" / "ledger.sqlite")
    con.executescript(
        "CREATE TABLE occurrences(id TEXT PRIMARY KEY, original_sha256 TEXT, kind TEXT, source_ref TEXT,"
        " parent_occurrence_id TEXT, acquired_at TEXT, acquisition_method TEXT, evidence TEXT);"
        "CREATE TABLE mail_messages(id TEXT PRIMARY KEY, account TEXT, folder TEXT, uidvalidity INTEGER,"
        " uid INTEGER, message_id TEXT, eml_sha256 TEXT, headers TEXT, received_at TEXT,"
        " account_provenance_status TEXT);")
    con.executemany("INSERT INTO occurrences VALUES(?,?,?,?,?,?,?,?)", occurrences)
    con.executemany("INSERT INTO mail_messages VALUES(?,?,?,?,?,?,?,?,?,?)", mails)
    con.commit()
    con.close()
    old = runs / "extract-run_old.json"
    write_private(old, json.dumps({"documents": [{"original_sha256": "9" * 64, "form": "pdf",
                                                  "outcome": "EXTRACT_ERROR"}]}).encode())
    os.utime(old, (1, 1))
    write_private(runs / "extract-run_new.json", json.dumps({"documents": documents}).encode())
    return project


def headers(sender, date="Tue, 29 Sep 2026 23:30:00 -0700"):
    fields = [["From", sender], ["To", "organizer@campaign.example.invalid"],
              ["Subject", "Synthetic secret subject"]] + ([["Date", date]] if date else [])
    return json.dumps({"schema": "verified-eml-headers-v1", "fields": fields})


class FailureManifestTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="t13-manifest-")
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        eml, pdf, ok, parent = "a" * 64, "b" * 64, "c" * 64, "d" * 64
        documents = [{"original_sha256": eml, "form": None, "outcome": "CORRUPT_DOCUMENT"},
                     {"original_sha256": pdf, "form": "pdf", "outcome": "EXTRACT_ERROR"},
                     {"original_sha256": ok, "form": "pdf", "outcome": "EXTRACTED"},
                     {"original_sha256": "e" * 64, "form": "pdf", "outcome": "AWAITING_OCR"}]
        mails = [("mail-1", "acct", "Records/Agency", 900, 31, "<m1@portal.example.invalid>", eml,
                  headers("Clerk <clerk@nextrequest.com>"), None, "x"),
                 ("mail-2", "acct", "INBOX", 900, 32, None, parent,
                  headers("person@gmail.com", date=None), "2026-09-30T01:02:03+00:00", "x")]
        evidence = lambda receipt: json.dumps({"receipt_sha256": receipt, "export_receipt_path": "/x"})
        occurrences = [("o-eml", eml, "mail", "{}", None, None, "verified_mail_export", evidence("1" * 64)),
                       ("o-parent", parent, "mail", "{}", None, None, "verified_mail_export", evidence("2" * 64)),
                       ("o-pdf", pdf, "attachment", "{}", "o-parent", None, "verified_mail_export",
                        evidence("2" * 64))]
        self.project = make_manifest_project(self.base, documents, mails, occurrences)

    def test_itemizes_each_failed_document_of_the_newest_run(self):
        result = manifest.itemize(self.project)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["by_code"], {"CORRUPT_DOCUMENT": 1, "EXTRACT_ERROR": 1})
        self.assertEqual(result["documents_listed"], 4)
        self.assertEqual(result["extract_list_sha256"],
                         sha256_file(self.project / "processing-v1" / "runs" / "extract-run_new.json"))
        eml, pdf = result["documents"]
        self.assertEqual((eml["code"], eml["original_sha256"], eml["occurrence_kinds"]),
                         ("CORRUPT_DOCUMENT", "a" * 64, ["mail"]))
        self.assertEqual(eml["mail"], {
            "via": "self", "mail_message_id": "mail-1", "uidvalidity": 900, "uid": 31,
            "folder_sha256": hashlib.sha256(b"Records/Agency").hexdigest(),
            "message_id_sha256": hashlib.sha256(b"<m1@portal.example.invalid>").hexdigest(),
            "receipt_sha256": "1" * 64, "date_utc": "2026-09-30", "received_at_date": None,
            "sender_domain_class": "records_portal"})
        # An attachment is itemized by the mail it came from.
        self.assertEqual((pdf["code"], pdf["form"], pdf["mail"]["via"], pdf["mail"]["uid"]),
                         ("EXTRACT_ERROR", "pdf", "parent_mail", 32))
        self.assertEqual((pdf["mail"]["date_utc"], pdf["mail"]["received_at_date"],
                          pdf["mail"]["message_id_sha256"], pdf["mail"]["sender_domain_class"]),
                         (None, "2026-09-30", None, "webmail"))

    def test_no_address_domain_folder_or_text_leaves_the_ledger(self):
        text = json.dumps(manifest.itemize(self.project))
        for needle in ("clerk", "nextrequest", "gmail", "person", "Records/Agency", "INBOX", "Synthetic",
                       "portal.example", "campaign.example", "acct"):
            self.assertNotIn(needle, text)

    def test_sender_domain_classes_are_fixed(self):
        cases = {"a@x.ca.gov": "government", "a@co.slo.ca.us": "government", "a@city.gov.uk": "government",
                 "a@flocksafety.com": "flock_vendor", "a@mail.flocksafety.com": "flock_vendor",
                 "a@x.govqa.us": "records_portal", "a@yahoo.com": "webmail", "a@example.org": "organization",
                 "a@vendor.com": "commercial", "a@x.invalid": "other", "not an address": "unparseable",
                 "a@localhost": "unparseable", None: "absent"}
        for value, expected in cases.items():
            with self.subTest(value):
                self.assertEqual(manifest.sender_class(value), expected)
                self.assertIn(expected, manifest.SENDER_CLASSES)

    def test_failure_codes_match_the_engine(self):
        from campaign_tool.records import native_extract
        self.assertEqual(set(manifest.FAILED), native_extract.FAILED)

    def test_refuses_without_an_extract_list(self):
        for path in (self.project / "processing-v1" / "runs").iterdir():
            path.unlink()
        with self.assertRaises(manifest.Refused) as caught:
            manifest.itemize(self.project)
        self.assertEqual(str(caught.exception), "extract_list_missing")


class LegacyReceiptFormTests(unittest.TestCase):
    """Pre-T4 identity: export_receipt_path is the intake verification copy (no objects beside it)."""

    def setUp(self):
        os.umask(0o077)
        temp = tempfile.TemporaryDirectory(prefix="t13-forms-")
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()

    def test_attachment_forms_from_heads_without_objects(self):
        mail = self.base / "mail-history"
        (mail / "receipts").mkdir(parents=True, mode=0o700)
        pdf = tiny_pdf()
        write_receipt(mail, 41, body="Synthetic.\n", attachments=[("letter.pdf", pdf)])
        receipt = next((mail / "receipts").glob("*.json"))
        copy = self.base / "intake" / "verification-receipts" / sha256_file(receipt)
        copy.parent.mkdir(parents=True, mode=0o700)
        shutil.copy2(receipt, copy)
        pdf_sha = hashlib.sha256(pdf).hexdigest()
        self.assertEqual(eml_export.attachment_forms(receipt)[pdf_sha], "pdf")
        with self.assertRaises(OSError):
            eml_export.attachment_forms(copy)  # what EXTRACT_ERROR came from
        self.assertEqual(eml_export.attachment_forms(copy, heads={pdf_sha: pdf}), {pdf_sha: "pdf"})
        self.assertEqual(eml_export.attachment_forms(copy, heads={"0" * 64: pdf}), {})

    def test_pipeline_form_of_a_pre_t4_attachment(self):
        project = make_project(self.base)
        adopt(project)
        pipeline = Pipeline(project / "processing-v1")
        ledger = pipeline.root.ledger
        rows = query(ledger, "SELECT id, original_sha256, evidence FROM occurrences WHERE kind='attachment' "
                             "AND acquisition_method='verified_mail_export'")
        pdf_rows = [row for row in rows if pipeline._form(row[1], pipeline._original(row[1])) == "pdf"]
        self.assertTrue(pdf_rows)
        oid, subject, evidence = pdf_rows[0]
        evidence = json.loads(evidence)
        evidence["export_receipt_path"] = evidence["verification_receipt_path"]
        self.assertFalse((Path(evidence["export_receipt_path"]).parent.parent / "objects").exists())
        con = sqlite3.connect(ledger)
        with con:
            con.execute("UPDATE occurrences SET evidence=? WHERE id=?", (json.dumps(evidence), oid))
        con.close()
        self.assertEqual(pipeline._form(subject, pipeline._original(subject)), "pdf")


if __name__ == "__main__":
    unittest.main()
