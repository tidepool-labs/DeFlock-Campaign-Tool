"""Synthetic owner-only JSON credential sources and the checked TLS connection."""
import json
import os
from pathlib import Path
import ssl
from types import SimpleNamespace
import tempfile
import traceback
import unittest
from unittest.mock import patch

from campaign_tool.records.intake import imap_intake as imap


class CredentialSourceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="synthetic-imap-source-")
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.config_path = self.base / "mail.json"
        self.source = self.base / "exporter.json"
        self.marker = "synthetic-credential-marker"
        self.settings = {"host": "imap.example.invalid", "username": "synthetic-user",
                         "account_id": "synthetic-account",
                         "password_source": {"type": "json", "path": "exporter.json", "key": "MAIL_PASSWORD"}}
        self.write_source({"MAIL_PASSWORD": self.marker, "UNRELATED_VALUE": "synthetic-unused"})

    def write_source(self, value):
        self.source.write_text(json.dumps(value))
        self.source.chmod(0o600)

    def load(self):
        self.config_path.write_text(json.dumps(self.settings))
        self.config_path.chmod(0o600)
        return imap.load_config(self.config_path)

    def reject(self, code):
        with self.assertRaisesRegex(imap.IntakeError, code) as caught:
            self.load()
        rendered = "".join(traceback.format_exception(caught.exception))
        self.assertNotIn(self.marker, rendered)
        return caught.exception

    def test_relative_and_absolute_source_and_exact_password_bytes(self):
        self.assertEqual(self.load()["password"], self.marker)
        self.settings["password_source"]["path"] = str(self.source)
        self.write_source({"MAIL_PASSWORD": "  " + self.marker + "  "})
        self.assertEqual(self.load()["password"], "  " + self.marker + "  ")

    def test_config_must_be_owner_only_and_hold_a_password(self):
        settings = {"host": "h", "username": "u", "account_id": "a"}

        def write(config, mode=0o600):
            self.config_path.write_text(json.dumps(config))
            self.config_path.chmod(mode)

        write({**settings, "password": "p"}, mode=0o644)
        with self.assertRaisesRegex(imap.IntakeError, "owner_only"):
            imap.load_config(self.config_path)
        write(settings)
        with self.assertRaisesRegex(imap.IntakeError, "password_unavailable"):
            imap.load_config(self.config_path)
        secret = self.base / "pw"
        secret.write_text("from-file\n")
        secret.chmod(0o600)
        write({**settings, "password_file": secret.name})
        self.assertEqual(imap.load_config(self.config_path)["password"], "from-file")

    def test_owner_only_modes(self):
        for mode in (0o604, 0o640, 0o660, 0o644, 0o777):
            with self.subTest(mode=mode):
                self.source.chmod(mode)
                self.reject("owner_only")
        self.source.chmod(0o400)
        self.assertEqual(self.load()["password"], self.marker)

    def test_wrong_uid_rejected_before_read(self):
        real_fstat = os.fstat
        def foreign_owner(fd):
            info = real_fstat(fd)
            if info.st_ino == self.source.stat().st_ino:
                values = {k: getattr(info, k) for k in (
                    "st_dev", "st_ino", "st_mode", "st_uid", "st_gid", "st_nlink",
                    "st_size", "st_mtime_ns", "st_ctime_ns")}
                values["st_uid"] += 1
                return SimpleNamespace(**values)
            return info
        with patch.object(imap.os, "fstat", side_effect=foreign_owner):
            self.reject("owner_only")

    def test_symlink_directory_fifo_and_missing_source_rejected(self):
        link = self.base / "link.json"
        link.symlink_to(self.source)
        fifo = self.base / "fifo.json"
        os.mkfifo(fifo, 0o600)
        for path in (link, self.base, fifo, self.base / "missing.json"):
            with self.subTest(kind=path.name):
                self.settings["password_source"]["path"] = str(path)
                self.reject("mail_password_source_")

    def test_secure_open_flags_are_used(self):
        real_open = os.open
        flags_seen = []
        def observe(path, flags, *args, **kwargs):
            flags_seen.append(flags)
            return real_open(path, flags, *args, **kwargs)
        with patch.object(imap.os, "open", side_effect=observe):
            self.load()
        self.assertEqual(len(flags_seen), 2)
        for flags in flags_seen:
            self.assertTrue(flags & os.O_NOFOLLOW)
            self.assertTrue(flags & os.O_NONBLOCK)

    def test_changed_descriptor_metadata_rejected(self):
        real_fstat = os.fstat
        for field in ("st_size", "st_mtime_ns", "st_ctime_ns", "st_mode", "st_uid", "st_ino"):
            calls = []
            def changed(fd):
                info = real_fstat(fd)
                if info.st_ino != self.source.stat().st_ino:
                    return info
                calls.append(fd)
                if len(calls) == 2:
                    values = {k: getattr(info, k) for k in (
                        "st_dev", "st_ino", "st_mode", "st_uid", "st_gid", "st_nlink",
                        "st_size", "st_mtime_ns", "st_ctime_ns")}
                    values[field] += 1
                    return SimpleNamespace(**values)
                return info
            with self.subTest(field=field), patch.object(imap.os, "fstat", side_effect=changed):
                self.reject("changed_during_read")

    def test_byte_limit_before_and_during_read(self):
        self.source.write_bytes(b"x" * (imap.MAX_CREDENTIAL_BYTES + 1))
        self.reject("size_limit")
        # A deceptive initial size must not bypass the bounded read.
        real_fstat = os.fstat
        calls = []
        def small_initial(fd):
            info = real_fstat(fd)
            if info.st_ino != self.source.stat().st_ino:
                return info
            calls.append(fd)
            values = {k: getattr(info, k) for k in (
                "st_dev", "st_ino", "st_mode", "st_uid", "st_gid", "st_nlink",
                "st_size", "st_mtime_ns", "st_ctime_ns")}
            values["st_size"] = 1
            return SimpleNamespace(**values)
        with patch.object(imap.os, "fstat", side_effect=small_initial):
            self.reject("size_limit")

    def test_malformed_duplicate_and_non_object_json_do_not_leak(self):
        samples = [
            ('{"MAIL_PASSWORD":"' + self.marker + '",broken}').encode(),
            ('{"MAIL_PASSWORD":"' + self.marker + '","MAIL_PASSWORD":"other"}').encode(),  # pragma: allowlist secret - owner-reviewed synthetic fixture
            b'{"MAIL_PASSWORD":"x","other":{"duplicate":1,"duplicate":2}}',
            b'{"MAIL_PASSWORD":"x","other":NaN}', b"\xff", b"[1,2]", b"null",
            b"[" * 1500 + b"]" * 1500,
        ]
        for raw in samples:
            with self.subTest(kind=len(raw)):
                self.source.write_bytes(raw)
                self.reject("invalid_json|must_be_object")

    def test_literal_key_and_nonempty_string_required(self):
        self.write_source({"nested": {"password": self.marker}, "nested.password": self.marker})
        self.settings["password_source"]["key"] = "nested.password"
        self.assertEqual(self.load()["password"], self.marker)
        for value in (None, "", "  ", False, 123, {}, [], "bad\0value"):
            with self.subTest(value=value):
                self.write_source({"MAIL_PASSWORD": value})
                self.settings["password_source"]["key"] = "MAIL_PASSWORD"
                self.reject("key_invalid")
        self.write_source({"OTHER": self.marker})
        self.reject("key_invalid")

    def test_invalid_descriptors_and_ambiguity(self):
        for descriptor in (None, [], {}, {"type": "env", "path": "exporter.json", "key": "MAIL_PASSWORD"},
                           {"type": "json", "path": 1, "key": "MAIL_PASSWORD"},
                           {"type": "json", "path": "", "key": "MAIL_PASSWORD"},
                           {"type": "json", "path": "exporter.json", "key": ""},
                           {"type": "json", "path": "exporter.json", "key": "MAIL_PASSWORD", "extra": self.marker}):
            with self.subTest(descriptor=descriptor):
                self.settings["password_source"] = descriptor
                self.reject("source_invalid")
        self.settings["password_source"] = {"type": "json", "path": "exporter.json", "key": "MAIL_PASSWORD"}
        for key in ("password", "password_file", "password_env"):
            self.settings[key] = ""
            self.reject("source_ambiguous")
            del self.settings[key]

    def test_legacy_inline_file_env_and_precedence(self):
        del self.settings["password_source"]
        self.settings["password"] = self.marker
        self.settings["password_file"] = "missing"  # pragma: allowlist secret - owner-reviewed synthetic fixture
        self.settings["password_env"] = "SYNTHETIC_IMAP_PASSWORD"  # pragma: allowlist secret - owner-reviewed synthetic fixture
        self.assertEqual(self.load()["password"], self.marker)
        del self.settings["password"]
        plain = self.base / "plain.txt"
        plain.write_text("synthetic-file-value\n")
        plain.chmod(0o600)
        self.settings["password_file"] = "plain.txt"  # pragma: allowlist secret - owner-reviewed synthetic fixture
        with patch.dict(os.environ, {"SYNTHETIC_IMAP_PASSWORD": "synthetic-env-value"}):  # pragma: allowlist secret - owner-reviewed synthetic fixture
            self.assertEqual(self.load()["password"], "synthetic-file-value")
            del self.settings["password_file"]
            self.assertEqual(self.load()["password"], "synthetic-env-value")
        with patch.dict(os.environ, {}, clear=True):
            self.reject("password_unavailable")

    def test_config_json_and_permissions_fail_safely(self):
        self.load()
        self.config_path.write_text('{"password":"' + self.marker + '",bad}')
        with self.assertRaisesRegex(imap.IntakeError, "mail_config_invalid_json") as caught:
            imap.load_config(self.config_path)
        self.assertNotIn(self.marker, "".join(traceback.format_exception(caught.exception)))
        self.load()
        self.config_path.chmod(0o644)
        with self.assertRaisesRegex(imap.IntakeError, "owner_only"):
            imap.load_config(self.config_path)

    def test_plaintext_config_is_refused_before_any_password_source_is_opened(self):
        with_tls = self.load()  # no `ssl` key: TLS
        for value in (False, 0, None, "", [], {}):
            with self.subTest(ssl=value):
                self.settings["ssl"] = value
                self.reject("^mail_config_plaintext_refused$")
        # The refusal comes first: with the source gone, a later check would report the source instead.
        self.source.unlink()
        self.reject("^mail_config_plaintext_refused$")
        self.settings["ssl"] = True
        self.reject("mail_password_source")
        # Accepted configs are unchanged: TLS stays on and the run identity is the same with or without the key.
        self.write_source({"MAIL_PASSWORD": self.marker})
        for value in (True, 1, "false"):  # any truthy value has always meant TLS, including the string
            with self.subTest(ssl=value):
                self.settings["ssl"] = value
                config = self.load()
                self.assertIs(config["ssl"], True)
                self.assertEqual({**config, "ssl": True}, {**with_tls, "ssl": True})

    def test_default_and_valid_message_limits(self):
        self.assertEqual(self.load()["max_messages_per_run"], 200)
        for limit in (1, 2, 200):
            self.settings["max_messages_per_run"] = limit
            self.assertEqual(self.load()["max_messages_per_run"], limit)

    def test_invalid_message_limits(self):
        for limit in (True, False, 0, -1, 201, 500, 1.0, "2", None, [], {}):
            with self.subTest(limit=limit):
                self.settings["max_messages_per_run"] = limit
                self.reject("max_messages_per_run_invalid")


