"""WP-19-1 C7: quiescence-audit --mount-alias HOST=ALIAS also scans each backup root at its container path, fake /proc."""
import io
import json
import os
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from campaign_tool.records import quiescence_audit as qa, records_backup
from tests.records.test_quiescence_audit import units_text


class MountAlias(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(os.path.realpath(tmp.name))
        self.work = self.base / "work"  # stands for the host dir agentorange-flock binds at /workspace/flockbot/work
        self.project = self.work / "slo"
        (self.project / "processing-v1").mkdir(parents=True)
        self.runtime = self.base / "runtime"
        self.runtime.mkdir()
        (self.runtime / "run-records.lock").touch()
        self.proc = self.base / "proc"
        self.proc.mkdir()
        self.units = self.base / "units"
        self.units.write_text("Captured=%d\n\n" % time.time() + units_text())
        self.out = self.base / "audit.json"
        for patch in (mock.patch.object(qa, "PROC_ROOT", str(self.proc)),
                      mock.patch("campaign_tool.records.recovery.records_profile.EXTRA_ROOTS", ())):
            patch.start()
            self.addCleanup(patch.stop)

    def container_writer(self, pid=4242, path="/workspace/flockbot/work/slo/processing-v1/ledger.sqlite"):
        (self.proc / str(pid) / "fd").mkdir(parents=True)
        (self.proc / str(pid) / "fd" / "3").symlink_to(path)  # what the host /proc shows for a container process

    def audit(self, *aliases):
        argv = ["--project", str(self.project), "--runtime", str(self.runtime), "--units-file", str(self.units),
                "--out", str(self.out)]
        for alias in aliases:
            argv += ["--mount-alias", alias]
        with redirect_stdout(io.StringIO()) as stdout:
            code = qa.main(argv)
        lines = stdout.getvalue().split()
        return code, lines, (json.loads(self.out.read_text()) if self.out.exists() else None)

    def test_container_writer_missed_without_alias(self):  # the measured gap, kept as the control
        self.container_writer()
        code, _, doc = self.audit()
        self.assertEqual((code, doc["checks"]["open_files"]["count"]), (0, 0))
        self.assertNotIn("mount_aliases", doc["checks"])  # legacy evidence unchanged without the flag

    def test_container_writer_seen_through_alias(self):
        self.container_writer()
        code, lines, doc = self.audit("%s=/workspace/flockbot/work" % self.work)
        self.assertEqual(code, 1)
        self.assertIn("OPEN_FILE", lines)
        self.assertEqual(doc["checks"]["open_files"]["count"], 1)
        self.assertEqual(doc["checks"]["mount_aliases"], {
            "declared": [[str(self.work), "/workspace/flockbot/work"]],
            "alias_roots": ["/workspace/flockbot/work/slo"], "unmatched": 0})
        self.assertIs(doc["all_writers_stopped"], False)

    def test_alias_equal_to_root_and_cwd(self):
        (self.proc / "51" / "fd").mkdir(parents=True)
        (self.proc / "51" / "cwd").symlink_to("/c/slo")
        code, lines, doc = self.audit("%s=/c/slo" % self.project)
        self.assertEqual((code, doc["checks"]["open_files"]["count"]), (1, 1))

    def test_sibling_prefix_is_not_a_match(self):
        self.container_writer(path="/workspace/flockbot/work/slo-old/x")  # outside the root at its alias
        code, lines, doc = self.audit("%s=/workspace/flockbot/work" % self.work)
        self.assertEqual((code, doc["checks"]["open_files"]["count"], doc["all_writers_stopped"]), (0, 0, True))

    def test_quiet_alias_audit_is_accepted_by_backup_evidence_check(self):
        code, _, doc = self.audit("%s=/workspace/flockbot/work" % self.work)
        self.assertEqual(code, 0)
        quiescence = records_backup._evidence(self.out, None, (str(self.project),))
        self.assertTrue(quiescence.all_writers_stopped)

    def test_unmatched_alias_fails_closed(self):
        code, lines, doc = self.audit("/elsewhere=/workspace/flockbot/work")
        self.assertEqual(code, 1)
        self.assertIn("MOUNT_ALIAS_UNMATCHED", lines)
        self.assertEqual(doc["checks"]["mount_aliases"]["unmatched"], 1)

    def test_invalid_alias_refused_before_any_evidence(self):
        for bad in ("noequals", "relative=/c", "/h=relative", "/h=/h", "/h/../x=/c", "/=/c", "/h=/c/", "/h;x=/c"):
            with self.subTest(bad=bad):
                code, lines, doc = self.audit(bad)
                self.assertEqual((code, lines, doc), (2, ["MOUNT_ALIAS_INVALID"], None))

    def test_roots_user_scan_includes_alias(self):
        self.container_writer()
        with mock.patch.object(qa, "_open_files_user", wraps=qa._open_files_user) as scan, \
                mock.patch("campaign_tool.records.recovery.records_profile.named_account",
                           lambda name, **kw: (name, str(self.base / "home-coder"))):
            doc = qa._audit(str(self.project), str(self.runtime), str(self.units), roots_user="coder",
                            aliases=[(str(self.work), "/workspace/flockbot/work")])
        self.assertEqual(scan.call_args[0][0], [str(self.project), "/workspace/flockbot/work/slo"])
        self.assertEqual(doc["checks"]["open_files"]["count"], 1)


if __name__ == "__main__":
    unittest.main()
