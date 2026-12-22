"""Synthetic tests for mail-history receipt adoption (records adopt-mail).

No live mailbox, private records, credentials or network. Fixtures reuse the
independent legacy export builder in mail_fixture.
"""
import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

from campaign_tool.records import mail_adoption
from campaign_tool.records.intake import eml_export

from tests.records.mail_fixture import legacy_export


def write_private(path, data):
    path = Path(path)
    fd = os.open(path, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as out:
        out.write(data)
    os.chmod(path, 0o600)


class MailAdoptionTests(unittest.TestCase):
    def setUp(self):
        from campaign_tool.records.run import Pipeline  # here, because it still imports the old writer (runner/)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name).resolve()
        self.pipeline = Pipeline(self.base / "processing")
        self.root = self.pipeline.root.path
        self.export = self.base / "mail-history"
        self.export.mkdir(mode=0o700)
        self.receipts = [legacy_export(self.export, uid=uid)[1] for uid in (41, 42, 43)]

    def config(self, adoption="enabled", marker=None):
        path = self.base / "adoption.json"
        write_private(path, json.dumps({"schema": mail_adoption.CONFIG_SCHEMA, "source": "mail-history",
                                        "adoption": adoption, "disable_marker_sha256": marker}).encode())
        return path

    def marker(self):
        data = b'{"action":"disable_new_adoption","schema":"synthetic"}\n'
        write_private(self.root / mail_adoption.DISABLE_MARKER, data)
        return hashlib.sha256(data).hexdigest()

    def count(self, sql):
        con = sqlite3.connect((self.root / "ledger.sqlite").as_uri() + "?mode=ro", uri=True)
        try:
            return con.execute(sql).fetchone()[0]
        finally:
            con.close()

    def adopt(self, **kw):
        return mail_adoption.adopt(self.root, self.export, **kw)

    def tree(self):
        """Mode, size, mtime and hash of every file below the base, and the mtime of every folder."""
        result = {}
        for base, _, files in os.walk(self.base):
            result[base] = os.lstat(base).st_mtime_ns
            for path in (Path(base) / name for name in files):
                info = path.lstat()
                result[str(path)] = (info.st_mode, info.st_size, info.st_mtime_ns, hashlib.sha256(path.read_bytes()).hexdigest())
        return result

    def declare(self, sha, size, scope, storage=None, first_seen="2026-01-01T00:00:00+00:00"):
        """An original the ledger already holds before the mail arrives, with nothing accepted yet."""
        from campaign_tool.records.ledger import store
        with store.ledger(self.root / "ledger.sqlite") as con:
            con.execute("INSERT INTO runs(run_id,kind,started_at,ended_at,engine_version,status,summary) "
                        "VALUES('synthetic','legacy_import','2026-01-01','2026-01-01','synthetic','complete','{}')")
            con.execute("INSERT INTO originals VALUES(?,?,?,?,?,?,?,?,?,?)",
                        (sha, size, None, first_seen, scope and "original", scope, storage, "captured", "eml", "{}"))
            for stage in store.STAGES:
                con.execute("INSERT INTO stage_state VALUES(?,?,'pending',NULL,'synthetic','2026-01-01','synthetic','declared')",
                            (sha, stage))
            con.commit()

    def test_dry_run_counts_and_writes_nothing(self):
        before = (self.root / "ledger.sqlite").read_bytes()
        report = self.adopt()
        self.assertEqual(report["mode"], "dry-run")
        self.assertEqual((report["receipts"], report["attachments"]), (3, 3))
        self.assertEqual((report["pending_messages"], report["pending_attachments"]), (3, 3))
        self.assertEqual(report["already_adopted"], 0)
        self.assertEqual(report["gate"]["state"], "disabled_no_config")
        self.assertEqual(self.count("SELECT count(*) FROM mail_messages"), 0)
        self.assertEqual((self.root / "ledger.sqlite").read_bytes(), before)
        # Report is count-only: no account names, folders or paths.
        text = json.dumps(report)
        for private in ("fixture-account", "Records", str(self.export), "objects/"):
            self.assertNotIn(private, text)

    def test_dry_run_leaves_records_root_tree_identical(self):
        # store.ledger(readonly=True) would create -wal/-shm sidecars; a dry run
        # must leave every path, mode, size, mtime and byte unchanged, both
        # before and after a completed apply.
        config = self.config()
        before = self.tree()
        self.adopt(config_path=config)
        self.assertEqual(self.tree(), before)
        self.adopt(config_path=config, apply=True)
        before = self.tree()
        report = self.adopt(config_path=config)
        self.assertEqual((report["pending_messages"], report["already_adopted"]), (0, 3))
        self.assertEqual(self.tree(), before)

    def test_apply_refused_without_open_gate(self):
        with self.assertRaisesRegex(mail_adoption.AdoptionError, "disabled_no_config"):
            self.adopt(apply=True)
        with self.assertRaisesRegex(mail_adoption.AdoptionError, "disabled_by_config"):
            self.adopt(apply=True, config_path=self.config("disabled"))
        self.assertEqual(self.count("SELECT count(*) FROM mail_messages"), 0)

    def test_disable_marker_honoured_until_config_pins_it(self):
        sha = self.marker()
        with self.assertRaisesRegex(mail_adoption.AdoptionError, "disabled_by_marker"):
            self.adopt(apply=True, config_path=self.config())
        with self.assertRaisesRegex(mail_adoption.AdoptionError, "disabled_by_marker"):
            self.adopt(apply=True, config_path=self.config(marker="0" * 64))
        report = self.adopt(apply=True, config_path=self.config(marker=sha))
        self.assertEqual(report["gate"]["state"], "enabled_marker_superseded_by_config")
        self.assertEqual(report["adopted_messages"], 3)
        # Gate is configuration only: the marker is never deleted or changed.
        self.assertEqual(hashlib.sha256((self.root / mail_adoption.DISABLE_MARKER).read_bytes()).hexdigest(), sha)

    def test_pinned_marker_that_disappeared_fails_closed(self):
        sha = self.marker()
        (self.root / mail_adoption.DISABLE_MARKER).unlink()
        with self.assertRaisesRegex(mail_adoption.AdoptionError, "marker_binding_mismatch"):
            self.adopt(apply=True, config_path=self.config(marker=sha))

    def test_apply_then_rerun_is_idempotent(self):
        config = self.config()
        report = self.adopt(apply=True, config_path=config)
        self.assertEqual((report["adopted_messages"], report["adopted_attachments"]), (3, 3))
        self.assertEqual(report["failures"], {})
        self.assertEqual(report["after"], {"already_adopted": 3, "new_messages": 0, "incomplete_messages": 0,
                                           "pending_messages": 0, "coded_gap_messages": 0, "coded_gaps": {},
                                           "unaccepted_coded_gaps": {}, "identity_conflicts": {},
                                           "unfinalized_runs": 0})
        self.assertEqual(self.count("SELECT count(*) FROM mail_messages"), 3)
        self.assertEqual(self.count("SELECT count(*) FROM occurrences WHERE kind='attachment'"), 3)
        summary = json.loads(self.count("SELECT summary FROM runs WHERE run_id LIKE 'mail-history-%'"))
        self.assertEqual(summary["runner_summary"]["source"], "mail-history")
        self.assertEqual(summary["runner_outcome"], "completed")
        runs = self.count("SELECT count(*) FROM runs")
        before = (self.root / "ledger.sqlite").read_bytes()
        again = self.adopt(apply=True, config_path=config)
        self.assertEqual((again["adopted_messages"], again["pending_messages"], again["already_adopted"]), (0, 0, 3))
        self.assertEqual(self.count("SELECT count(*) FROM mail_messages"), 3)
        self.assertEqual(self.count("SELECT count(*) FROM runs"), runs)
        self.assertEqual((self.root / "ledger.sqlite").read_bytes(), before)

    def test_partial_prior_adoption_only_adopts_remainder(self):
        config = self.config()
        extra = legacy_export(self.export, uid=44)[0]
        os.rename(extra, self.base / "held.json")
        self.adopt(apply=True, config_path=config)
        os.rename(self.base / "held.json", extra)
        report = self.adopt(apply=True, config_path=config)
        self.assertEqual((report["receipts"], report["already_adopted"], report["adopted_messages"]), (4, 3, 1))
        self.assertEqual(self.count("SELECT count(*) FROM mail_messages"), 4)

    def test_invalid_receipt_is_a_coded_gap(self):
        eml_export._ensure_private(self.export / "receipts" / "broken.json", b'{"complete": false}\n')
        report = self.adopt()
        self.assertEqual(report["receipts"], 3)
        self.assertEqual(report["gaps"], {"incomplete_receipt": 1})

    def test_legacy_unresolved_original_is_a_coded_gap_never_sent_to_backend(self):
        _, receipt = legacy_export(self.export, uid=50, body="A different synthetic body.\n")
        sha = receipt["original_eml"]["sha256"]
        from campaign_tool.records.ledger import store
        with store.ledger(self.root / "ledger.sqlite") as con:
            con.execute("INSERT INTO originals VALUES(?,?,?,?,?,?,?,?,?,?)",
                        (sha, receipt["original_eml"]["bytes"], None, "2026-01-01T00:00:00+00:00",
                         "unresolved", "unresolved", None, "captured", "eml", "{}"))
            con.commit()
        dry = self.adopt()
        self.assertEqual(dry["coded_gaps"], {"original_scope_unresolved": 1})
        self.assertEqual((dry["new_messages"], dry["eligible_new_messages"], dry["pending_messages"]), (4, 3, 3))
        report = self.adopt(apply=True, config_path=self.config())
        self.assertEqual(report["adopted_messages"], 3)
        self.assertEqual(report["failures"], {})
        self.assertEqual(report["after"], {"already_adopted": 3, "new_messages": 1, "incomplete_messages": 0,
                                           "pending_messages": 0, "coded_gap_messages": 1,
                                           "coded_gaps": {"original_scope_unresolved": 1},
                                           "unaccepted_coded_gaps": {}, "identity_conflicts": {},
                                           "unfinalized_runs": 0})
        self.assertFalse(mail_adoption.blocking(report))
        self.assertFalse((self.root / "intake" / "blobs" / sha).exists())
        # The legacy declaration is left untouched.
        self.assertEqual(self.count("SELECT scope FROM originals WHERE sha256='" + sha + "'"), "unresolved")

    def test_rejects_invalid_config_and_export_inside_root(self):
        path = self.base / "bad.json"
        write_private(path, json.dumps({"schema": "other"}).encode())
        with self.assertRaisesRegex(mail_adoption.AdoptionError, "adoption_config_invalid"):
            self.adopt(config_path=path)
        os.chmod(self.config(), 0o644)
        with self.assertRaisesRegex(mail_adoption.AdoptionError, "adoption_config_invalid"):
            self.adopt(config_path=self.base / "adoption.json")
        with self.assertRaisesRegex(mail_adoption.AdoptionError, "export_inside_records_root"):
            mail_adoption.adopt(self.root, self.root / "mail")

    def test_both_config_formats_load_without_a_policy(self):
        path, policy, pins = self.base / "adoption.json", "legacy_resolution_policy_sha256", "legacy_resolution_historical_policy_pins"
        v1, v2 = {"schema": "mail-history-adoption-v1"}, {"schema": "mail-history-adoption-v2"}
        baseline = self.adopt()
        for fields in (v1, v2, {**v2, policy: None}, {**v2, pins: []}, {**v2, policy: None, pins: []}):
            with self.subTest(fields=fields):
                config = {**fields, "source": "mail-history", "adoption": "enabled"}
                raw = json.dumps(config).encode()
                write_private(path, raw)
                self.assertEqual(mail_adoption.load_config(path), (config, hashlib.sha256(raw).hexdigest()))
                report = self.adopt(config_path=path)
                self.assertEqual((report["gate"]["state"], report["pending_messages"]), ("enabled", 3))
                self.assertEqual({**report, "gate": None}, {**baseline, "gate": None})

    def test_config_that_names_a_policy_is_refused_before_the_lock_and_any_write(self):
        path = self.base / "adoption.json"
        pin = {"policy_sha256": "a" * 64, "introduced_at": "2026-01-01T00:00:00Z", "provenance_sha256": "b" * 64, "originals": ["c" * 64]}
        for fields in ({"legacy_resolution_policy_sha256": "a" * 64}, {"legacy_resolution_historical_policy_pins": [pin]}):
            write_private(path, json.dumps({"schema": "mail-history-adoption-v2", "source": "mail-history", "adoption": "enabled", **fields}).encode())
            before = self.tree()
            for apply in (False, True):
                out = io.StringIO()
                argv = ["adopt-mail", "--root", str(self.root), "--mail-history", str(self.export), "--config", str(path)]
                with self.subTest(fields=list(fields), apply=apply), contextlib.redirect_stdout(out), \
                        patch.object(sys, "argv", argv + ["--apply"] * apply), \
                        patch("campaign_tool.records.run.root_lock", side_effect=AssertionError("the lock was asked for")):
                    self.assertEqual(mail_adoption.main(), 2)
                    self.assertEqual(json.loads(out.getvalue()), {"source": "mail-history", "status": "refused",
                                                                  "code": "adoption_config_names_policy"})
            self.assertEqual(self.tree(), before)

    def test_config_is_read_strictly(self):
        good = {"schema": "mail-history-adoption-v2", "source": "mail-history", "adoption": "enabled"}
        raw, path = json.dumps(good).encode(), self.base / "adoption.json"
        for bad in (raw[:-1] + b',"adoption":"enabled"}', raw[:-1] + b',"disable_marker_sha256":NaN}', b"[]", b"[" * 100000,
                    raw + b" " * 64 * 1024, json.dumps({**good, "path": "elsewhere"}).encode(),
                    json.dumps({**good, "disable_marker_sha256": "A" * 64}).encode(),
                    json.dumps({**good, "schema": "mail-history-adoption-v1", "legacy_resolution_policy_sha256": None}).encode()):
            with self.subTest(bad=bad[-60:]):
                write_private(path, bad)
                with self.assertRaisesRegex(mail_adoption.AdoptionError, "^adoption_config_invalid$"):
                    mail_adoption.load_config(path)
        write_private(path, raw)
        self.assertEqual(mail_adoption.load_config(path)[0], good)
        (self.base / "link.json").symlink_to(path)
        (self.base / "folder").symlink_to(self.base)
        os.mkfifo(self.base / "pipe", 0o600)
        for name in ("link.json", "folder/adoption.json", "pipe", "mail-history", "missing.json"):
            with self.subTest(name=name), self.assertRaisesRegex(mail_adoption.AdoptionError, "^adoption_config_invalid$"):
                mail_adoption.load_config(self.base / name)

    def test_config_changed_before_the_lock_is_refused(self):
        from campaign_tool.records.run import root_lock
        config = self.config()
        raw = config.read_bytes()
        with root_lock(self.root):
            pass  # leaves its lock file, which is no write of the adoption
        before = self.tree()
        for changed in (raw.replace(b'"enabled"', b'"disabled"'), raw + b"\n"):
            @contextlib.contextmanager
            def lock(root):
                with root_lock(root):
                    write_private(config, changed)
                    yield
            write_private(config, raw)
            with self.subTest(changed=changed[-20:]), patch("campaign_tool.records.run.root_lock", lock), \
                    self.assertRaisesRegex(mail_adoption.AdoptionError, "^adoption_gate_changed$"):
                self.adopt(apply=True, config_path=config)
        after = self.tree()
        self.assertEqual([path for path in after if after[path] != before.get(path)], [str(config)])

    def test_apply_refuses_while_another_writer_holds_the_root(self):
        from campaign_tool.records.run import root_lock
        config = self.config()
        with root_lock(self.root):
            before = self.tree()
            with self.assertRaisesRegex(RuntimeError, "root_locked"):
                self.adopt(apply=True, config_path=config)
            self.assertEqual(self.tree(), before)

    def test_missing_or_symlinked_ledger_is_refused_and_not_created(self):
        ledger = self.root / "ledger.sqlite"
        ledger.rename(self.root / "held-ledger")
        before = self.tree()
        with self.assertRaisesRegex(ValueError, "required file unavailable"):
            self.adopt()
        self.assertEqual(self.tree(), before)
        ledger.symlink_to(self.root / "held-ledger")
        with self.assertRaises((OSError, ValueError)):
            self.adopt()

    def test_original_without_first_seen_is_preserved_with_the_occurrence_time(self):
        # A declared original can lack first_seen_at; the preserve receipt then needs a valid time instead of NULL.
        _, receipt = legacy_export(self.export, uid=50, body="A different synthetic body.\n")
        sha = receipt["original_eml"]["sha256"]
        self.declare(sha, receipt["original_eml"]["bytes"], "in_scope", str(self.root / "intake" / "blobs" / sha), first_seen=None)
        config = self.config()
        report = self.adopt(apply=True, config_path=config)
        self.assertEqual((report["adopted_messages"], report["failures"]), (4, {}))
        created = self.count("SELECT r.created_at_tz FROM receipts r JOIN stage_state s ON s.receipt_sha256=r.sha256 "
                             "WHERE s.stage='preserve' AND s.status='done' AND s.original_sha256='" + sha + "'")
        self.assertEqual(created, self.count("SELECT acquired_at FROM occurrences WHERE original_sha256='" + sha + "'"))
        self.assertIsNone(self.count("SELECT first_seen_at FROM originals WHERE sha256='" + sha + "'"))
        before = self.tree()
        self.assertEqual(self.adopt(apply=True, config_path=config)["already_adopted"], 4)
        self.assertEqual(self.tree(), before)

    def test_refused_attachment_rolls_the_whole_message_back(self):
        from campaign_tool.records.ledger import store
        from campaign_tool.records.runner.canonical_mail import CanonicalMailBackend
        from campaign_tool.records.runner.contracts import Folder
        attachment, ledger = self.receipts[0]["attachments"][0], self.root / "ledger.sqlite"
        self.declare(attachment["sha256"], attachment["bytes"], "unresolved")
        backend = CanonicalMailBackend(self.export, self.root / "intake", ledger)
        backend.start_run(mail_adoption._identity(None))

        def dump():
            with store.ledger(ledger, readonly=True) as con:
                return list(con.iterdump())
        before = dump()
        path = next(p for p in (self.export / "receipts").iterdir() if json.loads(p.read_bytes())["uid"] == 41)
        with self.assertRaisesRegex(ValueError, "^canonical_original_binding_conflict$"):
            backend.preserve(path, "fixture-account", Folder("Records", 900), 41)
        self.assertEqual(dump(), before)


class ReadRegularTests(unittest.TestCase):
    """The one reader of owner-only input files, also used by legacy_adoption."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name).resolve()
        self.file = self.dir / "file"

    def test_limit_is_inclusive_and_sparse_file_is_bounded(self):
        write_private(self.file, b"y" * 1024)
        self.assertEqual(mail_adoption.read_regular(self.file, 1024), b"y" * 1024)
        with self.assertRaises(ValueError):
            mail_adoption.read_regular(self.file, 1023)
        os.truncate(self.file, 10 ** 9)
        with self.assertRaises(ValueError):
            mail_adoption.read_regular(self.file, 1024)

    def test_file_changed_or_replaced_during_the_read_is_refused(self):
        real = os.stat
        for change in (lambda: write_private(self.file, b"longer than before"),
                       lambda: os.replace(self.dir / "other", self.file)):
            write_private(self.file, b"one")
            write_private(self.dir / "other", b"two")
            self.assertEqual(mail_adoption.read_regular(self.file, 100), b"one")

            def stat(*args, **kwargs):
                change()
                return real(*args, **kwargs)
            with patch.object(mail_adoption.os, "stat", stat), self.assertRaises(ValueError):
                mail_adoption.read_regular(self.file, 100)

    def test_odd_paths_raise_only_oserror_or_valueerror(self):
        # None of these names a readable regular file, so each must be refused; a normal return would be bytes for a bad path.
        for p in ("/", "", str(self.dir) + "/missing/x", str(self.dir) + "/\x00bad", str(self.dir) + "/\ud800", "/" + "a/" * 5000 + "f"):
            with self.subTest(p=p[:30]):
                with self.assertRaises((OSError, ValueError)):
                    mail_adoption.read_regular(p, 10)
        write_private(self.file, b"x")
        with self.assertRaises(ValueError):
            mail_adoption.read_regular(self.dir / "missing" / ".." / "file", 10)

    def test_file_of_another_user_or_open_to_others_is_refused(self):
        write_private(self.file, b"x")
        with patch.object(mail_adoption.os, "getuid", return_value=os.getuid() + 1), self.assertRaises(ValueError):
            mail_adoption.read_regular(self.file, 10)
        for mode in (0o640, 0o604, 0o620):
            self.file.chmod(mode)
            with self.subTest(mode=oct(mode)), self.assertRaises(ValueError):
                mail_adoption.read_regular(self.file, 10)


if __name__ == "__main__":
    unittest.main()
