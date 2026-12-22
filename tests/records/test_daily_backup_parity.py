"""AGE-6674: the daily backup and the old attended backup hold the same project (parity), and an old set can be imported."""
import ast
import contextlib
import hashlib
import inspect
import io
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from campaign_tool.records import (approval_queue, cli, daily_backup as daily, document_import, e2e_proof, mail_adoption,
                                   public_packets, publish, records_backup, run)
from campaign_tool.records.intake import document_drop as drop, imap_intake
from campaign_tool.records.ledger import store as ledger_store
from campaign_tool.records.portal.store import Queue
from campaign_tool.records.recovery import records_profile as old_rules
from tests.records.private_fixture import private_fixture_parent
from tests.records.test_run_slice import synthetic_email
from tools import import_backup_v2

FLOOR = "1"
sha = lambda data: hashlib.sha256(data).hexdigest()  # noqa: E731


def named(folder, data, suffix=""):
    return folder + "/" + sha(data) + suffix, data


# One file for every rule of the old profile. The databases, the queue and the public packets come from the pipeline itself.
KEPT = dict([(name, name.encode() + b"\n") for name in (
    *old_rules.JOURNALS, "public-packets.json", ".adoption-config-live-v1.json", "site-changes/sc-1.json",
    "processing-v1/runs/mail-seen-backfill-0123abcd.json", "processing-v1/extract/kept.json", "processing-v1/ocr/p/current.json",
    "processing-v1/context-v1/c.json", "processing-v1/outbox/o.json", "processing-v1/proposals/prop_x/p.md",
    "processing-v1/site-staging/current.json", "processing-v1/site-staging/releases/v-1/manifest.json",
    "processing-v1/mail/%s/receipt.json" % ("a" * 64), "processing-v1/mail/%s/state.json" % ("a" * 64),
    "processing-v1/artifacts/%s-card.json" % ("b" * 64), "processing-v1/artifacts/catalog-card-artifacts/%s.json" % ("c" * 64),
    "processing-v1/awaiting-ocr.jsonl", "processing-v1/.adoption-disabled-v1.json", "processing-v1/.activation-intent-v1.json",
    "processing-v1/.bound-trial-v1.json", "portal-queue-v1/.canonical-binding-v1.json")]
    + [named(folder, folder.encode()) for folder in (
        "processing-v1/intake/blobs", "processing-v1/intake/verification-receipts", "processing-v1/intake/local-capture-receipts",
        "processing-v1/intake/document-receipts", "processing-v1/intake/resolution-policies",
        "processing-v1/artifacts/evidence", "portal-queue-v1/objects")]
    + [named("processing-v1/captured-inputs", b"captured", ".sqlite")])
LEFT_OUT = {"processing-v1/secrets/k.txt": "credential", "approvals/.env.local": "credential", "processing-v1/runs/extract-run_1.json": "rebuildable",
            "processing-v1/runs/mail-seen-x.json.tmp": "rebuildable", "run-outputs/run_1/x.json": "rebuildable", "run-report.json": "rebuildable",
            "processing-v1/extract/extract-ab12cd34/work.json": "rebuildable", "processing-v1/backups/run_1/ledger.sqlite": "prior_backup",
            "processing-v1/backups/run_1/manifest.json": "prior_backup", "processing-v1/ledger.sqlite-shm": "shm", "run.lock": "lock",
            "processing-v1/.lock": "lock", "processing-v1/writer.lock": "lock", "processing-v1/.page.lock": "lock",
            "public-packets.lock": "lock", "approvals/mail-drafts.lock": "lock", "research-1/old/legacy.pdf": "outside", "research-1/n.txt": "outside",
            "processing-v1/ledger.sqlite-wal": "log_in_database"}
# The old way leaves these out without a word (or calls them legacy); the new way holds them.
GAINED = {"public-packets.KILL": b"stop\n", "outbox/outbox.sqlite": None, "public-updates.jsonl": b"{}\n", "manual-events.jsonl": b"{}\n",
          "agency-events/e.json": b"{}\n"}


def quiet(function, *args, **more):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = function(*args, **more)
    return code, out.getvalue()


def dump(raw_or_path):
    if isinstance(raw_or_path, bytes):
        with closing(sqlite3.connect(":memory:")) as con:
            con.deserialize(raw_or_path.replace(b"\x02\x02", b"\x01\x01", 1) if raw_or_path[18:20] == b"\x02\x02" else raw_or_path)
            return list(con.iterdump())
    return dump(raw_or_path.read_bytes())


def tree(root):
    return {str(p.relative_to(root)): p for p in sorted(root.rglob("*")) if p.is_file() and not p.is_symlink()}


