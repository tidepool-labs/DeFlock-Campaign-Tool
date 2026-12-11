"""Synthetic regressions for coded-gap reporting in records adopt-mail.

G decision 2026-10-19 (T4 option c): adopt everything adoptable; a receipt the
canonical backend cannot adopt under its current contract (its EML already
declared as an unresolved legacy original, or an unsupported message/rfc822
part) is a *coded gap*: classified read-only, reported by stable code in every
dry-run, apply and run summary, counted and never dropped, and never passed to
the backend. Only the accepted classes are non-blocking; any other coded gap
still exits 3.

Everything is synthetic; no private inputs, mailbox or network.
"""
from email.message import EmailMessage
from email.policy import SMTP
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest import mock

from campaign_tool.records import mail_adoption
from campaign_tool.records.intake import eml_export, mail_delta
from campaign_tool.records.ledger import store
from campaign_tool.records.run import Pipeline
from tests.records.test_mail_adoption import write_private
from tests.records.test_mail_adoption_recovery import CLI, run_python, tree
from tests.records.test_mail_adoption_regression import _blob, synthetic_receipt


def rfc822_receipt(mail_root, *, uid, validity=900):
    """Legacy-shape receipt whose EML forwards a message as a message/rfc822 part."""
    inner = EmailMessage()
    inner["From"] = "clerk@agency.example.invalid"
    inner["To"] = "records@agency.example.invalid"
    inner["Subject"] = "Synthetic forwarded message %d" % uid
    inner.set_content("Forwarded synthetic body.\n")
    outer = EmailMessage()
    outer["From"] = "records@adopt.example.invalid"
    outer["To"] = "organizer@campaign.example.invalid"
    outer["Subject"] = "Synthetic forward %d" % uid
    outer["Message-ID"] = "<adopt-forward-%d@adopt.example.invalid>" % uid
    outer.set_content("See the forwarded message.\n")
    outer.add_attachment(inner)
    for index, part in enumerate(outer.walk()):
        if part.is_multipart():
            part.set_boundary("synthetic-forward-%d-boundary-%d" % (uid, index))
    raw = outer.as_bytes(policy=SMTP)
    receipt = {"complete": True, "account_id": "synthetic-adopt-account", "folder": "Adoption",
               "uidvalidity": validity, "uid": uid, "bytes": len(raw),
               "internaldate": "2026-01-02T03:04:05Z", "original_eml": _blob(mail_root, raw),
               "attachments": []}
    key = hashlib.sha256(json.dumps(
        [receipt[k] for k in ("account_id", "folder", "uidvalidity", "uid")]).encode()).hexdigest()
    path = mail_root / "receipts" / (key + ".json")
    eml_export._ensure_private(path, (json.dumps(receipt, sort_keys=True) + "\n").encode())
    return path, receipt


def raw_receipt(mail_root, raw, *, uid, validity=900, folder="Adoption", account="synthetic-adopt-account"):
    """Legacy-shape receipt around exact synthetic EML bytes."""
    receipt = {"complete": True, "account_id": account, "folder": folder,
               "uidvalidity": validity, "uid": uid, "bytes": len(raw),
               "internaldate": "2026-01-02T03:04:05Z", "original_eml": _blob(mail_root, raw),
               "attachments": []}
    key = hashlib.sha256(json.dumps(
        [receipt[k] for k in ("account_id", "folder", "uidvalidity", "uid")]).encode()).hexdigest()
    path = mail_root / "receipts" / (key + ".json")
    eml_export._ensure_private(path, (json.dumps(receipt, sort_keys=True) + "\n").encode())
    return path, receipt


VALID_DSN = ("Reporting-MTA: dns;relay.example.invalid\r\n\r\n"
             "Final-Recipient: rfc822;gone@agency.example.invalid\r\nAction: failed\r\nStatus: 5.1.10\r\n"
             "\r\n")  # trailing blank line: an empty third block, as in the real hosted-mail bounce
