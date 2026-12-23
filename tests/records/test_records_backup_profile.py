"""DFGL-12A: records backup / backup-verify through the real CLI on a project produced by the real pipeline."""
import hashlib
import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from campaign_tool.records import approval_queue, cli, e2e_proof, public_packets, publish, records_backup, run
from campaign_tool.records.intake import imap_intake
from campaign_tool.records.recovery import backup_v2 as v2
from campaign_tool.records.recovery.records_profile import INTAKE, LEDGER, PORTAL
from tests.records.mail_fixture import synthetic_email

ROOT = Path(__file__).resolve().parents[2]
PACKET = {"kind": "document", "agency_key": "ex-pd", "request_id": "r1", "source": "doc-1", "title": "Policy released",
          "text": "Example PD released its ALPR policy.",
          "documents": [{"sha256": "a" * 64, "date_received": "2026-11-03", "redaction_ids": ["red-1"]}]}


def tree_state(root):
    out = []
    for path in sorted(Path(root).rglob("*")):
        info = path.lstat()
        out.append((str(path), info.st_mode, info.st_size, info.st_mtime_ns,
                    hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else ""))
    return out


class RecordsBackupCli(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(prefix="records-backup-")
        cls.addClassCleanup(cls.tmp.cleanup)
        base = Path(cls.tmp.name)
        content = base / "campaign" / "content"
        content.mkdir(parents=True)
        (content / "agencies.json").write_text(json.dumps(
            [{"agency_id": "ca-agency", "name": "Agency", "profile": {"status": "Records requested", "summary": "s"}}]))
        message = base / "m.eml"
        message.write_bytes(synthetic_email())
        report = e2e_proof.replay(message, base / "out", base / "campaign")
        assert report["result"] == "PASS"
        cls.project = base / "out" / "replay" / "project"
        with closing(sqlite3.connect(cls.project / "processing-v1" / "ledger.sqlite")) as con, con:  # what a polled mailbox adds
            con.executescript(imap_intake.CHECKPOINTS_SQL)
            con.execute("INSERT INTO mail_checkpoints VALUES('local','inbox',1,7,NULL,'2026-11-01T00:00:00+00:00')")
        con.close()
        approval_queue.add_draft(str(cls.project), item_id="1" * 64, kind="reply-extension", agency_id="ca-agency",
                                 request_id="req-1", body="Please extend.", evidence={"findings": [], "deadlines": []},
                                 source_run_id="run_20260101T060000Z_0a1b2c3d")
        public_packets.init(str(cls.project))
        public_packets.propose(str(cls.project), PACKET)
        cls.counter = 0

    def setUp(self):
        self.before = tree_state(self.project)
        self.addCleanup(lambda: self.assertEqual(tree_state(self.project), self.before, "source tree changed"))
        type(self).counter += 1
        self.work = Path(self.tmp.name) / ("w%d" % self.counter)
        self.work.mkdir(mode=0o700)

    def run_cli(self, *args):
        done = subprocess.run([sys.executable, "-B", "-m", "campaign_tool.records", *args], cwd=ROOT,
                              capture_output=True, text=True, timeout=300)
        self.assertEqual(done.stderr, "")
        first, *self.lines = done.stdout.splitlines()  # --check-profile adds plain count lines after the JSON line
        line = json.loads(first)
        self.assertNotIn(str(self.project), done.stdout)  # codes and counts only
        return done.returncode, line

    def evidence(self, name="quiescence.json", **changes):
        doc = {"schema": "records-quiescence-v1", "basis": "independent_all_writer_audit", "roots": [str(self.project)],
               "observed_utc": datetime.now(timezone.utc).isoformat(), "all_writers_stopped": True,
               "checks": {"units": {}, "open_files": {}, "run_lock": "free", "arrival_pending": False},
               "auditor": "records quiescence-audit", **changes}
        path = self.work / name
        path.write_text(json.dumps(doc))
        return str(path)

    def backup(self, evidence=None, *extra):
        return self.run_cli("backup", "--project", str(self.project), "--into", str(self.work / "sets"),
                            "--quiescence", evidence or self.evidence(), *extra)

    def test_commands_registered(self):
        self.assertEqual(cli.COMMANDS["backup"], ("records_backup", "backup_main"))
        self.assertEqual(cli.COMMANDS["backup-verify"], ("records_backup", "verify_main"))

    def test_check_profile_classifies_every_file(self):
        code, line = self.run_cli("backup", "--check-profile", "--project", str(self.project))
        self.assertEqual((code, line["code"], line["unclassified"]), (0, "OK", 0))
        self.assertTrue(v2.REQUIRED_ROLES <= set(line["roles"]), line["roles"])
        self.assertEqual(sum(1 for p in self.project.rglob("*") if p.is_file()),
                         line["files"])
        self.assertTrue({"rebuildable", "process_state"} <= set(line["excluded"]))
        self.assertEqual(self.lines, ["out_of_scope_legacy: files 0, bytes 0", "referenced_outside_set: 0",
                                      "absent_roles: none", "root_owner: caller"])

    def test_unknown_file_makes_profile_incomplete(self):
        parent = self.project / "processing-v1"
        saved = parent.stat()
        extra = parent / "stray.bin"
        extra.write_bytes(b"x")

        def restore():
            extra.unlink()
            os.utime(parent, ns=(saved.st_atime_ns, saved.st_mtime_ns))
        self.addCleanup(restore)
        code, line = self.run_cli("backup", "--check-profile", "--project", str(self.project))
        self.assertEqual((code, line["code"], line["unclassified"]), (1, "PROFILE_INCOMPLETE", 1))
        code, line = self.backup()
        self.assertEqual((code, line["code"]), (1, "PROFILE_INCOMPLETE"))
        self.assertFalse((self.work / "sets").exists())

    def test_catalog_cards_are_classified_by_exact_name_only(self):
        # The live profile went incomplete on the cataloger's cards (run.py, catalog_stage.preserve_card).
        artifacts = self.project / "processing-v1" / "artifacts"
        made = []

        def add(rel):
            path = artifacts / rel
            created = not path.parent.exists()
            path.parent.mkdir(mode=0o700, exist_ok=True)
            path.write_bytes(b"{}")
            path.chmod(0o400)
            made.append((path, created))

        saved = {p: p.stat() for p in (artifacts,)}

        def restore():
            for path, created in reversed(made):
                path.unlink()
                if created:
                    path.parent.rmdir()
            for p, info in saved.items():
                os.utime(p, ns=(info.st_atime_ns, info.st_mtime_ns))
        self.addCleanup(restore)
        add("a" * 64 + "-card.json")
        add("catalog-card-artifacts/" + "b" * 64 + ".json")
        code, line = self.run_cli("backup", "--check-profile", "--project", str(self.project))
        self.assertEqual((code, line["code"], line["unclassified"]), (0, "OK", 0))
        add("catalog-card-artifacts/not-a-digest.json")
        code, line = self.run_cli("backup", "--check-profile", "--project", str(self.project))
        self.assertEqual((code, line["code"], line["unclassified"]), (1, "PROFILE_INCOMPLETE", 1))

    def test_decisions_applied_journal_is_backed_up_and_bound(self):
        # console_apply's receipt journal (approvals/decisions-applied.jsonl) made the live profile incomplete.
        parent = self.project / "approvals"
        saved = parent.stat()
        journal = parent / "decisions-applied.jsonl"
        raw = b'{"entry_id": "e1", "outcome": "APPLIED"}\n'
        journal.write_bytes(raw)
        journal.chmod(0o600)

        def restore():
            journal.unlink()
            os.utime(parent, ns=(saved.st_atime_ns, saved.st_mtime_ns))
        self.addCleanup(restore)
        code, line = self.run_cli("backup", "--check-profile", "--project", str(self.project))
        self.assertEqual((code, line["code"], line["unclassified"]), (0, "OK", 0))
        code, line = self.backup()
        self.assertEqual((code, line["code"]), (0, "OK"))
        sets = self.work / "sets"
        (target,) = [p for p in sets.iterdir() if p.name.startswith("set-")]
        manifest = json.loads((target / "manifest.json").read_text())
        (row,) = [r for r in manifest["files"] if r["source"] == str(journal)]
        self.assertEqual((row["roles"], row["sha256"]), (["review_bundle"], hashlib.sha256(raw).hexdigest()))
        (entry,) = [json.loads(l) for l in (sets / "backup-digests.jsonl").read_text().splitlines()]
        self.assertEqual(v2.verify_v2(str(target), manifest_sha256=entry["manifest_sha256"])["files"], line["files"])

    def test_live_journals_staging_and_ledger_tables_are_backed_up(self):
        """The live project of 12-21: four file families without a rule, three journals never counted as in scope, and two
        ledger tables (owner_decisions, staging_journal) outside the reviewed schema. Each one refused or thinned the set."""
        saved = self.work / "saved"  # the ledger names its files by absolute path, so the project itself is changed and put back
        shutil.copytree(self.project, saved, symlinks=True)

        def restore():
            shutil.rmtree(self.project)
            saved.rename(self.project)
        self.addCleanup(restore)
        journals = ("approvals/message-links.jsonl", "approvals/mail-drafts.jsonl", "ocr-review-v1/reviews.jsonl",
                    "ocr-review-v1/corrections.jsonl", "analysis-packets-imported.jsonl")
        staged = ("current.json", "content/prop_pkt_1_r0.md", "releases/v-1/manifest.json", "releases/v-1/prop_pkt_1_r0.md")
        seen = "processing-v1/runs/mail-seen-backfill-0123abcd.json"  # AGE-6488: the undo list; its neighbours are rebuildable
        for rel in (*journals, "approvals/mail-drafts.lock", *("processing-v1/site-staging/" + s for s in staged),
                    seen, seen + ".tmp", "processing-v1/runs/extract-run_1.json"):
            path = self.project / rel
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            path.write_bytes(b"" if rel.endswith(".lock") else rel.encode() + b"\n")
        with closing(sqlite3.connect(self.project / LEDGER)) as con:
            con.executescript(publish.DECISIONS_SQL + publish.JOURNAL_SQL)
            for statement in run.REVISIONS_SQL:
                con.execute(statement)
            con.commit()
        code, line = self.run_cli("backup", "--check-profile", "--project", str(self.project), "--explain")
        self.assertEqual((code, line["code"], line["unclassified"]), (0, "OK", 0), self.lines)
        code, line = self.backup()
        self.assertEqual((code, line["code"]), (0, "OK"))
        (target,) = [p for p in (self.work / "sets").iterdir() if p.name.startswith("set-")]
        rows = {r["source"]: r for r in json.loads((target / "manifest.json").read_text())["files"]}
        for rel in journals:
            row = rows[str(self.project / rel)]
            self.assertEqual((row["roles"], row["sha256"]), (["review_bundle"], hashlib.sha256(rel.encode() + b"\n").hexdigest()), rel)
        for rel in staged:
            self.assertEqual(rows[str(self.project / "processing-v1/site-staging" / rel)]["roles"], ["publication_store"], rel)
        self.assertEqual([Path(s).name for s in rows if Path(s).parent.name == "runs"], [Path(seen).name])
        with closing(sqlite3.connect(self.project / LEDGER)) as con:  # still exact: a reviewed table missing its guard is refused
            con.execute("DROP TRIGGER staging_journal_no_delete")
            con.commit()
        code, line = self.run_cli("backup", "--check-profile", "--project", str(self.project))
        self.assertEqual((code, line["code"], line.get("reason")), (1, "PROFILE_INCOMPLETE", "schema_drift"))

    def test_entry_limit_reported(self):
        from campaign_tool.records import records_backup
        out = io.StringIO()
        with mock.patch("campaign_tool.records.recovery.records_profile.MAX_ENTRIES", 3), redirect_stdout(out):
            self.assertEqual(records_backup.backup_main(["--check-profile", "--project", str(self.project)]), 1)
        self.assertEqual(json.loads(out.getvalue().splitlines()[0])["code"], "LIMIT_ENTRIES")

    def test_backup_writes_set_and_trusted_digest_verifies(self):
        evidence = self.evidence()
        code, line = self.backup(evidence)
        self.assertEqual((code, line["code"]), (0, "OK"))
        sets = self.work / "sets"
        (target,) = [p for p in sets.iterdir() if p.name.startswith("set-")]
        digests = sets / "backup-digests.jsonl"
        self.assertEqual(oct(digests.stat().st_mode & 0o777), "0o600")
        (entry,) = [json.loads(l) for l in digests.read_text().splitlines()]
        self.assertEqual(entry["set"], str(target))
        self.assertEqual(entry["evidence_sha256"], hashlib.sha256(Path(evidence).read_bytes()).hexdigest())
        report = v2.verify_v2(str(target), manifest_sha256=entry["manifest_sha256"])
        self.assertEqual(report["files"], line["files"])
        code, line = self.run_cli("backup-verify", "--set", str(target), "--digests", str(digests))
        self.assertEqual((code, line), (0, {"code": "OK", **{k: report[k] for k in ("files", "sqlite_snapshots")}}))
        code, line = self.run_cli("backup-verify", "--set", str(target), "--digests", str(self.work / "missing.jsonl"))
        self.assertEqual((code, line["code"]), (1, "DIGESTS_UNREADABLE"))
        other = self.work / "other.jsonl"
        other.write_text("")
        self.assertEqual(self.run_cli("backup-verify", "--set", str(target), "--digests", str(other))[1]["code"],
                         "DIGEST_NOT_TRUSTED")

    def test_stale_wrong_or_tampered_evidence_is_refused(self):
        stale = (datetime.now(timezone.utc) - timedelta(seconds=300)).isoformat()
        good = self.evidence()
        trusted = hashlib.sha256(Path(good).read_bytes()).hexdigest()
        cases = [(self.evidence("a.json", observed_utc=stale), ()),
                 (self.evidence("b.json", roots=[str(self.project) + "/x"]), ()),
                 (self.evidence("c.json", all_writers_stopped=False), ()), (self.evidence("d.json", schema="other"), ()),
                 (self.evidence("e.json", auditor="someone"), ())]
        tampered = self.evidence("good.json", checks={"units": {}, "open_files": {}, "run_lock": "stale",
                                                      "arrival_pending": False})
        cases.append((tampered, ("--quiescence-sha256", trusted)))
        for evidence, extra in cases:
            code, line = self.backup(evidence, *extra)
            self.assertEqual((code, line["code"]), (1, "QUIESCENCE_REFUSED"), evidence)
        self.assertFalse((self.work / "sets").exists())

    def test_flipped_byte_fails_verification(self):
        self.assertEqual(self.backup()[0], 0)
        sets = self.work / "sets"
        (target,) = [p for p in sets.iterdir() if p.name.startswith("set-")]
        victim = max((target / "payload").iterdir(), key=lambda p: p.stat().st_size)
        victim.chmod(0o600)
        raw = bytearray(victim.read_bytes())
        raw[len(raw) // 2] ^= 1
        victim.write_bytes(bytes(raw))
        code, line = self.run_cli("backup-verify", "--set", str(target), "--digests", str(sets / "backup-digests.jsonl"))
        self.assertEqual((code, line["code"], line["reason"]), (1, "VERIFY_FAILED", "member_hash_or_size_mismatch"))

    def test_destination_inside_project_is_refused(self):
        code, line = self.run_cli("backup", "--project", str(self.project), "--into", str(self.project / "sets"),
                                  "--quiescence", self.evidence())
        self.assertEqual((code, line["code"]), (1, "BACKUP_REFUSED"))

    def damaged_copy(self, rel, statements=(), replace=None):
        """A private copy of the project whose one SQLite store was altered; the shared source tree is never touched."""
        copy = self.work / "project"
        shutil.rmtree(copy, ignore_errors=True)
        shutil.copytree(self.project, copy, symlinks=True)
        target = copy / rel
        if replace is not None:
            target.write_bytes(replace)
        else:
            with closing(sqlite3.connect(target)) as con:
                for statement in statements:
                    con.execute(statement)
                con.commit()
        return copy

    def assert_refused(self, copy, reason):
        code, line = self.run_cli("backup", "--check-profile", "--project", str(copy))
        self.assertEqual((code, line["code"], line.get("reason")), (1, "PROFILE_INCOMPLETE", reason))
        evidence = self.work / "q.json"
        evidence.write_text(json.dumps({"schema": "records-quiescence-v1", "basis": "independent_all_writer_audit",
                                        "roots": [str(copy)], "observed_utc": datetime.now(timezone.utc).isoformat(),
                                        "all_writers_stopped": True, "checks": {}, "auditor": "records quiescence-audit"}))
        code, line = self.run_cli("backup", "--project", str(copy), "--into", str(self.work / "sets"),
                                  "--quiescence", str(evidence))
        self.assertEqual((code, line["code"], line.get("reason")), (1, "PROFILE_INCOMPLETE", reason))
        self.assertFalse((self.work / "sets").exists())

    def test_dropped_integrity_trigger_is_schema_drift(self):
        copy = self.damaged_copy(LEDGER)
        with closing(sqlite3.connect(copy / LEDGER)) as con:
            (trigger,) = con.execute("SELECT name FROM sqlite_master WHERE type='trigger' ORDER BY name LIMIT 1").fetchone()
            con.execute('DROP TRIGGER "%s"' % trigger)
            con.commit()
        self.assert_refused(copy, "schema_drift")

    def test_unreviewed_table_is_schema_drift(self):
        for rel in (LEDGER, INTAKE, PORTAL):
            with self.subTest(rel):
                self.assert_refused(self.damaged_copy(rel, ["CREATE TABLE unreviewed_extra(x)"]), "schema_drift")

    def test_missing_column_is_contained(self):
        copy = self.damaged_copy(INTAKE, ["PRAGMA foreign_keys=OFF", "ALTER TABLE preservations RENAME COLUMN sha TO sha_old"])
        self.assert_refused(copy, "schema_drift")

    def test_corrupt_store_is_contained(self):
        self.assert_refused(self.damaged_copy(LEDGER, replace=b"not a sqlite database" * 200), "database_unreadable")

    def test_truncated_store_is_contained(self):
        raw = (self.project / INTAKE).read_bytes()
        self.assert_refused(self.damaged_copy(INTAKE, replace=raw[:len(raw) // 2 + 1] + b"\xff" * 64), "database_unreadable")

    def test_query_error_after_pinned_schema_is_contained(self):
        out = io.StringIO()
        with mock.patch("campaign_tool.records.recovery.records_profile._database",
                        side_effect=sqlite3.OperationalError("no such column")), redirect_stdout(out):
            self.assertEqual(records_backup.backup_main(["--check-profile", "--project", str(self.project)]), 1)
        line = json.loads(out.getvalue().splitlines()[0])
        self.assertEqual((line["code"], line["reason"]), ("PROFILE_INCOMPLETE", "database_unreadable"))
        self.assertNotIn("column", out.getvalue())


if __name__ == "__main__":
    unittest.main()
