"""What the handover's archive checks do and do not prove (docs/HANDOVER.md task 2).

1. The separately kept manifest digest proves the archive's contents, not that the received file is
   encrypted: a decrypted plain copy of the same archive passes the same digest check, and only the
   encrypted file's report says ``"encrypted": true``.
2. A campaign tool that does not know a carried private member (an older copy) refuses the whole
   archive at verify with ``invalid_manifest: unsupported_member_path``.

Synthetic data only; keys are made at run time and nothing is sent.

Run from the repository root: python3 -B -m unittest tests.test_handover_archive_checks -v
"""
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
from campaign_tool import backup, backup_crypt  # noqa: E402
from tests import test_finding_reply as reply_tests  # noqa: E402  (module import: not re-collected here)
from tests.test_backup_encrypt import GPG, make_home  # noqa: E402

GUIDE = REPO_ROOT / "docs" / "HANDOVER.md"


@unittest.skipUnless(GPG, "gpg is not installed")
class HandoverArchiveCheckTests(reply_tests.ReplyBase):
    @classmethod
    def setUpClass(cls):
        cls.keys = tempfile.TemporaryDirectory(prefix="synthetic-handover-checks-")
        cls.home, cls.pub, _ = make_home(Path(cls.keys.name), "organizer")

    @classmethod
    def tearDownClass(cls):
        subprocess.run(["gpgconf", "--homedir", str(cls.home), "--kill", "all"], capture_output=True, timeout=30)
        shutil.rmtree(cls.home, ignore_errors=True)
        cls.keys.cleanup()

    def setUp(self):
        super().setUp()
        self.approve()
        out = self.base / "archives"
        out.mkdir()
        self.archive = out / "work.tar.gpg"
        self.digest = backup.export(self.root, self.archive, encrypt_to=self.pub, private_work=True)["manifest_sha256"]

    def test_the_digest_matches_a_decrypted_copy_so_only_the_report_shows_encryption(self):
        plain = self.base / "plain.tar"
        with backup_crypt.decrypted(self.archive, self.home) as decrypted:
            shutil.copyfile(decrypted, plain)
        sealed = backup.verify(self.archive, self.digest, gnupg_home=self.home)
        opened = backup.verify(plain, self.digest)
        self.assertTrue(sealed["ok"])
        self.assertTrue(opened["ok"])
        self.assertEqual(sealed["manifest_sha256"], opened["manifest_sha256"])
        self.assertIs(sealed.get("encrypted"), True)
        self.assertNotIn("encrypted", opened)
        guide = GUIDE.read_text(encoding="utf-8")
        self.assertTrue("does not show that the file you received is encrypted" in guide, "HANDOVER task 2 caveat missing")
        self.assertTrue('`"encrypted": true`' in guide, "HANDOVER task 2 does not name the report field")

    def test_a_tool_that_does_not_know_a_carried_member_refuses_the_whole_archive(self):
        older = tuple(entry for entry in backup.PRIVATE_WORK if entry[0] != "private/campaign-id.json")
        self.assertEqual(len(older), len(backup.PRIVATE_WORK) - 1)
        with mock.patch.object(backup, "PRIVATE_WORK", older):
            with self.assertRaisesRegex(backup.BackupError, "invalid_manifest: unsupported_member_path"):
                backup.verify(self.archive, self.digest, gnupg_home=self.home)
        self.assertTrue(backup.verify(self.archive, self.digest, gnupg_home=self.home)["ok"])
        self.assertTrue("`invalid_manifest: unsupported_member_path`" in GUIDE.read_text(encoding="utf-8"),
                        "HANDOVER task 2 does not name the refusal")


if __name__ == "__main__":
    unittest.main()