class DefaultConnectionTests(unittest.TestCase):
    """The connection every production caller gets when it passes no client_factory."""

    MARKER = "synthetic-credential-marker"
    CONFIG = {"host": "imap.example.invalid", "port": 993, "ssl": True, "timeout": 5,
              "username": "synthetic-user", "password": MARKER}

    def test_tls_context_checks_the_certificate_and_the_host_name(self):
        opened = []

        class Recorder:
            def __init__(self, host, port, **kwargs):
                opened.append((host, port, kwargs))
                self.logins = []

            def login(self, user, password):
                self.logins.append((user, password))

        with patch.object(imap.imaplib, "IMAP4_SSL", Recorder), \
                patch.object(imap.imaplib, "IMAP4", side_effect=AssertionError("plaintext IMAP opened")):
            client = imap.default_client_factory(dict(self.CONFIG))
        (host, port, kwargs), = opened
        self.assertEqual((host, port, kwargs["timeout"]), ("imap.example.invalid", 993, 5))
        # imaplib falls back to an unverified context when none is passed, so its absence is the failure.
        context = kwargs.get("ssl_context")
        self.assertIsInstance(context, ssl.SSLContext)
        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(context.check_hostname)
        self.assertEqual(client.logins, [("synthetic-user", self.CONFIG["password"])])

    def test_plaintext_is_refused_before_any_connection(self):
        for value in (False, 0, None):
            with self.subTest(ssl=value), \
                    patch.object(imap.imaplib, "IMAP4_SSL", side_effect=AssertionError("TLS opened")) as tls, \
                    patch.object(imap.imaplib, "IMAP4", side_effect=AssertionError("plaintext IMAP opened")) as plain:
                with self.assertRaisesRegex(imap.IntakeError, "^mail_config_plaintext_refused$"):
                    imap.default_client_factory({**self.CONFIG, "ssl": value})
                tls.assert_not_called()
                plain.assert_not_called()


if __name__ == "__main__":
    unittest.main()