LETTER = ("From: records@adopt.example.invalid\r\nTo: gone@agency.example.invalid\r\n"
          "Subject: synthetic letter\r\nMessage-ID: <letter-1@adopt.example.invalid>\r\nMIME-Version: 1.0\r\n"
          "Content-Type: multipart/alternative; boundary=\"l\"\r\n\r\n"
          "--l\r\nContent-Type: text/plain\r\n\r\nSynthetic letter body.\r\n"
          "--l\r\nContent-Type: text/html\r\n\r\n<p>Synthetic letter body.</p>\r\n--l--\r\n")
# Our own Sent copy of LETTER, as the mail export holds it (the bounce returns these bytes).
SENT_UID = 50


def sent_copy(message_id):
    """The lookup _is_delivery_report gets when LETTER is in our Sent folder."""
    return LETTER.encode() if message_id == "<letter-1@adopt.example.invalid>" else None


# The reviewer's case: LETTER's headers and MIME shape unchanged, but its text forwards an
# agency response inline. Without (or unlike) our Sent copy it must keep blocking.
LETTER_FORWARDING_RECORD = LETTER.replace(
    "Synthetic letter body.", "Synthetic letter body.\r\n---- Forwarded: responsive record text, log entries.")
PDF = "Content-Type: application/pdf\r\nContent-Transfer-Encoding: base64\r\n\r\nJVBERi0xLjQK\r\n"
# The returned original carries an UNNAMED inline agency PDF next to its text body.
LETTER_WITH_RECORD = ("From: clerk@agency.example.invalid\r\nTo: records@adopt.example.invalid\r\n"
                      "Subject: synthetic records\r\nMIME-Version: 1.0\r\n"
                      "Content-Type: multipart/mixed; boundary=\"m\"\r\n\r\n"
                      "--m\r\nContent-Type: text/plain\r\n\r\nRecords below.\r\n"
                      "--m\r\n" + PDF + "--m--\r\n")
# An agency response whose record is its plain-text body (no attachable part at all).
AGENCY_TEXT_REPLY = ("From: clerk@agency.example.invalid\r\nTo: records@adopt.example.invalid\r\n"
                     "Subject: synthetic response\r\nMIME-Version: 1.0\r\nContent-Type: text/plain\r\n\r\n"
                     "Responsive record text: synthetic log entries.\r\n")


def bounce_eml(uid, *, report_type="delivery-status", dsn=VALID_DSN, returned=LETTER, extra="",
               returned_type="message/rfc822", readable="Delivery has failed."):
    """RFC 6522 non-delivery report shaped like the real hosted-mail bounce (12-11): readable
    text in a multipart/alternative under multipart/report, delivery-status, returned message.
    Keyword arguments change exactly one element for the malformed variants."""
    return ("From: postmaster@relay.example.invalid\r\nTo: records@adopt.example.invalid\r\n"
            "Subject: Undeliverable: synthetic letter %d\r\n"
            "Message-ID: <bounce-%d@relay.example.invalid>\r\nMIME-Version: 1.0\r\n"
            "Content-Type: multipart/report; report-type=%s; boundary=\"r\"\r\n\r\n"
            "--r\r\nContent-Type: multipart/alternative; boundary=\"a\"\r\n\r\n"
            "--a\r\nContent-Type: text/plain; charset=us-ascii\r\n\r\n%s\r\n"
            "--a\r\nContent-Type: text/html; charset=us-ascii\r\n\r\n<p>%s</p>\r\n"
            "--a--\r\n"
            "--r\r\nContent-Type: message/delivery-status\r\n\r\n%s\r\n"
            "--r\r\nContent-Type: %s\r\n\r\n%s"
            "%s--r--\r\n" % (uid, uid, report_type, readable, readable, dsn, returned_type, returned,
                             extra)).encode()


class _Everything:
    """Stands in for REVIEWED_DELIVERY_REPORTS as if a person had listed every digest, so a
    test shows the structural checks alone still refuse a report."""
    def __contains__(self, digest):
        return True


