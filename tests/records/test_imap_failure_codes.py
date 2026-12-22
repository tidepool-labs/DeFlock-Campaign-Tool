"""Owner-approved failure observability repair; synthetic messages only."""
from email.message import EmailMessage
from pathlib import Path
import tempfile
import unittest

from campaign_tool.records.intake import eml_export, imap_intake as imap, mail_delta


REVIEWED_MIME_FAILURE_CODES = (
    "invalid_mime_content_type",
    "invalid_related_container",
    "ambiguous_related_content_id",
    "invalid_related_content_id",
    "invalid_related_start",
    "missing_related_root",
    "related_root_type_mismatch",
    "invalid_multipart_disposition",
    "unsupported_attached_multipart_part",
    "invalid_mime_container",
    "invalid_leaf_disposition",
)


class FailureCodeTests(unittest.TestCase):
    def test_reviewed_mime_rejection_codes_are_preserved(self):
        # Literal producer contract, never derived from the consumer allowlist.
        self.assertEqual(len(REVIEWED_MIME_FAILURE_CODES), 11)
        for code in REVIEWED_MIME_FAILURE_CODES:
            with self.subTest(code=code):
                self.assertEqual(imap._failure_code(mail_delta.Rejected(code)), code)

    def test_all_fixed_project_codes_are_preserved(self):
        for cls, codes in ((imap.IntakeError, imap._INTAKE_FAILURE_CODES),
                           (mail_delta.Rejected, imap._MAIL_DELTA_FAILURE_CODES)):
            for code in codes:
                with self.subTest(cls=cls.__name__, code=code):
                    self.assertLessEqual(len(code), 64)
                    self.assertEqual(imap._failure_code(cls(code)), code)

    def test_matching_text_from_untrusted_exception_types_is_not_reported(self):
        for cls in (ValueError, RuntimeError, OSError):
            for code in ("ambiguous_inline_body_part", "unsupported_rfc822_part", "export_scope_mismatch"):
                with self.subTest(cls=cls.__name__, code=code):
                    self.assertEqual(imap._failure_code(cls(code)), "fetch_or_preserve_failed")

    def test_unknown_long_multiple_and_nonstring_args_are_not_reported(self):
        for cls in (imap.IntakeError, mail_delta.Rejected):
            for args in ((), ("synthetic-private-marker",), ("x" * 100000,),
                         ("export_scope_mismatch", "synthetic-private-marker"), (None,), (["export_scope_mismatch"],)):
                with self.subTest(cls=cls.__name__, arg_count=len(args)):
                    self.assertEqual(imap._failure_code(cls(*args)), "fetch_or_preserve_failed")

    def test_subclasses_and_custom_str_are_never_invoked(self):
        class UntrustedRejected(mail_delta.Rejected):
            def __str__(self):
                raise AssertionError("exception formatter must never execute")
        class UntrustedIntake(imap.IntakeError):
            def __str__(self):
                raise AssertionError("exception formatter must never execute")
        class UntrustedArgument:
            def __str__(self):
                raise AssertionError("argument formatter must never execute")
        for error in (UntrustedRejected("export_scope_mismatch"),
                      UntrustedIntake("imap_fetch_failed"), mail_delta.Rejected(UntrustedArgument())):
            self.assertEqual(imap._failure_code(error), "fetch_or_preserve_failed")


class ExporterObservabilityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="synthetic-imap-failure-codes-")
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.base.chmod(0o700)

    def export(self, raw):
        return eml_export.export_message(raw, mail_root=self.base / "mail", account="synthetic-account",
                                         mailbox="INBOX", uidvalidity=1, uid=1)

    def refusal(self, raw):
        """The fixed code that mail-poll records for this message."""
        with self.assertRaises(Exception) as caught:
            self.export(raw)
        return imap._failure_code(caught.exception)

    def test_scalar_crlf_attachment_keeps_legacy_bytes(self):
        import hashlib
        import json
        from tests.records.test_rfc822_integration import eml, multi

        payload = b"line one\r\nline two\r\n"
        attachment = (b"Content-Type: text/plain\r\n"
            b"Content-Disposition: attachment; filename=synthetic.txt\r\n"
            b"Content-Transfer-Encoding: 7bit\r\n\r\n" + payload)
        raw = multi([eml(), attachment])
        self.export(raw)
        root = self.base / "mail"
        receipt = json.loads((root / hashlib.sha256(raw).hexdigest() / "receipt.json").read_text())
        item, = receipt["attachments"]
        self.assertEqual((root / item["path"]).read_bytes(), payload.replace(b"\r\n", b"\n"))

    def test_actual_exporter_ambiguous_inline_body_code_survives(self):
        message = EmailMessage()
        message.set_content("<p>synthetic body</p>", subtype="html")
        message.add_related(b"synthetic-image", maintype="image", subtype="png",
                            cid="<synthetic-inline>", filename="inline.png", disposition="inline")
        # A related branch outside the first mixed body slot is genuinely ambiguous.
        # Its HTML/image are 1.2.1/1.2.2, not the allowed first-slot body.
        outer = EmailMessage()
        outer.set_content("synthetic outer body")
        outer.make_mixed()
        outer.attach(message)
        self.assertEqual(self.refusal(outer.as_bytes()), "ambiguous_inline_body_part")

    def test_actual_exporter_valid_related_body_succeeds_with_exact_locators(self):
        import hashlib

        message = EmailMessage()
        message.set_content("<p>synthetic body</p>", subtype="html")
        message.add_related(b"synthetic-image", maintype="image", subtype="png",
                            cid="<synthetic-inline>", filename="inline.png", disposition="inline")
        raw = message.as_bytes()
        self.export(raw)
        wire = self.base / "synthetic-related.eml"
        wire.write_bytes(raw)
        wire.chmod(0o600)
        candidates = mail_delta.mime_candidates(wire)
        self.assertEqual([(part["locator"], part["content_type"], part["attachable"])
                          for part in candidates],
                         [("1.1", "text/html", False), ("1.2", "image/png", True)])
        self.assertEqual(candidates[1]["name"], "inline.png")
        self.assertEqual(candidates[1]["size"], len(b"synthetic-image"))
        self.assertEqual(candidates[1]["sha"], hashlib.sha256(b"synthetic-image").hexdigest())

    def test_actual_exporter_duplicate_leaf_disposition_code_survives(self):
        raw = (b'Content-Type: multipart/related; boundary="synthetic-related"\r\n'
               b'\r\n--synthetic-related\r\nContent-Type: text/html\r\n'
               b'Content-Disposition: inline\r\n'
               b'Content-Disposition: attachment; filename="synthetic-record.html"\r\n'
               b'\r\n<p>synthetic body</p>\r\n--synthetic-related--\r\n')
        self.assertEqual(self.refusal(raw), "invalid_leaf_disposition")

    def test_actual_exporter_invalid_encapsulated_headers_code_survives(self):
        message = EmailMessage()
        message.set_content("synthetic outer")
        nested = EmailMessage()
        nested.set_content("synthetic nested")
        message.add_attachment(nested)
        self.assertEqual(self.refusal(message.as_bytes()), "rfc822_wire_rejected")


if __name__ == "__main__":
    unittest.main()