def state(root):
    return {str(p.relative_to(root)): (i.st_ino, i.st_mode, i.st_size, i.st_mtime_ns, i.st_ctime_ns, sha(p.read_bytes()) if p.is_file() else "")
            for p in [root, *root.rglob("*")] for i in [p.lstat()]}


class DailyBackupParity(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory(prefix="daily-parity-", dir=private_fixture_parent())
        cls.addClassCleanup(tmp.cleanup)
        cls.addClassCleanup(os.umask, os.umask(0o077))
        cls.base = base = Path(os.path.realpath(tmp.name))
        content = base / "campaign/content"
        content.mkdir(parents=True)
        (content / "agencies.json").write_text(json.dumps(
            [{"agency_id": "ca-agency", "name": "Agency", "profile": {"status": "Records requested", "summary": "s"}}]))
        (base / "m.eml").write_bytes(synthetic_email())
        report = e2e_proof.replay(base / "m.eml", base / "out", base / "campaign", with_adoption=True)
        assert report["result"] == "PASS", report
        cls.project = project = base / "out/replay/project"
        cls.root = project / "processing-v1"
        approval_queue.add_draft(str(project), item_id="1" * 64, kind="reply-extension", agency_id="ca-agency", request_id="req-1",
                                 body="Please extend.", evidence={"findings": [], "deadlines": []}, source_run_id="run_20260101T060000Z_0a1b2c3d")
        public_packets.init(str(project))
        cls.resolved_document()
        with closing(sqlite3.connect(project / daily.LEDGER)) as con:  # every optional table of the old profile
            con.executescript(imap_intake.CHECKPOINTS_SQL + publish.DECISIONS_SQL + publish.JOURNAL_SQL)
            for statement in run.REVISIONS_SQL:
                con.execute(statement)
            con.execute("INSERT INTO mail_checkpoints VALUES('local','inbox',1,7,NULL,'2026-11-01T00:00:00+00:00')")
            con.commit()
            cls.off = base / "home" / old_rules.EXTRA_ROOTS[0] / "ab" / sha(b"off the project")  # a declared store outside
            cls.off.parent.mkdir(mode=0o700, parents=True)
            cls.off.write_bytes(b"off the project")
            con.execute("INSERT INTO originals VALUES(?,15,NULL,NULL,'original','in_scope',?,'captured',NULL,'{}')", (cls.off.name, str(cls.off)))
            con.executemany("INSERT INTO stage_state VALUES(?,?,'pending',NULL,'synthetic','2026-09-22T00:00:00+00:00','legacy','legacy')",
                            ((cls.off.name, stage) for stage in ledger_store.STAGES))
            con.commit()
        with closing(sqlite3.connect(project / daily.INTAKE)) as con:
            con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        cls.made = []
        for rel, data in {**KEPT, **{k: b"" if k.endswith("-wal") else b"left " + k.encode() for k in LEFT_OUT}, **GAINED}.items():
            path = project / rel
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            if data is None:
                with closing(sqlite3.connect(path)) as con:
                    con.executescript("CREATE TABLE sent(id TEXT); INSERT INTO sent VALUES('s1');")
            elif not path.exists():
                path.write_bytes(data)
                path.chmod(0o600)
        time.sleep(1.1)  # so that no file is fresh in the first look
        cls.before = state(project)
        cls.old_way()

    @classmethod
    def resolved_document(cls):
        """A #2644 row: a document an old import only declared, saved through the drop folder and resolved in the ledger."""
        documents, raw = cls.base / "documents", b"Item,Count\nExample,3\n"
        stamp = "2026-09-22T00:00:00+00:00"
        documents.mkdir(mode=0o700)
        (documents / "sample.csv").write_bytes(raw)
        with ledger_store.ledger(cls.root / "ledger.sqlite") as con:
            con.execute("INSERT INTO runs(run_id,kind,started_at,ended_at,engine_version,status,summary) VALUES('legacy','legacy_import',?,?,'x','complete','{}')", (stamp, stamp))
            con.execute("INSERT INTO originals VALUES(?,?,NULL,?,'unresolved','unresolved',NULL,'receipt_validation_pending',NULL,'{}')", (sha(raw), len(raw), stamp))
            for stage in ledger_store.STAGES:
                con.execute("INSERT INTO stage_state VALUES(?,?,'pending',NULL,'synthetic',?,'legacy','legacy')", (sha(raw), stage, stamp))
            con.commit()
        manifest = drop.snapshot(str(documents))
        with mock.patch.object(drop.os, "fstatvfs", return_value=SimpleNamespace(f_flag=os.ST_RDONLY)):
            report = document_import.run_import(str(cls.root), str(documents), manifest["sha256"])
            assert report["status"] == "completed", report
        with closing(sqlite3.connect(cls.root / "ledger.sqlite")) as con:
            assert con.execute("SELECT count(*) FROM original_resolutions").fetchone() == (1,)

    @classmethod
    def old_way(cls):
        cls.into, evidence = cls.base / "backup", cls.base / "quiescence.json"
        cls.into.mkdir(mode=0o700)
        evidence.write_text(json.dumps({
            "schema": "records-quiescence-v1", "basis": "independent_all_writer_audit", "roots": [str(cls.project), str(cls.base / "home" / old_rules.EXTRA_ROOTS[0])], "checks": {},
            "observed_utc": datetime.now(timezone.utc).isoformat(), "all_writers_stopped": True, "auditor": "records quiescence-audit"}))
        with mock.patch.object(old_rules, "_home", lambda: str(cls.base / "home")):
            code, out = quiet(records_backup.backup_main, ["--project", str(cls.project), "--into", str(cls.into), "--quiescence", str(evidence)])
        assert code == 0, out
        cls.old_set, = cls.into.glob("set-*")
        cls.manifest = json.loads((cls.old_set / "manifest.json").read_bytes())

    def rows(self):
        return [json.loads(line) for line in (self.base / "backup-alerts" / daily.DIGESTS).read_text().splitlines()]

    def facts(self):
        """What the engine itself reads from the project, at the path the ledger names."""
        status = run.status(self.root)
        with closing(Queue(self.project / "portal-queue-v1")) as queue:
            portal = {t: [tuple(r) for r in queue.db.execute("SELECT * FROM " + t)] for t in ("portal_items", "portal_versions", "portal_meta")}
        with mock.patch("sys.argv", ["adopt-mail", "--root", str(self.root), "--mail-history", str(self.project / "mail-history")]):
            adopted, out = quiet(mail_adoption.main)
        return status, portal, approval_queue.load_queue(str(self.project)), adopted, json.loads(out)

    def test_1_the_project_holds_one_file_for_every_rule_of_the_old_profile(self):
        """A rule or a name that main adds to the old profile makes this fail until the synthetic project has a file for it."""
        files = set(tree(self.project))
        self.assertLessEqual(set(old_rules.JOURNALS) | set(old_rules.DB_ROLES), files)
        self.assertLessEqual(old_rules.PIPELINE, {name.split("/")[0] for name in files})
        self.assertLessEqual(old_rules.PROCESS, {name.rsplit("/", 1)[-1] for name in files})
        source = ast.parse(textwrap.dedent(inspect.getsource(old_rules._rule)))
        texts = {n.value for n in ast.walk(source) if isinstance(n, ast.Constant) and isinstance(n.value, str)} - {ast.get_docstring(source.body[0])}
        paths = {t for t in texts if re.fullmatch(r"[\w.-]+(/[\w.-]+)*/?", t) and ("/" in t or t.endswith((".json", ".jsonl")))}
        self.assertGreater(len(paths), 20)
        self.assertEqual({t for t in paths if not any(f.startswith(t) for f in files)}, set())
        patterns = [re.compile(t) for t in texts if "[0-9a-f]" in t] + [old_rules.PRIOR_BACKUP, old_rules.EXTRACT_WORK, old_rules.MAIL_SEEN_LIST]
        self.assertEqual([p.pattern for p in patterns if not any(p.fullmatch(f) for f in files)], [])
        self.assertEqual(len(patterns), 5)

    def test_2_both_ways_hold_the_same_project_and_the_engine_reads_the_restored_one(self):
        # The old set first: it writes outside.txt, as in the plan.
        code, out = quiet(import_backup_v2.main, ["--into", str(self.into), "--set", str(self.old_set), "--floor", FLOOR])
        self.assertEqual((code, json.loads(out)["code"], json.loads(out)["gaps"]), (0, "BACKUP_IMPORTED", 0), out)
        # The legacy names of the old list, without the folders that hold records. Only folders are left out by it.
        self.assertEqual((self.base / "backup-alerts/outside.txt").read_text().split(),
                         [".e2e-adoption-config.json", "manual-events.jsonl", "public-updates.jsonl", "research-1"])
        code, out = quiet(daily.daily_main, ["--project", str(self.project), "--into", str(self.into), "--floor", FLOOR])
        self.assertEqual((code, json.loads(out)["code"]), (0, "BACKUP_OK"), out)
        self.assertEqual(state(self.project), self.before)
        imported, today = self.rows()
        listed = json.loads((self.into / "sets" / today["set"]).read_bytes())

        # Every file of the project is in the set or named by its rule; nothing else.
        skipped = listed["skipped"]
        for rel in tree(self.project):
            rule = LEFT_OUT.get(rel) or ("rebuildable" if rel.startswith("run-outputs/") else "lock" if rel.endswith(".lock") else None)
            if rule or rel not in listed["files"]:
                self.assertNotIn(rel, listed["files"])
                top = next((key for key in skipped if rel == key or key.endswith("/") and rel.startswith(key)), None)
                self.assertIsNotNone(top, rel)
                self.assertEqual(skipped[top][0], rule or skipped[top][0], rel)
        self.assertEqual(sum(n for _, n in skipped.values()) + len(listed["files"]), len(tree(self.project)) + 1)  # + the store outside
        self.assertEqual({rule for rule, _ in skipped.values()}, set(LEFT_OUT.values()))
        self.assertEqual(skipped["research-1/"], ["outside", 2])

        # Restore both sets with the same command.
        new, old = self.base / "restored-new", self.base / "restored-old"
        for row, to in ((today, new), (imported, old)):
            code, out = quiet(daily.restore_main, ["--into", str(self.into), "--set", row["set"], "--digests",
                                                   str(self.base / "backup-alerts" / daily.DIGESTS), "--to", str(to), "--floor", FLOOR])
            self.assertEqual((code, json.loads(out)["code"]), (0, "RESTORE_OK"), out)
        held = {row["source"].removeprefix(str(self.project) + "/"): self.old_set / row["path"] for row in self.manifest["files"]}
        got, brought = tree(new / "project"), tree(old / "project")
        off = held.pop(str(self.off)).read_bytes()
        self.assertEqual([Path(str(to / "outside") + str(self.off)).read_bytes() for to in (new, old)], [off, off])
        self.assertEqual(set(held), set(brought))
        self.assertEqual(set(got) - set(held), set(GAINED)
                         | {".t12-sandbox-v1", ".e2e-adoption-config.json"} | {rel for rel in self.before if rel.startswith("mail-history/")
                                                                              and (self.project / rel).is_file()})
        self.assertGreater(len([rel for rel in got if rel.startswith("mail-history/")]), 1)
        self.assertEqual(set(held) - set(got), set())
        for rel, path in held.items():
            self.assertEqual(path.read_bytes(), brought[rel].read_bytes(), rel)
            if rel in daily.REFS:
                self.assertEqual(dump(path), dump(got[rel]), rel)
            else:
                self.assertEqual(path.read_bytes(), got[rel].read_bytes(), rel)
        for rel, path in got.items():
            if not daily.is_database(rel):
                self.assertEqual(path.read_bytes(), (self.project / rel).read_bytes(), rel)
            self.assertEqual(path.stat().st_mode, (self.project / rel).stat().st_mode, rel)

        # The engine reads the restored folder at the project's own path exactly as it read the project.
        away = self.base / "away"
        self.project.rename(away)
        shutil.copytree(away, self.project)
        first = self.facts()
        self.assertEqual((first[3], first[4]["already_adopted"], first[4]["new_messages"], first[4]["incomplete_messages"]), (0, 1, 0, 0), first[4])
        self.follow_the_doc(today["set"])
        self.assertEqual(self.facts(), first)

    def follow_the_doc(self, name):
        """The shell lines of "Restore, step by step" as they stand in the doc; only the lines to fill in are filled in."""
        text = (Path(daily.__file__).parents[2] / "docs/RECORDS-DAILY-BACKUP.md").read_text().split("## Restore, step by step")[1].split("\n## ")[0]
        lines = textwrap.dedent("\n".join(re.findall(r"```sh\n(.*?)```", text, re.S))).splitlines()
        fill = {"BACKUP": self.into, "NEW": self.base / "by the doc", "PROJECT": self.project, "FLOOR": 1, "SET": name}
        for index, line in enumerate(lines):
            key = line.strip().split("=")[0]
            if key in fill:
                lines[index] = "%s='%s'" % (key, fill.pop(key))
        self.assertEqual(fill, {})
        script = self.base / "steps.sh"
        script.write_text("set -e\n" + "\n".join(lines).replace("python3 ", sys.executable + " ") + "\n")
        done = subprocess.run(["sh", str(script)], cwd=Path(daily.__file__).parents[2], capture_output=True, text=True, timeout=120)
        self.assertEqual((done.returncode, done.stderr), (0, ""), done.stdout)
        self.assertEqual(json.loads(done.stdout.splitlines()[0])["set"], name)
        self.assertEqual(json.loads(done.stdout.splitlines()[1])["code"], "RESTORE_OK")
        adopted = json.loads("\n".join(done.stdout.splitlines()[2:]))
        self.assertEqual((adopted["already_adopted"], adopted["new_messages"], adopted["incomplete_messages"]), (1, 0, 0))

    def test_commands_are_registered(self):
        self.assertEqual((cli.COMMANDS["backup-daily"], cli.COMMANDS["backup-restore"]), (("daily_backup", "daily_main"), ("daily_backup", "restore_main")))


if __name__ == "__main__":
    unittest.main()