def reviewed(*emls):
    """Patch REVIEWED_DELIVERY_REPORTS (in-process only) to exactly these EMLs' digests."""
    return mock.patch.object(mail_adoption, "REVIEWED_DELIVERY_REPORTS",
                             frozenset(hashlib.sha256(raw).hexdigest() for raw in emls))


def every_digest_reviewed():
    return mock.patch.object(mail_adoption, "REVIEWED_DELIVERY_REPORTS", _Everything())


# Each must stay blocking: (uid, why, bytes).
NOT_A_BOUNCE = (
    (80, "other report-type with an attached agency PDF",
     bounce_eml(80, report_type="x-agency-records",
                extra="--r\r\nContent-Disposition: attachment; filename=\"records.pdf\"\r\n" + PDF)),
    (81, "valid bounce plus an attached agency PDF part",
     bounce_eml(81, extra="--r\r\nContent-Disposition: attachment; filename=\"records.pdf\"\r\n" + PDF)),
    (82, "status part without the required fields, returned message hides an inline record",
     bounce_eml(82, dsn="X-Unrelated: 1\r\n", returned=LETTER_WITH_RECORD)),
    (83, "status part without Reporting-MTA",
     bounce_eml(83, dsn=VALID_DSN.split("\r\n\r\n", 1)[1])),
    (84, "delivered, not failed",
     bounce_eml(84, dsn=VALID_DSN.replace("Action: failed", "Action: delivered")
                .replace("5.1.10", "2.0.0"))),
    (85, "valid status, returned message hides an unnamed inline record",
     bounce_eml(85, returned=LETTER_WITH_RECORD)),
    (86, "read receipt (disposition-notification) is not accepted",
     bounce_eml(86, report_type="disposition-notification")),
    (87, "empty Reporting-MTA and Final-Recipient values, Action failed, Status 5.1.10",
     bounce_eml(87, dsn="Reporting-MTA: \r\n\r\nFinal-Recipient: \r\nAction: failed\r\nStatus: 5.1.10\r\n")),
    (88, "Reporting-MTA type without a name",
     bounce_eml(88, dsn=VALID_DSN.replace("dns;relay.example.invalid", "dns;"))),
    (89, "Final-Recipient value is not an address",
     bounce_eml(89, dsn=VALID_DSN.replace("rfc822;gone@agency.example.invalid", "rfc822;gone"))),
    (90, "returned message is an agency response whose record is its plain-text body",
     bounce_eml(90, returned=AGENCY_TEXT_REPLY)),
    (91, "returned letter was not sent to the failed recipient",
     bounce_eml(91, returned=LETTER.replace("To: gone@", "To: other@"))),
    (92, "headers-only returned part (only a returned own letter is accepted)",
     bounce_eml(92, returned_type="text/rfc822-headers", returned=LETTER.split("\r\n\r\n", 1)[0] + "\r\n")),
    (93, "matching headers, returned letter forwards an agency record inline (unlike our Sent copy)",
     bounce_eml(93, returned=LETTER_FORWARDING_RECORD)),
)


def two_inline_bodies_eml(uid):
    """multipart/mixed with two unnamed inline text parts: the second body is ambiguous."""
    return ("From: clerk@agency.example.invalid\r\nTo: records@adopt.example.invalid\r\n"
            "Subject: synthetic two bodies %d\r\nMessage-ID: <two-%d@agency.example.invalid>\r\n"
            "MIME-Version: 1.0\r\nContent-Type: multipart/mixed; boundary=\"m%d\"\r\n\r\n"
            "--m%d\r\nContent-Type: text/plain\r\n\r\nFirst.\r\n"
            "--m%d\r\nContent-Type: text/plain\r\n\r\nSecond.\r\n"
            "--m%d--\r\n" % ((uid,) * 6)).encode()


class CodedGapTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name).resolve()
        self.root = Pipeline(self.base / "processing").root.path
        self.ledger = self.root / "ledger.sqlite"
        self.export = self.base / "mail-history"
        self.export.mkdir(mode=0o700)
        self.cfg = self.base / "adoption.json"
        write_private(self.cfg, json.dumps({"schema": mail_adoption.CONFIG_SCHEMA, "source": "mail-history",
                                            "adoption": "enabled", "disable_marker_sha256": None}).encode())

    def adopt(self, **kw):
        return mail_adoption.adopt(self.root, self.export, **kw)

    def apply(self):
        return self.adopt(apply=True, config_path=self.cfg)

    def cli(self, *extra):
        done = run_python(CLI, "--root", str(self.root), "--mail-history", str(self.export), *extra)
        return done.returncode, json.loads(done.stdout)

    def declare_legacy(self, receipt, *, scope="unresolved", delta=0):
        """Declare the receipt's EML as an existing legacy original (as on the frozen copy)."""
        original = receipt["original_eml"]
        with store.ledger(self.ledger) as con:
            con.execute("INSERT INTO originals VALUES(?,?,?,?,?,?,?,?,?,?)",
                        (original["sha256"], original["bytes"] + delta, None, "2026-01-01T00:00:00+00:00",
                         "unresolved", scope, None, "captured", "eml", "{}"))
            con.commit()

    def query(self, sql, *args):
        # immutable: a plain read-only open would touch the -shm sidecar.
        con = sqlite3.connect(self.ledger.as_uri() + "?mode=ro&immutable=1", uri=True)
        try:
            return con.execute(sql, args).fetchall()
        finally:
            con.close()

    def original_row(self, sha):
        return self.query("SELECT * FROM originals WHERE sha256=?", sha)

    def assert_not_passed_to_backend(self, path, receipt):
        """No CAS blob, verification receipt or mail row was created for a coded gap."""
        sha = receipt["original_eml"]["sha256"]
        self.assertFalse((self.root / "intake" / "blobs" / sha).exists())
        receipt_sha = hashlib.sha256(Path(path).read_bytes()).hexdigest()
        self.assertFalse((self.root / "intake" / "verification-receipts" / receipt_sha).exists())
        self.assertEqual(self.query("SELECT count(*) FROM mail_messages WHERE uid=?", receipt["uid"]), [(0,)])
        self.assertEqual(self.query("SELECT count(*) FROM occurrences WHERE original_sha256=? AND "
                                    "acquisition_method='verified_mail_export'", sha), [(0,)])

    def assert_invariants(self, report):
        self.assertEqual(report["new_messages"], report["eligible_new_messages"] + report["coded_gap_messages"])
        self.assertEqual(report["coded_gap_messages"], sum(report["coded_gaps"].values()))
        self.assertEqual(report["receipts"], report["already_adopted"] + report["pending_messages"]
                         + report["coded_gap_messages"] + sum(report["identity_conflicts"].values()))

    def mail_history_runs(self):
        return self.query("SELECT status, summary FROM runs WHERE run_id LIKE 'mail-history-%' ORDER BY started_at")

    def test_acceptance_shape_adopts_all_adoptable_and_reports_accepted_gaps(self):
        # 3 adopted earlier, then 4 adoptable new + 2 unresolved legacy EMLs + 1 rfc822
        # receipt whose EML is also unresolved (MIME is checked first, like the backend).
        for uid in (1, 2, 3):
            synthetic_receipt(self.export, uid=uid, attachments=1)
        first = self.apply()
        self.assertEqual((first["adopted_messages"], first["coded_gap_messages"]), (3, 0))
        for uid in (4, 5, 6, 7):
            synthetic_receipt(self.export, uid=uid, attachments=uid % 2)
        gaps = [synthetic_receipt(self.export, uid=uid, attachments=1) for uid in (8, 9)]
        forward = rfc822_receipt(self.export, uid=10)
        for _, receipt in gaps + [forward]:
            self.declare_legacy(receipt)
        before_originals = {r["original_eml"]["sha256"]: self.original_row(r["original_eml"]["sha256"])
                            for _, r in gaps + [forward]}

        snapshot = tree(self.root)
        dry = self.adopt(config_path=self.cfg)
        self.assertEqual(tree(self.root), snapshot)
        self.assertEqual((dry["receipts"], dry["already_adopted"], dry["new_messages"]), (10, 3, 7))
        self.assertEqual((dry["eligible_new_messages"], dry["pending_messages"]), (4, 4))
        self.assertEqual(dry["coded_gaps"], {"original_scope_unresolved": 2, "unsupported_rfc822_part": 1})
        self.assertEqual((dry["coded_gap_messages"], dry["coded_gap_attachments"]), (3, 2))
        self.assertEqual(dry["unaccepted_coded_gaps"], {})
        self.assertNotIn("predicted_binding_conflicts", dry)
        self.assert_invariants(dry)
        self.assertFalse(mail_adoption.blocking(dry))

        report = self.apply()
        self.assertEqual((report["adopted_messages"], report["failures"]), (4, {}))
        # adopted + coded gaps == every new receipt at the start of the run.
        self.assertEqual(report["adopted_messages"] + report["coded_gap_messages"], report["new_messages"])
        self.assertEqual(report["coded_gaps"], dry["coded_gaps"])
        self.assertEqual(report["after"], {"already_adopted": 7, "new_messages": 3, "incomplete_messages": 0,
                                           "pending_messages": 0, "coded_gap_messages": 3,
                                           "coded_gaps": dry["coded_gaps"], "unaccepted_coded_gaps": {},
                                           "identity_conflicts": {}, "unfinalized_runs": 0})
        self.assertFalse(mail_adoption.blocking(report))
        self.assertEqual(self.query("SELECT count(*) FROM mail_messages"), [(7,)])
        for path, receipt in gaps + [forward]:
            self.assert_not_passed_to_backend(path, receipt)
        # Legacy declarations are left untouched for their own resolution contract (T4B).
        for sha, row in before_originals.items():
            self.assertEqual(self.original_row(sha), row)
        runs = self.mail_history_runs()
        self.assertEqual([status for status, _ in runs], ["completed", "completed_with_gaps"])
        summary = json.loads(runs[1][1])["runner_summary"]
        self.assertEqual((summary["adopted"], summary["failures"], summary["coded_gap_messages"]), (4, 0, 3))
        self.assertEqual(summary["coded_gaps"], dry["coded_gaps"])

        # Rerun: adopts 0, starts no run, writes nothing, still reports the gaps.
        snapshot = tree(self.root)
        again = self.apply()
        self.assertEqual((again["adopted_messages"], again["resumed_messages"], again["pending_messages"]), (0, 0, 0))
        self.assertNotIn("run_id", again)
        self.assertEqual((again["already_adopted"], again["coded_gaps"]), (7, dry["coded_gaps"]))
        self.assert_invariants(again)
        self.assertEqual(tree(self.root), snapshot)
        self.assertEqual(len(self.mail_history_runs()), 2)
        code, cli = self.cli("--config", str(self.cfg), "--apply")
        self.assertEqual((code, cli["adopted_messages"], cli["coded_gap_messages"]), (0, 0, 3))
        self.assertEqual(tree(self.root), snapshot)
        self.assertEqual(self.query("PRAGMA integrity_check"), [("ok",)])

    def test_rfc822_code_matches_the_backend_refusal(self):
        path, receipt = rfc822_receipt(self.export, uid=20)
        dry = self.adopt()
        self.assertEqual(dry["coded_gaps"], {"unsupported_rfc822_part": 1})
        # Parity: the backend's own legacy intake refuses the same receipt with the same code.
        scratch = Pipeline(self.base / "scratch").root.path / "intake"
        with self.assertRaisesRegex(mail_delta.Rejected, "^unsupported_rfc822_part$"):
            mail_delta.import_receipt(path, self.export, scratch)
        report = self.apply()
        self.assertEqual((report["adopted_messages"], report["failures"]), (0, {}))
        self.assertNotIn("run_id", report)  # nothing adoptable: no run, no write
        self.assert_not_passed_to_backend(path, receipt)
        self.assertFalse(mail_adoption.blocking(report))

    def test_unresolved_code_matches_the_backend_refusal(self):
        path, receipt = synthetic_receipt(self.export, uid=21)
        self.declare_legacy(receipt)
        self.assertEqual(self.adopt()["coded_gaps"], {"original_scope_unresolved": 1})
        # Without the classification the backend refuses it (after side effects):
        # the code is the read-only prediction of canonical_original_binding_conflict.
        from campaign_tool.records.runner.canonical_mail import CanonicalMailBackend
        from campaign_tool.records.runner.contracts import Folder
        scratch = Pipeline(self.base / "scratch-root").root.path
        scratch_ledger = scratch / "ledger.sqlite"
        original = receipt["original_eml"]
        with store.ledger(scratch_ledger) as con:
            con.execute("INSERT INTO originals VALUES(?,?,?,?,?,?,?,?,?,?)",
                        (original["sha256"], original["bytes"], None, "2026-01-01T00:00:00+00:00",
                         "unresolved", "unresolved", None, "captured", "eml", "{}"))
            con.commit()
        backend = CanonicalMailBackend(self.export, scratch / "intake", scratch_ledger)
        backend.start_run(mail_adoption._identity(None))
        with self.assertRaisesRegex(ValueError, "^canonical_original_binding_conflict$"):
            backend.preserve(path, "synthetic-adopt-account", Folder("Adoption", 900), 21)

    def test_unaccepted_binding_gap_is_reported_and_blocks(self):
        synthetic_receipt(self.export, uid=30)
        path, receipt = synthetic_receipt(self.export, uid=31)
        self.declare_legacy(receipt, scope="in_scope", delta=1)
        dry = self.adopt()
        self.assertEqual(dry["coded_gaps"], {"original_bytes_conflict": 1})
        self.assertEqual(dry["unaccepted_coded_gaps"], {"original_bytes_conflict": 1})
        self.assertTrue(mail_adoption.blocking(dry))
        code, cli = self.cli()
        self.assertEqual((code, cli["unaccepted_coded_gaps"]), (3, {"original_bytes_conflict": 1}))
        code, applied = self.cli("--config", str(self.cfg), "--apply")
        self.assertEqual((code, applied["adopted_messages"], applied["failures"]), (3, 1, {}))
        self.assertEqual(applied["after"]["unaccepted_coded_gaps"], {"original_bytes_conflict": 1})
        self.assert_not_passed_to_backend(path, receipt)
        self.assertEqual(self.mail_history_runs()[0][0], "completed_with_gaps")

    def test_changed_export_eml_is_a_blocking_gap_not_a_crash(self):
        synthetic_receipt(self.export, uid=40)
        path, receipt = synthetic_receipt(self.export, uid=41)
        eml = self.export / receipt["original_eml"]["path"]
        data = bytearray(eml.read_bytes())
        data[-2] ^= 0x01  # same length, different bytes
        os.chmod(eml, 0o600)
        eml.write_bytes(bytes(data))
        snapshot = tree(self.root)
        dry = self.adopt()
        self.assertEqual(tree(self.root), snapshot)
        self.assertEqual(dry["unaccepted_coded_gaps"], {"source_hash_mismatch": 1})
        self.assertTrue(mail_adoption.blocking(dry))
        report = self.apply()
        self.assertEqual((report["adopted_messages"], report["failures"]), (1, {}))
        self.assertTrue(mail_adoption.blocking(report))
        self.assert_not_passed_to_backend(path, receipt)

    def test_coded_gap_receipt_becomes_adoptable_once_resolved(self):
        # Gaps are classified fresh each run: nothing is remembered or dropped.
        path, receipt = rfc822_receipt(self.export, uid=50)
        self.assertEqual(self.apply()["coded_gap_messages"], 1)
        os.unlink(path)
        synthetic_receipt(self.export, uid=50)
        report = self.apply()
        self.assertEqual((report["adopted_messages"], report["coded_gap_messages"]), (1, 0))

    def test_delivery_report_is_an_accepted_gap_not_a_block(self):
        # A bounce's readable text sits below multipart/report, so the body rule calls it
        # ambiguous; adoption names it delivery_status_report, reports it and does not block,
        # because the letter it returns is exactly our own Sent copy (adopted on its own) and a
        # person has read its readable text (its digest is in REVIEWED_DELIVERY_REPORTS).
        synthetic_receipt(self.export, uid=60)
        raw_receipt(self.export, LETTER.encode(), uid=SENT_UID, folder="Sent")
        path, receipt = raw_receipt(self.export, bounce_eml(61), uid=61)
        self.assertTrue(mail_adoption._is_delivery_report(bounce_eml(61), sent_copy))
        self.assertFalse(mail_adoption._is_delivery_report(bounce_eml(61)))  # no Sent copy known
        with self.assertRaisesRegex(mail_delta.Rejected, "^ambiguous_inline_body_part$"):
            mail_delta.mime_candidates(None, raw=bounce_eml(61), legacy_scalar=True)
        with reviewed(bounce_eml(61)):
            dry = self.adopt()
            self.assertEqual(dry["coded_gaps"], {"delivery_status_report": 1})
            self.assertEqual(dry["unaccepted_coded_gaps"], {})
            self.assertFalse(mail_adoption.blocking(dry))
            applied = self.apply()
        self.assertEqual((applied["adopted_messages"], applied["failures"]), (2, {}))
        self.assertEqual(applied["after"]["unaccepted_coded_gaps"], {})
        self.assertFalse(mail_adoption.blocking(applied))
        self.assert_not_passed_to_backend(path, receipt)

    def test_unreviewed_bounce_blocks_end_to_end(self):
        # RETURN 5: a valid bounce of our own letter, with our identical Sent copy, still blocks
        # (exit 3, not adopted, not passed to the backend) until a person has read its readable
        # text: free text can carry a forwarded agency response or record, and an accepted
        # bounce is never adopted. Both the responsive-record case and the safe bounce block
        # through the real CLI, whose REVIEWED_DELIVERY_REPORTS lists neither digest.
        raw_receipt(self.export, LETTER.encode(), uid=SENT_UID, folder="Sent")
        cases = (("readable part forwards a responsive agency record",
                  bounce_eml(64, readable="Delivery has failed.\r\n---- Forwarded from the agency: "
                                          "responsive record text, synthetic log entries.")),
                 ("safe bounce, readable text not yet reviewed", bounce_eml(65)))
        for uid, (why, raw) in zip((64, 65), cases):
            with self.subTest(why=why):
                self.assertTrue(mail_adoption._is_delivery_report(raw, sent_copy))  # structure alone passes
                path, receipt = raw_receipt(self.export, raw, uid=uid)
                dry = self.adopt()
                self.assertEqual(dry["unaccepted_coded_gaps"], {"ambiguous_inline_body_part": 1})
                self.assertNotIn("delivery_status_report", dry["coded_gaps"])
                self.assertTrue(mail_adoption.blocking(dry))
                code, report = self.cli("--config", str(self.cfg), "--apply")
                self.assertEqual(code, 3)
                self.assertEqual(report["after"]["unaccepted_coded_gaps"], {"ambiguous_inline_body_part": 1})
                self.assert_not_passed_to_backend(path, receipt)
                path.unlink()
        # Reviewing one digest accepts exactly that bounce, never another.
        path, receipt = raw_receipt(self.export, cases[0][1], uid=64)
        with reviewed(bounce_eml(65)):
            self.assertEqual(self.adopt()["unaccepted_coded_gaps"], {"ambiguous_inline_body_part": 1})
        self.assert_not_passed_to_backend(path, receipt)

    def test_live_reviewed_digests_are_sha256(self):
        self.assertTrue(mail_adoption.REVIEWED_DELIVERY_REPORTS)
        for digest in mail_adoption.REVIEWED_DELIVERY_REPORTS:
            self.assertRegex(digest, "^[0-9a-f]{64}$")

    def test_report_that_is_not_a_validated_bounce_still_blocks(self):
        # Only a valid non-delivery report holding no agency record is the accepted class.
        # Every NOT_A_BOUNCE variant (the real bounce shape with one element changed) keeps
        # its blocking code, exits 3 and is never passed to the backend, even with our own
        # Sent copy of LETTER in the export.
        raw_receipt(self.export, LETTER.encode(), uid=SENT_UID, folder="Sent")
        for uid, why, raw in NOT_A_BOUNCE:
            with self.subTest(why=why):
                self.assertFalse(mail_adoption._is_delivery_report(raw, sent_copy))
                path, receipt = raw_receipt(self.export, raw, uid=uid)
                with every_digest_reviewed():  # refused on structure, even if a person had listed it
                    dry = self.adopt()
                self.assertEqual(dry["unaccepted_coded_gaps"], {"ambiguous_inline_body_part": 1})
                self.assertNotIn("delivery_status_report", dry["coded_gaps"])
                self.assertTrue(mail_adoption.blocking(dry))
                code, _ = self.cli()
                self.assertEqual(code, 3)
                self.assert_not_passed_to_backend(path, receipt)
                path.unlink()

    def test_bounce_without_our_own_sent_copy_still_blocks(self):
        # Matching From/To headers are not provenance: the returned letter must be found,
        # with identical parts, as exactly one message in the same account's Sent folder.
        cases = (
            ("no Sent copy at all, letter forwards an agency record inline",
             LETTER_FORWARDING_RECORD, ()),
            ("no Sent copy at all", LETTER, ()),
            ("copy only in a non-Sent folder", LETTER, ((LETTER, "Adoption", "synthetic-adopt-account"),)),
            ("Sent copy in another account", LETTER, ((LETTER, "Sent", "other-account"),)),
            ("two Sent copies with that Message-ID", LETTER,
             ((LETTER, "Sent", "synthetic-adopt-account"),
              (LETTER.replace("Subject: synthetic", "Subject: second"), "Sent", "synthetic-adopt-account"))),
        )
        for case, (why, returned, copies) in enumerate(cases):
            with self.subTest(why=why):
                made = [raw_receipt(self.export, text.encode(), uid=SENT_UID + 10 * case + n, folder=folder,
                                    account=account)[0]
                        for n, (text, folder, account) in enumerate(copies)]
                uid = 62 + case
                path, receipt = raw_receipt(self.export, bounce_eml(uid, returned=returned), uid=uid)
                with every_digest_reviewed():  # refused on provenance, even if a person had listed it
                    dry = self.adopt()
                self.assertEqual(dry["unaccepted_coded_gaps"], {"ambiguous_inline_body_part": 1})
                self.assertNotIn("delivery_status_report", dry["coded_gaps"])
                code, _ = self.cli()
                self.assertEqual(code, 3)
                self.assert_not_passed_to_backend(path, receipt)
                for made_path in made + [path]:
                    made_path.unlink()

    def test_ambiguous_body_outside_a_delivery_report_still_blocks(self):
        path, receipt = raw_receipt(self.export, two_inline_bodies_eml(70), uid=70)
        dry = self.adopt()
        self.assertEqual(dry["unaccepted_coded_gaps"], {"ambiguous_inline_body_part": 1})
        self.assertTrue(mail_adoption.blocking(dry))
        code, _ = self.cli()
        self.assertEqual(code, 3)
        self.assert_not_passed_to_backend(path, receipt)


if __name__ == "__main__":
    unittest.main()
