"""Stage 17 live evidence only for a proposal really published (and, if withdrawn, really withdrawn) on the named target.

Synthetic throughout: the preaccepted publication fixture of test_publish and the real publish.approve/publish/rollback API in a
temporary directory. Each test names the believable bug it catches.
"""
import contextlib
import hashlib
import io
import json
import os
from datetime import datetime, timezone
from pathlib import Path
import tempfile
import unittest

from campaign_tool.records import golive_adapt_staging as ga, golive_record, publish
from campaign_tool.records.run import Pipeline, status
from campaign_tool.records.run_stages import SANDBOX_MARKER
from tests.records import preaccepted_publication as accepted_fixture
from tests.records.test_run_slice import synthetic_email

NOW = datetime(2030, 1, 1, tzinfo=timezone.utc)


class StagingAdapterTests(unittest.TestCase):
    def setUp(self):
        os.umask(0o077)
        tmp = tempfile.TemporaryDirectory(prefix="records-staging-adapter-")
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        os.chmod(self.base, 0o700)
        inbox = self.base / "inbox"
        inbox.mkdir(mode=0o700)
        (inbox / "response.eml").write_bytes(synthetic_email())
        self.root = self.base / "root"
        self.staging = self.base / "staging"
        pipeline = Pipeline(self.root)
        accepted_fixture.policy(pipeline)
        accepted_fixture.seed(pipeline, b"synthetic-transmittal-original", "# Synthetic transmittal\n")
        proposals = [p["id"] for p in status(self.root)["proposals"]]
        self.proposal = next(p for p in proposals if "retained for 90 days" in
                             (self.root / "proposals/public" / (p + ".md")).read_text())
        publish.approve(self.root, self.proposal, owner_id="owner@example.invalid")

    def stage_and_withdraw(self):
        self.published = publish.publish(self.root, self.proposal, staging=self.staging)
        self.rolled = publish.rollback(self.root, self.proposal, staging=self.staging, reason="synthetic withdrawal")

    def refused(self, code):
        with self.assertRaises(ga.Refused) as caught:
            ga.assess(self.root, self.staging, self.proposal, NOW)
        self.assertEqual(caught.exception.args[0], code)

    def tree(self):
        # SQLite may create empty -wal/-shm sidecars for any read-only reader of a WAL ledger (as every existing reader does);
        # they hold no data. Every other file, including ledger.sqlite itself, must stay byte-identical.
        files = {p.relative_to(self.base).as_posix(): p.read_bytes() for p in sorted(self.base.rglob("*")) if p.is_file()}
        self.assertEqual(files.pop("root/ledger.sqlite-wal", b""), b"")
        files.pop("root/ledger.sqlite-shm", None)
        return {name: hashlib.sha256(data).hexdigest() for name, data in files.items()}

    def test_a_staged_and_withdrawn_proposal_yields_one_row_the_recorder_accepts(self):
        # Bug caught: a row the real live recorder rejects, or one that leaks packet text or paths.
        self.stage_and_withdraw()
        row, counts = ga.assess(self.root, self.staging, self.proposal, NOW)
        self.assertEqual((row["stage"], row["kind"], row["result"], row["actor"], row["engine"], row["codes"]),
                         ("17", "live", "pass", "operator", None, []))
        self.assertEqual((row["source"]["schema"], row["source"]["name"]), (ga.SCHEMA, "current.json"))
        self.assertEqual(counts, {"proposal_id": self.proposal, "publish_version": self.published["version"],
                                  "rollback_version": self.rolled["version"],
                                  "content_sha256": self.published["content_sha256"]})
        dump = json.dumps([row, counts])
        self.assertNotIn("retained for 90 days", dump)
        self.assertNotIn(str(self.base), dump)
        receipt = self.base / "live.json"
        receipt.write_text(json.dumps([row]))
        self.assertEqual(golive_record.from_live(receipt, NOW), [row])

    def test_b_a_first_publish_still_served_counts_without_a_withdrawal_drill(self):
        # Bug caught: requiring a publish-then-withdraw drill on top of the first real staging publish (G's LEAN PROOF).
        published = publish.publish(self.root, self.proposal, staging=self.staging)
        row, counts = ga.assess(self.root, self.staging, self.proposal, NOW)
        self.assertEqual((row["stage"], row["kind"], row["result"], row["codes"]), ("17", "live", "pass", []))
        self.assertEqual(counts, {"proposal_id": self.proposal, "publish_version": published["version"],
                                  "rollback_version": None, "content_sha256": published["content_sha256"]})
        self.assertNotIn("retained for 90 days", json.dumps([row, counts]))
        receipt = self.base / "live.json"
        receipt.write_text(json.dumps([row]))
        self.assertEqual(golive_record.from_live(receipt, NOW), [row])

    def test_b_served_bytes_that_differ_from_the_publish_are_refused(self):
        # Bug caught: counting a served packet whose staging content no longer is the approved, journaled bytes.
        publish.publish(self.root, self.proposal, staging=self.staging)
        served = self.staging / "content" / (self.proposal + ".md")
        original = served.read_bytes()
        served.write_bytes(original + b"\nEdited on staging.\n")
        self.refused(ga.RELEASE_CHANGED)
        served.unlink()
        self.refused(ga.RELEASE_CHANGED)
        served.write_bytes(original)
        ga.assess(self.root, self.staging, self.proposal, NOW)

    def test_c_nothing_published_is_refused(self):
        # Bug caught: an empty journal or a different target treated as published.
        self.refused(ga.NOT_PUBLISHED)  # approved, journal table present, nothing staged yet
        self.stage_and_withdraw()
        other = self.base / "other-staging"
        with self.assertRaises(ga.Refused) as caught:
            ga.assess(self.root, other, self.proposal, NOW)
        self.assertEqual(caught.exception.args[0], ga.NOT_PUBLISHED)

    def test_d_release_bytes_edited_after_publish_are_refused(self):
        # Bug caught: trusting the staging files instead of the ledger-bound journal bytes.
        self.stage_and_withdraw()
        folder = self.staging / "releases" / self.published["version"]
        content = folder / (self.proposal + ".md")
        original = content.read_bytes()
        content.write_bytes(original + b"\nEdited after publish.\n")
        self.refused(ga.RELEASE_CHANGED)
        content.write_bytes(original)
        manifest = folder / "manifest.json"
        manifest.write_bytes(manifest.read_bytes() + b"\n")
        self.refused(ga.RELEASE_CHANGED)

    def test_e_sandbox_marker_is_refused(self):
        # Bug caught: a rehearsal sandbox recorded as live evidence.
        self.stage_and_withdraw()
        (self.base / SANDBOX_MARKER).write_bytes(b'{"sandbox_marker_version":1}\n')
        self.refused(ga.SANDBOX)

    def test_f_the_adapter_leaves_every_file_and_the_ledger_byte_identical(self):
        # Bug caught: a "read-only" check that recovers, creates directories or writes the ledger.
        self.stage_and_withdraw()
        before = self.tree()
        ga.assess(self.root, self.staging, self.proposal, NOW)
        with self.assertRaises(ga.Refused):
            ga.assess(self.root, self.base / "missing-staging", self.proposal, NOW)
        self.assertEqual(self.tree(), before)
        self.assertFalse((self.base / "missing-staging").exists())

    def test_main_prints_a_json_array_or_the_refusal_code(self):
        self.stage_and_withdraw()
        args = ["--root", str(self.root), "--staging", str(self.staging), "--proposal", self.proposal]
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            self.assertEqual(ga.main(args + ["--json"]), 0)
            self.assertEqual(ga.main(["--root", str(self.root), "--staging", str(self.base / "x"),
                                      "--proposal", self.proposal]), 2)
        (row,) = json.loads(out.getvalue())
        self.assertEqual(row["stage"], "17")
        self.assertEqual(err.getvalue(), ga.NOT_PUBLISHED + "\n")

    @unittest.skipIf(os.geteuid() == 0, "root reads mode-000 files")
    def test_main_refuses_an_os_read_error_without_a_traceback_or_path(self):
        # Bug caught: an unreadable current.json or content file escaping as a traceback (exit 1) that prints the path.
        self.stage_and_withdraw()
        args = ["--root", str(self.root), "--staging", str(self.staging), "--proposal", self.proposal]
        for unreadable in (self.staging / "current.json", self.staging / "content"):
            mode = unreadable.stat().st_mode
            os.chmod(unreadable, 0)
            try:
                out, err = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    self.assertEqual(ga.main(args), 2)
            finally:
                os.chmod(unreadable, mode)
            self.assertEqual((out.getvalue(), err.getvalue()), ("", ga.UNAVAILABLE + "\n"))
            self.assertNotIn(str(self.base), err.getvalue())


if __name__ == "__main__":
    unittest.main()
