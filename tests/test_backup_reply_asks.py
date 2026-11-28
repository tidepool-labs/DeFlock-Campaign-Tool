"""DF1125-04 slice 3: `backup --private-work` carries the private asking record (private/reply-asks.json), so a
restored campaign still waits for the agency's reply deadline. Synthetic data only; keys are made at run time and
nothing is sent.

Run from the repository root: python3 -B -m unittest tests.test_backup_reply_asks -v
"""
import hashlib
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
from campaign_tool import backup, findings  # noqa: E402
from tests import test_finding_reply as reply_tests  # noqa: E402  (module import: not re-collected here)
from tests.test_backup_encrypt import GPG, make_home  # noqa: E402

TODAY = date.today()
SOON = TODAY + timedelta(days=5)
ASKS = "private/reply-asks.json"
MARKER = "synthetic-marker-9Z"


@unittest.skipUnless(GPG, "gpg is not installed")
class AskingRecordBackupTests(reply_tests.ReplyBase):
    @classmethod
    def setUpClass(cls):
        cls.keys = tempfile.TemporaryDirectory(prefix="synthetic-df112504s3-")
        cls.home, cls.pub, _ = make_home(Path(cls.keys.name), "organizer")

    @classmethod
    def tearDownClass(cls):
        subprocess.run(["gpgconf", "--homedir", str(cls.home), "--kill", "all"], capture_output=True, timeout=30)
        shutil.rmtree(cls.home, ignore_errors=True)
        cls.keys.cleanup()

    def setUp(self):
        super().setUp()
        self.request(by=SOON, today=TODAY)
        self.approve()
        findings.record_asked(self.root, self.draft, str(TODAY), today=TODAY)
        self.out = self.base / "archives"
        self.out.mkdir()

    def export(self, root=None, name="work.tar.gpg"):
        return backup.export(root or self.root, self.out / name, encrypt_to=self.pub, private_work=True)

    def test_the_archive_carries_the_asking_record_and_the_restored_copy_still_waits(self):
        data = (self.root / ASKS).read_bytes()
        manifest = self.export()
        self.assertEqual(manifest["files"][ASKS], {"sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)})
        self.assertNotIn(str(TODAY).encode(), (self.out / "work.tar.gpg").read_bytes())  # encrypted, not plain
        archive = self.out / "work.tar.gpg"
        self.assertTrue(backup.verify(archive, expected_manifest_sha256=manifest["manifest_sha256"],
                                      gnupg_home=self.home)["ok"])
        self.assertTrue(backup.drill(archive, gnupg_home=self.home, tmp_parent=self.base)["passed"])
        self.assertTrue(backup.diff(archive, self.root, gnupg_home=self.home)["current"])
        target = self.base / "restored"
        backup.restore(archive, target, gnupg_home=self.home)
        self.assertEqual((target / ASKS).read_bytes(), data)
        self.assertEqual(stat.S_IMODE((target / ASKS).stat().st_mode), 0o600)
        restored_draft = target / "private" / "drafts" / self.draft.name
        # the receipt-binding id is outside every archive (handover task 5 reconciles it); with it copied the review
        # receipts count again, so the restored asking record is what holds the early publish
        shutil.copy2(self.root / "private" / "campaign-id.json", target / "private" / "campaign-id.json")
        before = restored_draft.read_bytes()
        with self.assertRaises(ValueError) as caught:
            findings.publish(target, restored_draft, "Pat Organizer")
        self.assertIn(f"the asking record says you asked on {TODAY}. Wait until {SOON}", str(caught.exception))
        self.assertEqual(restored_draft.read_bytes(), before)
        self.assertFalse((target / "content" / "findings" / f"{reply_tests.SLUG}.json").exists())
        # a later change to the source's asking record shows up in backup-diff
        (self.root / ASKS).write_text(json.dumps({}), encoding="utf-8")
        self.assertEqual(backup.diff(archive, self.root, gnupg_home=self.home)["changed"], [ASKS])

    def test_an_asking_record_that_is_not_a_regular_file_refuses_the_whole_backup(self):
        cases = {"a folder": lambda p: p.unlink() or p.mkdir(),
                 "a link": lambda p: p.unlink() or os.symlink(self.root / "campaign.json", p),
                 "a fifo": lambda p: p.unlink() or os.mkfifo(p)}
        for label, damage in cases.items():
            with self.subTest(case=label):
                root = self.base / ("c-" + label.replace(" ", "-"))
                shutil.copytree(self.root, root, symlinks=True)
                damage(root / ASKS)
                with self.assertRaises(backup.BackupError) as raised:
                    self.export(root)
                self.assertIn(f"{ASKS} is not a regular file", str(raised.exception))
                self.assertIn("nothing was written", str(raised.exception))
                self.assertNotIn(str(self.base), str(raised.exception))
                self.assertEqual(list(self.out.iterdir()), [])
                r = subprocess.run([sys.executable, "-B", "-m", "campaign_tool", "backup", "--directory", str(root),
                                    "--out", str(self.out / "cli.tar.gpg"), "--encrypt-to", str(self.pub),
                                    "--private-work"], cwd=REPO_ROOT, capture_output=True, text=True, timeout=120)
                self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
                self.assertIn(f"{ASKS} is not a regular file", r.stderr)
                self.assertEqual(list(self.out.iterdir()), [])

    def test_verify_and_restore_refuse_a_tampered_asking_record(self):
        good = (self.root / ASKS).read_bytes()
        tampered = good.replace(str(TODAY).encode(), str(SOON).encode())
        self.assertEqual(len(tampered), len(good))

        def crafted(name, stored):
            entries = {"campaign.json": b"{}", ASKS: stored}
            files = {"campaign.json": {"sha256": hashlib.sha256(b"{}").hexdigest(), "bytes": 2},
                     ASKS: {"sha256": hashlib.sha256(good).hexdigest(), "bytes": len(good)}}
            manifest = {"schema_version": 1, "engine_version": "synthetic", "created_at": "2026-01-01T00:00:00+00:00",
                        "source": {"kind": "local", "root_name": "campaign"}, "files": files,
                        "counts": {"files": 2, "objects": 0, "receipts": 0, "bytes": 2 + len(good)}}
            path = self.out / name
            with tarfile.open(path, "w", format=tarfile.PAX_FORMAT) as tar:
                for member, data in [(backup.MANIFEST, json.dumps(manifest).encode()), *entries.items()]:
                    info = tarfile.TarInfo(member)
                    info.size = len(data)
                    tar.addfile(info, io.BytesIO(data))
            return path

        self.assertTrue(backup.verify(crafted("good.tar", good))["ok"])
        bad = crafted("bad.tar", tampered)
        with self.assertRaisesRegex(backup.BackupError, f"{ASKS}: hash_mismatch"):
            backup.verify(bad)
        with self.assertRaisesRegex(backup.BackupError, "hash_mismatch"):
            backup.restore(bad, self.base / "never")
        self.assertFalse(os.path.lexists(self.base / "never"))
        for name in (ASKS + ".bak", "private/reply-asks", "private/reply-asks.json/x"):
            with self.subTest(member=name):
                self.assertFalse(backup._supported_member_path(name))


if __name__ == "__main__":
    unittest.main()
