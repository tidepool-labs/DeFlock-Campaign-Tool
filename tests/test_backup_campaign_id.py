"""`backup --private-work` carries the receipt-binding id (private/campaign-id.json), so the review receipts it
also carries still count on the restored campaign and a later review there does not mint a new id that makes
every carried receipt foreign. Synthetic data only; keys are made at run time and nothing is sent.

Run from the repository root: python3 -B -m unittest tests.test_backup_campaign_id -v
"""
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
from campaign_tool import backup, findings  # noqa: E402
from tests import test_finding_reply as reply_tests  # noqa: E402  (module import: not re-collected here)
from tests.test_backup_encrypt import GPG, make_home  # noqa: E402

BINDING = "private/campaign-id.json"


@unittest.skipUnless(GPG, "gpg is not installed")
class CampaignIdBackupTests(reply_tests.ReplyBase):
    @classmethod
    def setUpClass(cls):
        cls.keys = tempfile.TemporaryDirectory(prefix="synthetic-campaign-id-")
        cls.home, cls.pub, _ = make_home(Path(cls.keys.name), "organizer")

    @classmethod
    def tearDownClass(cls):
        subprocess.run(["gpgconf", "--homedir", str(cls.home), "--kill", "all"], capture_output=True, timeout=30)
        shutil.rmtree(cls.home, ignore_errors=True)
        cls.keys.cleanup()

    def setUp(self):
        super().setUp()
        self.approve()
        self.out = self.base / "archives"
        self.out.mkdir()

    def export(self, root=None, name="work.tar.gpg", private_work=True):
        return backup.export(root or self.root, self.out / name, encrypt_to=self.pub, private_work=private_work)

    def restored_status(self, target):
        draft = json.loads((target / "private" / "drafts" / self.draft.name).read_text(encoding="utf-8"))
        return draft, findings.review_status(target, draft)

    def test_the_restored_campaign_keeps_its_id_and_the_carried_receipts_still_count(self):
        source_id, data = findings.campaign_id(self.root), (self.root / BINDING).read_bytes()
        self.assertIsNotNone(source_id)
        manifest = self.export()
        self.assertIn(BINDING, manifest["files"])
        self.assertNotIn(source_id.encode(), (self.out / "work.tar.gpg").read_bytes())  # encrypted, not plain
        archive = self.out / "work.tar.gpg"
        self.assertTrue(backup.drill(archive, gnupg_home=self.home, tmp_parent=self.base)["passed"])
        target = self.base / "restored"
        backup.restore(archive, target, gnupg_home=self.home)
        self.assertEqual((target / BINDING).read_bytes(), data)
        self.assertEqual(stat.S_IMODE((target / BINDING).stat().st_mode), 0o600)
        self.assertEqual(findings.campaign_id(target), source_id)
        source_blockers = self.status()["review_blockers"]
        draft, status = self.restored_status(target)
        self.assertEqual(status["review_blockers"], source_blockers)
        self.assertNotIn("foreign_campaign_receipt", status["review_blockers"])
        # a later review on the incoming machine binds to the same id, so nothing that was carried turns foreign
        findings.add_receipt(target, draft, "factual", "approve", "Rev Three", "Checked synthetic pages again.")
        self.assertEqual((target / BINDING).read_bytes(), data)
        _, status = self.restored_status(target)
        self.assertNotIn("foreign_campaign_receipt", status["review_blockers"])

    def test_an_ordinary_backup_still_leaves_the_id_out(self):
        manifest = self.export(name="plain.tar.gpg", private_work=False)
        self.assertNotIn(BINDING, manifest["files"])

    def test_an_id_file_that_is_not_a_regular_file_refuses_the_whole_backup(self):
        root = self.base / "c-link"
        shutil.copytree(self.root, root, symlinks=True)
        (root / BINDING).unlink()
        os.symlink(self.root / "campaign.json", root / BINDING)
        with self.assertRaises(backup.BackupError) as raised:
            self.export(root)
        self.assertIn(f"{BINDING} is not a regular file", str(raised.exception))
        self.assertIn("nothing was written", str(raised.exception))
        self.assertEqual(list(self.out.iterdir()), [])
        for name in (BINDING + ".bak", "private/campaign-id", BINDING + "/x"):
            with self.subTest(member=name):
                self.assertFalse(backup._supported_member_path(name))
        self.assertTrue(backup._supported_member_path(BINDING))


if __name__ == "__main__":
    unittest.main()
