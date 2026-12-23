"""AGE-6674: planted faults against records backup-daily, backup-verify --into, backup-restore and the import of an old set."""
import contextlib
import fcntl
import hashlib
import io
import json
import multiprocessing
import os
import random
import shlex
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from campaign_tool.records import console_page_health, daily_backup as daily, records_backup
from campaign_tool.records.recovery import backup_v2
from tests.records.private_fixture import private_fixture_parent
from tools import import_backup_v2

ROOT = Path(__file__).resolve().parents[2]
FORK = multiprocessing.get_context("fork")
sha = lambda data: hashlib.sha256(data).hexdigest()  # noqa: E731
STEPS = ("open", "os.rename", "os.mkdir", "os.chmod", "os.remove", "os.rmdir", "sqlite3.connect")
WATCH = []  # functions called with (event, args) for each step of STEPS; an audit hook cannot be taken away again


def _hook(event, args):
    if WATCH and event in STEPS:
        for function in WATCH:
            function(event, args)


sys.addaudithook(_hook)


def seed(project, mode="WAL"):
    """The three databases with the columns the backup reads, and a table to write in."""
    for rel in daily.REFS:
        (project / rel).parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with closing(sqlite3.connect(project / rel, isolation_level=None)) as con:
            con.execute("PRAGMA journal_mode=" + mode)
            con.executescript("BEGIN; CREATE TABLE originals(sha256, storage_path); CREATE TABLE occurrences(evidence);"
                              "CREATE TABLE preservations(path, sha); CREATE TABLE portal_versions(sha256); CREATE TABLE units(derived_path);"
                              "CREATE TABLE original_resolutions(original_sha256, policy_sha256, payload_json); CREATE TABLE t(n INTEGER, pad);"
                              "INSERT INTO t VALUES(1, 'x'); COMMIT")


def writer(project, mode, what, pipe):
    """A writer in its own process that stands still in one state, or commits until it is killed."""
    con = sqlite3.connect(project / daily.LEDGER, isolation_level=None)
    con.execute("PRAGMA cache_size=5")
    con.execute("PRAGMA wal_autocheckpoint=0")
    con.execute("SELECT count(*) FROM t").fetchone()
    if what == "committed":
        con.execute("INSERT INTO t VALUES(2, 'y')")
    elif what in ("inside", "dead"):
        con.execute("BEGIN IMMEDIATE")
        con.executemany("INSERT INTO t VALUES(?, ?)", ((n, "z" * 900) for n in range(3000)))
    pipe.send("ready")
    while what == "busy":
        con.execute("BEGIN IMMEDIATE")
        con.executemany("INSERT INTO t VALUES(?, ?)", ((n, "b" * 900) for n in range(random.randint(1, 300))))
        con.execute("COMMIT")
    time.sleep(600)


def deliver(project, pipe):
    """The live order of a portal delivery: the file, the ledger row, then the mark "delivered". It never waits for a lock."""
    ledger, portal = (sqlite3.connect(project / rel, isolation_level=None, timeout=0) for rel in (daily.LEDGER, daily.PORTAL))
    count = locked = 0
    while not pipe.poll():
        data = os.urandom(300)
        for folder in ("processing-v1/intake/blobs", "portal-queue-v1/objects"):
            (project / folder / sha(data)).write_bytes(data)
        for con, sql, value in ((ledger, "INSERT INTO originals VALUES(?, ?)", (sha(data), str(project / "processing-v1/intake/blobs" / sha(data)))),
                                (portal, "INSERT INTO portal_versions VALUES(?)", (sha(data),))):
            try:
                con.execute(sql, value)
            except sqlite3.OperationalError:
                locked += 1
        count += 1
        time.sleep(0.04 if count % 15 else 3.5)  # a quiet moment: two looks a second apart, no file younger than a second
    pipe.send(locked)


# Stands in for docker: keeps what it was asked, then runs the inner command. Every path of the container that the command
# names is put in its place: a bind mount becomes its source, a tmpfs a new folder under BASE/inside.
STAND_IN = """#!%(python)s -B
import json, os, re, shutil, subprocess, sys
base, inside = %(base)r, %(base)r + "/inside"
bare, pairs, rest = [], [], sys.argv[2:]
while rest[0].startswith("-"):
    name = rest.pop(0)
    if name in ("--rm", "-i", "--init", "--read-only"):
        bare.append(name)
    else:
        pairs.append((name, rest.pop(0)))
image, dash_c, inner, hashes = rest
with open(base + "/asked", "w") as out:
    json.dump({"bare": bare, "pairs": pairs, "image": image, "inner": inner}, out)
shutil.rmtree(inside, ignore_errors=True)
place = {}
for name, value in pairs:
    if name == "--mount":
        parts = dict(part.split("=") for part in value.split(",") if "=" in part)
        place[parts["dst"]] = parts["src"]
    elif name == "--tmpfs" and value != "/tmp":
        path = value.split(":")[0]
        place[path] = inside + path
        os.makedirs(place[path])
names = "|".join(re.escape(path) for path in sorted(place, key=len, reverse=True))
there = lambda text: re.sub(names, lambda found: place[found[0]], text)
inner, hashes = there(inner).replace("-C /;", "-C %%s;" %% inside), there(hashes)
stream, harm = sys.stdin.buffer.read(), open(base + "/harm").read()
end = stream.rindex(b"decision\\n") + 9 if harm else 0
if harm == "cut":
    stream = stream[:end - 900]
elif harm == "zeros":
    stream = stream[:end - 900] + bytes(900) + stream[end:]
sys.exit(subprocess.run(["/bin/sh", dash_c, inner, hashes], cwd=inside, input=stream).returncode)
"""


class DailyBackup(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="daily-backup-", dir=private_fixture_parent())
        self.addCleanup(tmp.cleanup)
        self.addCleanup(os.umask, os.umask(0o077))
        self.base = Path(os.path.realpath(tmp.name))
        self.project, self.into, self.log = self.base / "project", self.base / "backup", self.base / "backup-alerts" / daily.DIGESTS
        seed(self.project)
        self.blobs = self.project / "processing-v1/intake/blobs"
        self.original = self.put("processing-v1/intake/blobs", b"an original")
        self.row("INSERT INTO originals VALUES(?, ?)", self.original.name, str(self.original))
        self.write("approvals/queue.jsonl", b"{}\n")
        # Most faults need no clock: no waiting between the looks, and a file is settled as soon as it is written.
        for where, name, value in ((daily, "PAUSE", 0), (daily, "FRESH", 0), (daily.os, "sync", lambda: None)):
            patch = mock.patch.object(where, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def write(self, rel, data, mode=0o600):
        path = self.project / rel
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        path.write_bytes(data)
        path.chmod(mode)
        return path

    def put(self, folder, data):
        return self.write(folder + "/" + sha(data), data)

    def row(self, sql, *values, rel=daily.LEDGER):
        with closing(sqlite3.connect(self.project / rel)) as con, con:
            con.execute(sql, values)

    def call(self, main, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = main([str(arg) for arg in args])
        line = json.loads(out.getvalue())
        self.assertEqual(code == 0, line["code"].endswith(("_OK", "_IMPORTED")), line)
        return line

    def run_daily(self, *extra, floor=1):
        row = self.call(daily.daily_main, "--project", self.project, "--into", self.into, "--floor", floor, *extra)
        self.assertFalse((self.into / "stage").exists())
        self.body = json.loads((self.into / "sets" / row["set"]).read_bytes()) if "set" in row else None
        return row

    def restore(self, row, to, *, into=None, floor=1):
        return self.call(daily.restore_main, "--into", into or self.into, "--set", row["set"], "--digests", self.log, "--to", to, "--floor", floor)["code"]

    def verify(self, row):
        return self.call(records_backup.verify_main, "--into", self.into, "--set", row["set"], "--digests", self.log)["code"]

    def objects(self):
        return {path.name for path in (self.into / "objects").iterdir()}

    def rows(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def start(self, target, *args):
        here, there = FORK.Pipe()
        child = FORK.Process(target=target, args=(*args, there), daemon=True)
        child.start()
        self.addCleanup(child.join)
        self.addCleanup(child.kill)
        return child, here

    # --- databases beside a writer ---------------------------------------------------------------------------------------

    def test_a_writer_in_any_state_leaves_the_last_commit_in_the_set_and_the_project_untouched(self):
        def state(project):
            return {str(p): (i.st_ino, i.st_mode, i.st_size, i.st_mtime_ns, i.st_ctime_ns, p.is_file() and sha(p.read_bytes()))
                    for p in [project, *project.rglob("*")] for i in [p.lstat()]}

        for mode in ("WAL", "DELETE"):
            for what in ("idle", "committed", "inside", "dead"):
                for sealed in (False, True):
                    with self.subTest(mode=mode, writer=what, read_only=sealed):
                        self.project = project = self.base / ("%s-%s-%d" % (mode, what, sealed))
                        self.into, self.log = project.with_name(project.name + "-b"), project.with_name(project.name + "-b-alerts") / daily.DIGESTS
                        seed(project, mode)
                        child, pipe = self.start(writer, project, mode, what)
                        self.assertEqual(pipe.recv(), "ready")
                        if what == "dead":
                            child.kill()
                            child.join()
                        beside = {p.name[len("ledger.sqlite"):] for p in (project / "processing-v1").glob("ledger.sqlite-*")}
                        self.assertEqual(bool(beside), mode == "WAL" or what in ("inside", "dead"))
                        paths = sorted(project.rglob("*"), reverse=True)
                        if sealed:
                            for path in paths:
                                path.chmod(0o500 if path.is_dir() else 0o400)
                        before, seen = state(project), []
                        WATCH.append(lambda event, args: seen.append((event, args)) if str(project) + "/" in str(args[0]) else None)
                        try:
                            row = self.run_daily()
                        finally:
                            WATCH.clear()
                        self.assertEqual(state(project), before)
                        for path in paths:
                            path.chmod(0o700 if path.is_dir() else 0o600)
                        self.assertEqual(row["code"], "BACKUP_OK", self.body["gaps"])
                        self.assertTrue(seen)
                        self.assertEqual({event for event, _ in seen}, {"open"})
                        self.assertFalse([a for _, a in seen if (a[2] or 0) & (os.O_WRONLY | os.O_RDWR | os.O_CREAT)])
                        self.assertFalse([key for key in self.body["files"] if key.endswith(("-wal", "-journal", "-shm"))])
                        self.assertEqual({"processing-v1/ledger.sqlite" + side for side in beside}, {key for key in self.body["skipped"] if "/ledger.sqlite" in key})
                        self.assertEqual(self.count(self.into / "objects" / self.body["files"][daily.LEDGER][0]), 2 if what == "committed" else 1)
                        child.kill()

    def count(self, path):
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as con:
            self.assertEqual(con.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
            return con.execute("SELECT count(*) FROM t").fetchone()[0]

    def test_a_writer_killed_while_it_commits_gives_what_sqlite_itself_recovers(self):
        logs = 0
        for mode in ("WAL", "DELETE"):
            for turn in range(6):
                self.project = self.base / ("%s-%d" % (mode, turn))
                seed(self.project, mode)
                child, pipe = self.start(writer, self.project, mode, "busy")
                pipe.recv()
                time.sleep(random.uniform(0.01, 0.2))
                child.kill()
                child.join()
                logs += any(p.stat().st_size for p in (self.project / "processing-v1").glob("ledger.sqlite-[wj]*"))
                self.assertEqual(self.run_daily()["code"], "BACKUP_OK", self.body["gaps"])
                held = self.count(self.into / "objects" / self.body["files"][daily.LEDGER][0])
                with closing(sqlite3.connect(self.project / daily.LEDGER)) as con:
                    self.assertEqual(held, con.execute("SELECT count(*) FROM t").fetchone()[0])
        self.assertGreaterEqual(logs, 6)

    def test_a_delivery_during_the_backup_is_whole_or_absent_and_never_locked_out(self):
        delivered = self.project / "portal-queue-v1/objects"
        delivered.mkdir()
        with closing(sqlite3.connect(self.project / daily.PORTAL)) as con:
            con.execute("PRAGMA journal_mode=DELETE")
        child, pipe = self.start(deliver, self.project)
        with mock.patch.object(daily, "PAUSE", 1), mock.patch.object(daily, "FRESH", 10**9):
            for _ in range(2):
                before = len(os.listdir(delivered))
                while len(os.listdir(delivered)) == before:  # the backup starts inside a burst, on a fast machine too
                    self.assertTrue(child.is_alive())
                    time.sleep(0.01)
                self.assertEqual(self.run_daily()["code"], "BACKUP_OK", self.body and self.body["gaps"])
                named = []
                for rel, table in ((daily.LEDGER, "originals"), (daily.PORTAL, "portal_versions")):
                    path = self.into / "objects" / self.body["files"][rel][0]
                    with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as con:
                        named.append({r[0] for r in con.execute("SELECT sha256 FROM " + table)})
                self.assertEqual(named[1] - named[0], set())
        pipe.send("stop")
        self.assertEqual(pipe.recv(), 0)

    def test_a_rewrite_in_the_same_second_is_seen_where_times_are_whole_seconds(self):
        """The 1 s rule. With FRESH = 0 the same case stores the old bytes, so this test can fail."""
        real_lstat, real_copy, target = os.lstat, daily.Store.copy, self.write("approvals/decisions-applied.jsonl", b"old")
        whole = lambda ns: zero[0] + (ns - zero[0]) // 10**9 * 10**9  # noqa: E731 - the seconds are counted from the first write

        def coarse(path, **more):
            s = real_lstat(path, **more)
            return s if not str(path).startswith(str(self.project)) else mock.Mock(
                st_mode=s.st_mode, st_ino=s.st_ino, st_size=s.st_size, st_mtime_ns=whole(s.st_mtime_ns), st_ctime_ns=whole(s.st_ctime_ns))

        def copy_then_rewrite(store, src, dst):
            got = real_copy(store, src, dst)
            if src == target and left:
                left.pop()
                target.write_bytes(b"new")
                rewritten.append(real_lstat(target).st_ctime_ns)
            return got

        for fresh, expected in ((0, b"old"), (10**9, b"new")):
            for _ in range(20):
                target.write_bytes(b"old")
                left, rewritten, zero = [1], [], [real_lstat(target).st_ctime_ns]
                with mock.patch.object(daily.os, "lstat", coarse), mock.patch.object(daily, "FRESH", fresh), \
                        mock.patch.object(daily.Store, "copy", copy_then_rewrite), mock.patch.object(daily, "PAUSE", 0.05):
                    self.run_daily()
                if whole(rewritten[0]) == zero[0]:
                    break  # else a slow machine: the rewrite fell into the next second, which proves nothing
            self.assertEqual(whole(rewritten[0]), zero[0])
            self.assertEqual((self.into / "objects" / self.body["files"]["approvals/decisions-applied.jsonl"][0]).read_bytes(), expected)

    def test_a_project_that_is_never_quiet_ends_red(self):
        real = daily.time.sleep
        with mock.patch.object(daily, "WAIT", 0.3), mock.patch.object(daily, "PAUSE", 0.01), \
                mock.patch.object(daily.time, "sleep", lambda s: (self.write("approvals/queue.jsonl", os.urandom(4)), real(s))):
            self.assertEqual(self.run_daily()["code"], "BACKUP_FAILED:project_never_quiet")
        self.assertEqual(list((self.into / "sets").iterdir()), [])

    def test_a_folder_that_goes_away_under_two_looks_is_not_missed(self):
        """OCR makes a folder and renames it into place. Renamed right after its parent was listed, twice in a row, two looks
        are equal and both lack it, unless such a look does not count."""
        ocr = self.project / "processing-v1/ocr"
        self.write("processing-v1/ocr/p0/current.json", b"page")
        real, moves = os.scandir, [("p0", "p1"), ("p1", "p2")]

        def scandir(path):
            if moves and str(path) == str(ocr / moves[0][0]):
                old, new = moves.pop(0)
                os.rename(ocr / old, ocr / new)
            return real(path)

        with mock.patch.object(daily.os, "scandir", scandir):
            self.assertEqual(self.run_daily()["code"], "BACKUP_OK")
        self.assertEqual(moves, [])
        self.assertIn("processing-v1/ocr/p2/current.json", self.body["files"])

    # --- what a row may name ---------------------------------------------------------------------------------------------

    def test_rows_with_a_wrong_hash_a_dotted_path_or_a_link_are_gaps_and_store_nothing(self):
        off = self.base / "off"
        for name in ("good.pdf", "wrong.pdf", "real/linked.pdf"):
            (off / name).parent.mkdir(exist_ok=True)
            (off / name).write_bytes(name.encode())
        os.symlink(off / "real", off / "link")
        self.write("approvals/tokens/t", b"token")
        good = str(off / "good.pdf")
        cases = {str(off / "no-hash.pdf"): "hash_unknown", str(off / "wrong.pdf"): "changed", str(off / "link/linked.pdf"): "path_unsafe", "../off/good.pdf": "path_unsafe",
                 str(self.project) + "/../off/good.pdf": "path_unsafe", str(off / "none.pdf"): "missing", "nul\0byte": "path_unsafe",
                 str(self.project / "approvals/tokens/t"): "credential_named", str(self.project / "approvals/queue.jsonl"): "changed"}
        self.row("INSERT INTO originals VALUES(?, ?)", sha(b"good.pdf"), good)
        self.row("INSERT INTO originals VALUES(NULL, ?)", str(self.original))  # nothing to compare, and the file is in the set
        for path in cases:
            self.row("INSERT INTO originals VALUES(?, ?)", None if "no-hash" in path else sha(b"real/linked.pdf" if "link/" in path else b"token" if "tokens" in path else b"other"), path)
        self.assertEqual(self.run_daily()["code"], "BACKUP_GAPS")
        self.assertEqual(self.body["gaps"], {path.removeprefix(str(self.project) + "/"): code for path, code in cases.items()})
        self.assertIn(good, self.body["files"])
        self.assertFalse(self.objects() & {sha(b"wrong.pdf"), sha(b"real/linked.pdf"), sha(b"token")})
        self.assertIn("approvals/queue.jsonl", self.body["files"])  # the file itself is in the set, as it is

    def test_the_three_resolution_schemas_close_and_a_missing_file_is_a_gap(self):
        intake, needed = "processing-v1/intake/", []
        for schema, receipts, policy in (("original_resolution_v1", "local-capture-receipts", True),
                                         ("original_resolution_document_drop_v1", "document-receipts", False), ("original_resolution_portal_v1", None, False),
                                         ("a_schema_of_tomorrow", "verification-receipts", True)):
            blob, rules = self.put(intake + "blobs", schema.encode()), b"policy " + schema.encode()
            if receipts:
                receipt = self.put(intake + receipts, b"receipt " + schema.encode())
                self.row("INSERT INTO occurrences VALUES(?)", json.dumps({"verification_receipt_path": str(receipt), "receipt_sha256": receipt.name}))
                needed.append(receipt)
            if policy:
                needed.append(self.put(intake + "resolution-policies", rules))
            self.row("INSERT INTO original_resolutions VALUES(?, ?, ?)", blob.name, sha(rules), json.dumps({"schema": schema, "storage_path": str(blob)}))
        unit = self.put("processing-v1/artifacts/evidence", b"unit")
        for value in (str(unit), "ledger-unit-capture:1"):
            self.row("INSERT INTO units VALUES(?)", value)
        self.assertEqual(self.run_daily()["code"], "BACKUP_OK", self.body["gaps"])
        for path in (*needed, unit, self.original):
            path.rename(self.base / "held")
            fresh, self.into = self.into, self.base / ("fresh-" + path.name[:8])
            self.assertEqual((self.run_daily()["code"], self.body["gaps"]), ("BACKUP_GAPS", {str(path.relative_to(self.project)): "missing"}))
            self.into = fresh  # the store that has the object already still puts it into the set
            self.assertEqual(self.run_daily()["code"], "BACKUP_GAPS")
            self.assertEqual(self.body["files"][str(path.relative_to(self.project))][0], path.name)
            (self.base / "held").rename(path)

    def test_a_damaged_database_is_a_gap_and_the_rest_is_kept(self):
        ledger = self.project / daily.LEDGER
        with closing(sqlite3.connect(ledger)) as con, con:
            con.executemany("INSERT INTO t VALUES(?, ?)", ((n, "p" * 500) for n in range(400)))
        raw = ledger.read_bytes()
        for data, code in ((b"", "table_missing"), (raw[:8192] + b"\xff" * 65536 + raw[73728:], "database_damaged"), (b"hello" * 999, "database_damaged"),
                           (None, "missing")):
            ledger.write_bytes(data) if data is not None else ledger.unlink()
            self.assertEqual((self.run_daily()["code"], self.body["gaps"]), ("BACKUP_GAPS", {daily.LEDGER: code}))
            self.assertIn(daily.INTAKE, self.body["files"])
            self.assertEqual(daily.LEDGER in self.body["files"], data is not None)
        ledger.write_bytes(b"hello" * 999)
        ledger.with_name("ledger.sqlite-wal").write_bytes(b"its log")
        self.assertEqual((self.run_daily()["code"], self.body["gaps"]), ("BACKUP_GAPS", {daily.LEDGER: "database_damaged"}))
        self.assertIn(daily.LEDGER + "-wal", self.body["files"])

    # --- what is in a set ------------------------------------------------------------------------------------------------

    def test_an_unknown_file_is_copied_and_everything_left_out_is_named(self):
        self.write("brand-new-v1/x1.dat", b"new kind")
        self.write("processing-v1/unknown.db", b"no sqlite name")
        self.write("processing-v1/unknown.db-wal", b"its log")
        self.write("processing-v1/backups/run_1/notes.txt", b"not a prior copy")
        self.write("public-packets.KILL", b"stop")
        self.write("approvals/secrets/a/k", b"private")
        self.write("approvals/x.lock", b"")
        self.write("legacy-1/old.pdf", b"old")
        self.write("legacy.txt", b"a file is never left out by outside.txt")
        self.write("approvals/legacy-1/x", b"only the exact name")
        self.log.parent.mkdir()
        (self.log.parent / daily.OUTSIDE).write_text("legacy-1\nlegacy.txt\n")
        row = self.run_daily()
        self.assertEqual((row["code"], row["gaps"], row["skipped"]), ("BACKUP_OK", 0, {"credential": 1, "lock": 1, "outside": 1}))
        self.assertEqual(self.body["skipped"], {"approvals/secrets/": ["credential", 1], "approvals/x.lock": ["lock", 1], "legacy-1/": ["outside", 1]})
        self.assertLessEqual({"brand-new-v1/x1.dat", "processing-v1/unknown.db", "processing-v1/unknown.db-wal", "processing-v1/backups/run_1/notes.txt",
                              "public-packets.KILL", "legacy.txt", "approvals/legacy-1/x"}, set(self.body["files"]))
        self.assertNotIn(sha(b"private"), self.objects())
        self.write("another-kind/y.dat", b"y")
        self.write("brand-new-v1/x2.dat", b"same kind")
        row = self.run_daily()
        self.assertEqual((row["new_kinds"], self.body["new_kinds"]), (1, ["another-kind/y.dat"]))

    def test_the_credential_rule_is_the_old_one(self):
        for name in (".runtime", ".env", ".env.local", "credentials", "secrets", "signing_key", "signing-key", "password", "passwords", "token", "TOKENS",
                     "a.key", "a.PEM", ".environment", "secret", "credential", "tokens.txt", "keys", "a.key.txt", "my-token", "pem"):
            for rel in (name, "a/" + name, name + "/b", "a/" + name + "/b"):
                self.assertEqual(bool(daily.CREDENTIAL.search(rel)), backup_v2._credential(Path(rel)), rel)

    def test_a_database_given_with_also_is_refused(self):
        """Nothing looks for its log, so the set would say OK without the last commits."""
        side = self.base / "side.sqlite"
        with closing(sqlite3.connect(side)) as con:
            con.execute("PRAGMA journal_mode=WAL")
            con.execute("CREATE TABLE only_in_the_log(x)")
            self.assertEqual(self.run_daily("--also", side)["code"], "BACKUP_FAILED:also_database")
        self.assertFalse(self.into.exists())

    @unittest.skipIf(os.geteuid() == 0, "root reads every file")
    def test_a_link_out_of_the_project_an_unreadable_file_and_an_unreadable_folder_are_gaps(self):
        os.symlink(self.base, self.project / "way-out")
        os.symlink(self.project / "approvals/queue.jsonl", self.base / "way-in")
        for name, target in (("link", "approvals/queue.jsonl"), ("folder-link", self.project / "approvals"), ("to-nothing", "approvals/gone")):
            os.symlink(target, self.project / name)
        os.mkfifo(self.project / "pipe")
        locked = [self.write("locked/x", b"x").parent, self.write("closed.jsonl", b"never an empty copy"), self.write(daily.PORTAL + "-wal", b"w")]
        for path in locked:
            path.chmod(0)
        try:
            row = self.run_daily("--also", self.base / "nowhere.jsonl", "--also", self.project, "--also", self.base / "way-in")
        finally:
            for path in locked:
                path.chmod(0o700)
        self.assertEqual((row["code"], row["gaps"]), ("BACKUP_GAPS", 8))
        self.assertEqual(self.body["gaps"], {"way-out": "not_a_file", "pipe": "not_a_file", "locked/": "unreadable", "closed.jsonl": "unreadable",
                                             daily.PORTAL + "-wal": "unreadable", str(self.base / "nowhere.jsonl"): "missing", str(self.project): "not_a_file",
                                             str(self.base / "way-in"): "not_a_file"})
        self.assertEqual(self.body["skipped"], {name: ["link", 1] for name in ("link", "folder-link", "to-nothing")})  # named, and nothing is lost
        self.assertFalse({"closed.jsonl", daily.PORTAL + "-wal"} & set(self.body["files"]))
        self.assertIn(daily.LEDGER, self.body["files"])

    def test_a_place_outside_the_project_that_is_out_of_sight_is_no_gap_while_the_set_has_its_bytes(self):
        """The daily unit mounts the project only. Rows of old imports name files elsewhere, which an imported set brought along."""
        off, seen, new = self.base / "old-home/a.pdf", self.base / "in-sight/c.pdf", self.base / "new"
        for path in (off, seen):
            path.parent.mkdir()
            path.write_bytes(b"from elsewhere")
            self.row("INSERT INTO originals VALUES(?, ?)", sha(b"from elsewhere"), str(path))
        self.assertEqual(self.run_daily()["code"], "BACKUP_OK")
        off.parent.rename(self.base / "out-of-sight")
        row = self.run_daily()
        self.assertEqual((row["code"], self.body["files"][str(off)][0], self.restore(row, new)), ("BACKUP_OK", sha(b"from elsewhere"), "RESTORE_OK"))
        self.assertEqual(Path(str(new / "outside") + str(off)).read_bytes(), b"from elsewhere")
        # Still a gap: a file there that no set has, one lost in a folder that is in sight, and a folder that the project itself has lost.
        self.row("INSERT INTO originals VALUES(?, ?)", sha(b"never seen"), str(off.with_name("b.pdf")))
        seen.unlink()
        self.blobs.rename(self.base / "lost")
        self.assertEqual(self.run_daily()["code"], "BACKUP_GAPS")
        self.assertEqual(self.body["gaps"], {str(off.with_name("b.pdf")): "missing", str(seen): "missing", str(self.original.relative_to(self.project)): "missing"})

    def test_a_changed_original_keeps_the_right_bytes_of_an_earlier_day(self):
        self.assertEqual(self.run_daily()["code"], "BACKUP_OK")
        other = self.blobs / sha(b"never stored")
        self.original.write_bytes(b"rotten")
        other.write_bytes(b"damaged before its first backup")
        self.assertEqual(self.run_daily()["code"], "BACKUP_GAPS")
        self.assertEqual(self.body["gaps"], {str(p.relative_to(self.project)): "changed" for p in (self.original, other)})
        self.assertEqual(self.body["files"][str(self.original.relative_to(self.project))][0], self.original.name)
        self.assertEqual(self.body["files"][str(other.relative_to(self.project))][0], sha(b"damaged before its first backup"))
        self.assertNotIn(sha(b"rotten"), self.objects())

    def test_equal_bytes_are_stored_once_and_private(self):
        first = self.run_daily()
        self.write("approvals/copy.jsonl", b"{}\n")
        second = self.run_daily()
        self.assertGreater(first["new_bytes"], 0)
        self.assertEqual((second["new_bytes"], second["files"]), (0, first["files"] + 1))
        for path in [self.into, *self.into.rglob("*"), self.log.parent, *self.log.parent.rglob("*")]:
            self.assertEqual(path.stat().st_mode & 0o777, 0o700 if path.is_dir() else 0o600 if path == self.log else 0o400, path.name)

    # --- the store, the list and the log ---------------------------------------------------------------------------------

    def test_a_rotten_object_and_a_rewritten_list_are_found(self):
        row = self.run_daily()
        self.assertEqual(self.verify(row), "VERIFY_OK")
        victim = self.into / "objects" / self.original.name
        victim.chmod(0o600)
        victim.write_bytes(b"an 0riginal")
        code = "object_damaged:" + self.original.name[:12]
        self.assertEqual(self.verify(row), "VERIFY_FAILED:" + code)
        self.assertEqual(self.restore(row, self.base / "new"), "RESTORE_FAILED:" + code)
        self.assertEqual(self.run_daily()["code"], "BACKUP_FAILED:" + code)
        self.assertEqual(self.verify(row), "VERIFY_FAILED:" + code)
        victim.rename(self.base / "rotten")  # section 10, step 6: the next run stores it again
        self.assertEqual(self.verify(row), "VERIFY_FAILED:" + code)
        good = self.run_daily()
        self.assertEqual((good["code"], self.verify(row)), ("BACKUP_OK", "VERIFY_OK"))
        listed = self.into / "sets" / good["set"]
        listed.chmod(0o600)
        listed.write_bytes(listed.read_bytes().replace(b'"gaps":{}', b'"gaps": {}'))
        self.assertEqual(self.verify(good), "VERIFY_FAILED:list_changed")
        listed.write_bytes(b"{")
        self.assertEqual(self.run_daily()["code"], "BACKUP_OK")  # an old list that is damaged does not stop today's set
        self.assertFalse((self.base / "new").exists())

    def test_verify_refuses_a_list_that_lacks_what_a_database_names(self):
        self.run_daily()
        files = dict(self.body["files"])
        files.pop(str(self.original.relative_to(self.project)))
        for name, body, code in (("a", {**self.body, "files": files}, "reference_not_in_set"),
                                 ("b", {**self.body, "files": {**self.body["files"], "x.sqlite": self.body["files"]["approvals/queue.jsonl"]}}, "database_damaged"),
                                 ("c", {**self.body, "files": {**self.body["files"], "../../evil": self.body["files"]["approvals/queue.jsonl"]}}, "path_unsafe"),
                                 ("d", {**self.body, "files": {**self.body["files"], "//evil": self.body["files"]["approvals/queue.jsonl"]}}, "path_unsafe")):
            raw = json.dumps(body).encode()
            (self.into / "sets" / name).write_bytes(raw)
            with self.log.open("a") as log:
                log.write(json.dumps({"set": name, "manifest_sha256": sha(raw)}) + "\n")
            self.assertEqual(self.verify({"set": name}), "VERIFY_FAILED:" + code)
            self.assertEqual(self.restore({"set": name}, self.base / "new"), "RESTORE_FAILED:" + code)
        self.assertFalse((self.base / "new").exists())
        self.assertEqual(self.verify({"set": "unknown"}), "VERIFY_FAILED:digest_not_trusted")
        self.log.rename(self.base / "gone")
        self.assertEqual(self.verify({"set": "a"}), "VERIFY_FAILED:digests_missing")

    def test_a_run_killed_at_any_step_leaves_no_half_set(self):
        """The child dies right before step N of all the opens, renames, folders, modes and removals it makes. Objects that no
        list names may stay behind; they are whole."""
        older, step, killed, checked = self.run_daily(), 0, 0, set()
        blob = self.original
        while True:
            step += 1
            self.write("approvals/queue.jsonl", b"%d\n" % step)
            if blob != self.original:
                blob.unlink()  # the same amount of work in every turn
            blob = self.put("processing-v1/intake/blobs", b"blob %d" % step)
            self.row("UPDATE t SET n = ?", step)
            code = self.killed_at(step, self.run_daily)
            for listed in set((self.into / "sets").iterdir()) - checked:
                daily.verify(self.into, listed.name, sha(listed.read_bytes()))
                checked.add(listed)
            self.assertEqual(self.verify(older), "VERIFY_OK")
            row = self.run_daily()
            self.assertEqual((row["code"], self.body["files"]["approvals/queue.jsonl"][0]), ("BACKUP_OK", sha(b"%d\n" % step)), step)
            self.assertEqual(self.objects(), {sha(path.read_bytes()) for path in (self.into / "objects").iterdir()}, step)
            if code == 0:
                break
            self.assertEqual(code, 9)
            killed += 1
        self.assertGreater(killed, 30)

    def killed_at(self, step, run):
        sys.stdout.flush()
        pid = os.fork()
        if not pid:
            left = [step]

            def die(event, args):
                left[0] -= 1
                if not left[0]:
                    os._exit(9)
            try:
                WATCH.append(die)
                run()
            finally:
                os._exit(0)
        return os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1])

    def test_an_import_killed_at_any_step_is_made_whole_by_the_next_one(self):
        with closing(sqlite3.connect(self.project / daily.LEDGER)) as con:
            con.execute("PRAGMA journal_mode=DELETE")
        files = {daily.LEDGER: (self.project / daily.LEDGER).read_bytes(), str(self.original.relative_to(self.project)): b"an original"}
        step, code = 0, 9
        while code == 9:
            step += 1
            self.into = self.base / ("import-%d" % step)
            self.log = self.base / ("import-%d-alerts" % step) / daily.DIGESTS
            old = self.old_set("set-20261209T061000123456Z", ("legacy-1",), files)
            bring = lambda: self.call(import_backup_v2.main, "--into", self.into, "--set", old, "--floor", 1)  # noqa: E731
            code = self.killed_at(step, bring)
            listed = self.into / "sets" / (old.name + ".json")
            if listed.exists():
                daily.verify(self.into, listed.name, sha(listed.read_bytes()))
            row = bring()
            self.assertEqual((row["code"], row["gaps"], self.verify(row)), ("BACKUP_IMPORTED", 0, "VERIFY_OK"), step)
            self.assertEqual((self.log.parent / daily.OUTSIDE).read_text(), "legacy-1\n")
        self.assertEqual(code, 0)
        self.assertGreater(step, 30)

    def test_a_refused_write_ends_in_a_code_and_an_empty_stage(self):
        older = self.run_daily()
        real_open, real_rename = open, os.rename

        def full(path, mode="r", *args, **more):
            if "w" in mode and "/stage/" in str(path):
                raise OSError(28, "No space left on device", str(path))
            return real_open(path, mode, *args, **more)

        self.write("approvals/queue.jsonl", b"more\n")
        for patch in (mock.patch("builtins.open", full), mock.patch.object(daily.os, "rename", mock.Mock(side_effect=OSError(28, "full", "/p"))),
                      mock.patch.object(daily.os, "sync", mock.Mock(side_effect=OSError(28, "full", "/p")))):
            with patch:
                self.assertEqual(self.run_daily()["code"], "BACKUP_FAILED:ENOSPC")
            self.assertEqual([p.name for p in (self.into / "sets").iterdir()], [older["set"]])
            self.assertEqual(self.verify(older), "VERIFY_OK")
        self.assertIs(os.rename, real_rename)
        self.assertEqual(self.run_daily()["code"], "BACKUP_OK")

    def test_a_read_error_of_one_file_is_a_gap_and_not_the_end(self):
        real, bad = os.read, os.stat(self.project / "approvals/queue.jsonl").st_ino
        with mock.patch.object(daily.os, "read", lambda fd, size: real(fd, size) if os.fstat(fd).st_ino != bad else self.fail_read()):
            self.assertEqual((self.run_daily()["code"], self.body["gaps"]), ("BACKUP_GAPS", {"approvals/queue.jsonl": "unreadable"}))

    def fail_read(self):
        raise OSError(5, "Input/output error")

    def test_a_project_larger_than_the_free_space_is_refused_before_the_first_byte(self):
        older = self.run_daily()
        self.write("approvals/big.jsonl", b"b" * 300000)
        self.put("processing-v1/intake/blobs", b"c" * 300000)
        disk, copies = os.statvfs(self.into), []
        free = disk.f_bavail * disk.f_frsize
        with mock.patch.object(daily.os, "statvfs", lambda _: mock.Mock(f_bavail=free, f_frsize=1)), \
                mock.patch.object(daily.Store, "copy", lambda *args: copies.append(args)):
            for need in (500000, 0):  # room for one of the two files only, then room for none
                self.assertEqual(self.run_daily(floor=free - need)["code"], "BACKUP_FAILED:disk_low")
                self.assertEqual(self.restore(older, self.base / "new", floor=free), "RESTORE_FAILED:disk_low")
        self.assertEqual((copies, (self.base / "new").exists()), ([], False))
        self.assertEqual((self.verify(older), self.run_daily()["code"]), ("VERIFY_OK", "BACKUP_OK"))

    def test_a_second_run_at_once_writes_no_row_and_leaves_the_stage_alone(self):
        self.run_daily()
        (self.into / "stage").mkdir()
        with self.log.open("a") as log:
            fcntl.flock(log, fcntl.LOCK_EX)
            row = self.call(daily.daily_main, "--project", self.project, "--into", self.into, "--floor", 1)
        self.assertEqual((row["code"], sorted(row), len(self.rows())), ("BACKUP_FAILED:already_running", ["at", "code"], 1))
        self.assertTrue((self.into / "stage").exists())

    def test_the_row_after_a_cut_row_stands_on_its_own_line(self):
        first = self.run_daily()
        with self.log.open("a") as log:
            log.write('{"code": "BACKUP_O')
        second = self.run_daily()
        lines = self.log.read_text().splitlines()
        self.assertEqual((json.loads(lines[0]), lines[1], json.loads(lines[2])), (first, '{"code": "BACKUP_O', second))
        self.assertEqual((self.verify(first), self.verify(second)), ("VERIFY_OK", "VERIFY_OK"))

    def test_a_backup_folder_in_the_project_is_refused_and_nothing_is_made(self):
        before = sorted(self.project.rglob("*"))
        for into in (self.project / "sets", self.project, self.base):
            row = self.call(daily.daily_main, "--project", self.project, "--into", into, "--floor", 1)
            self.assertEqual(row["code"], "BACKUP_FAILED:folders_overlap")
        self.assertEqual(sorted(self.project.rglob("*")), before)
        os.symlink(self.project, self.base / "alias")
        self.assertEqual(self.call(daily.daily_main, "--project", self.base / "alias", "--into", self.into, "--floor", 1)["code"], "BACKUP_FAILED:path_unsafe")

    def test_restore_gives_modes_and_off_project_files_back_and_never_overwrites(self):
        decisions, new = self.base / "console/decisions.jsonl", self.base / "new"
        decisions.parent.mkdir()
        decisions.write_bytes(b"d1\n")
        self.original.chmod(0o400)
        row = self.run_daily("--also", decisions)
        self.assertEqual((row["code"], len(self.rows())), ("BACKUP_OK", 1))
        self.assertEqual(self.restore(row, new), "RESTORE_OK")
        self.assertEqual(Path(str(new / "outside") + str(decisions)).read_bytes(), b"d1\n")
        again = new / "project" / self.original.relative_to(self.project)
        self.assertEqual((again.read_bytes(), again.stat().st_mode & 0o777, new.stat().st_mode & 0o777), (b"an original", 0o400, 0o700))
        self.assertEqual(self.restore(row, new), "RESTORE_FAILED:destination_exists")
        for to in (self.project / "new", self.into / "new"):
            self.assertEqual(self.restore(row, to), "RESTORE_FAILED:folders_overlap")

    def test_a_restored_file_is_read_again_and_a_short_row_is_a_failure(self):
        row, real_digest, real_open = self.run_daily(), daily.digest, open

        def bad_disk(path, out=None):
            got = real_digest(path, out)
            if out is not None:
                out.seek(0)
                out.write(b"!")
            return got

        with mock.patch.object(daily, "digest", bad_disk):
            self.assertEqual(self.restore(row, self.base / "new"), "RESTORE_FAILED:restore_damaged")

        class Short(io.FileIO):
            def write(self, data):
                return super().write(data[:9])

        with mock.patch("builtins.open", lambda path, *args, **more: Short(path, "a+") if str(path) == str(self.log) else real_open(path, *args, **more)):
            line = self.call(daily.daily_main, "--project", self.project, "--into", self.into, "--floor", 1)
        self.assertEqual(line["code"], "BACKUP_FAILED:log_ENOSPC")
        self.assertEqual((self.verify(row), self.verify(self.run_daily())), ("VERIFY_OK", "VERIFY_OK"))

    # --- the rendered unit -----------------------------------------------------------------------------------------------

    def test_the_rendered_line_hands_over_both_decision_files_or_says_gaps(self):
        """The unit's own lines up to Health, with a stand-in for docker that keeps the arguments and runs the inner command in place."""
        from tests import test_records_runtime as runtime

        kit = runtime.RendererTests("setUp")
        kit.setUp()
        self.addCleanup(kit.doCleanups)
        analysis, decisions, docker = self.base / "analysis", self.base / "decisions", self.base / "docker"
        reviews, journal = analysis / ".analysis/finding-reviews.jsonl", decisions / "decisions.jsonl"
        for path, data in ((reviews, b"review\n" * 3000), (journal, b"decision\n" * 3000)):
            path.parent.mkdir(parents=True)
            path.write_bytes(data)
            path.chmod(0o600)
        self.into.mkdir()
        self.log.parent.mkdir()
        (self.base / "runtime/backup").mkdir(parents=True)
        docker.write_text(STAND_IN % {"python": sys.executable, "base": str(self.base)})
        docker.chmod(0o700)
        kit.do_render(out=self.base / "units", values={
            **kit.backup_values, "DOCKER": str(docker), "ENGINE_DIR": str(ROOT), "RUNTIME_DIR": str(self.base / "runtime"), "RECORDS_ROOT": str(self.project / "processing-v1"),
            "CONTAINER_PROJECT_DIR": str(self.project), "CONTAINER_PYTHON": sys.executable, "ANALYSIS_ROOT": str(analysis),
            "DECISIONS_DIR": str(decisions), "BACKUP_HOST_DIR": str(self.into), "MIN_FREE_BYTES": "67108864", "BACKUP_ROOTS": "/srv/r1:/c/r1"})
        unit = (self.base / "units/records-backup-check.service").read_text().replace("\\\n", " ")
        lines = [next(line for line in unit.splitlines() if line.startswith(key)).removeprefix(key)
                 for key in ("ExecStartPre=-", "ExecStart=", "ExecStopPost=-", "StandardOutput=append:")]
        seen = Path(lines.pop())  # the rows for Health, in the folder of the unit's own user
        self.assertNotRegex("".join(lines).replace("$$", ""), "[$%]")  # systemd would put something else in their place

        def state():
            return {str(p): (i.st_mode, i.st_size, i.st_mtime_ns, i.st_ctime_ns, p.is_file() and sha(p.read_bytes()))
                    for top in (self.project, analysis, decisions, self.base / "units") for p in [top, *top.rglob("*")] for i in [p.lstat()]}

        def start():
            """One run in the order of systemd, which gives its word for the end to the last line."""
            before, line, after = ([word.replace("$$", "$") for word in shlex.split(line)] for line in lines)
            subprocess.run(before, check=True, timeout=120)
            self.assertEqual((seen.parent / daily.LAST_RUN).read_text(), "began\n")
            with seen.open("a") as out:
                done = subprocess.run(line, cwd="/", stdout=out, stderr=subprocess.DEVNULL, timeout=120)
            subprocess.run(after, check=True, timeout=120, env={**os.environ, "SERVICE_RESULT": "exit-code" if done.returncode else "success"})
            return done

        def health():
            return console_page_health._backup(str(seen.parent), datetime.now(timezone.utc))[0]["reason_code"]

        def run(harm=""):
            (self.base / "harm").write_text(harm)
            before = state()
            done = start()
            self.assertEqual(state(), before)
            row = json.loads(seen.read_text().splitlines()[-1])
            self.assertEqual(row, self.rows()[-1])
            self.assertEqual(done.returncode, int(row["code"] != "BACKUP_OK"))
            self.assertEqual(health(), row["code"].lower())
            self.body = json.loads((self.into / "sets" / row["set"]).read_bytes())
            self.assertIn(str(self.original.relative_to(self.project)), self.body["files"])
            return row["code"], {Path(key).name: code for key, code in self.body["gaps"].items()}

        def arrived(path):  # inside: the stand-in's root before the file's own path
            return self.body["files"].get(str(self.base / "inside") + str(path))

        self.assertEqual(run(), ("BACKUP_OK", {}))
        for path in (reviews, journal):
            self.assertEqual(arrived(path), [sha(path.read_bytes()), path.stat().st_size, 0o600])
        handed = self.base / "inside/campaign_tool/records/daily_backup.py"
        self.assertEqual(handed.read_bytes(), Path(daily.__file__).read_bytes())
        asked = json.loads((self.base / "asked").read_text())
        self.assertEqual(asked["bare"], ["--rm", "-i", "--init", "--read-only"])
        self.assertEqual(asked["image"], runtime.FAKE_IMAGE)
        bind = lambda src, dst, more="": ["--mount", "type=bind,src=%s,dst=%s%s" % (src, dst, more)]  # noqa: E731
        self.assertEqual(asked["pairs"], [
            ["--network", "none"], ["--tmpfs", "/tmp"], ["--cap-drop", "ALL"], ["--security-opt", "no-new-privileges"], ["--user", "records"],
            ["--workdir", "/"], ["--entrypoint", "/bin/sh"], ["--tmpfs", "/campaign_tool:mode=1777"],
            ["--tmpfs", "%s:mode=1777" % reviews.parent], ["--tmpfs", "%s:mode=1777" % decisions],  # and nothing of the unit's own user is mounted:
            bind(self.project, self.project, ",readonly"), bind("/srv/r1", "/c/r1", ",readonly"),
            bind(self.into, "/c/backups"), bind(self.log.parent, "/c/backups-alerts")])
        self.assertIn("--floor 134217728", asked["inner"])  # twice MIN_FREE_BYTES
        # Not whole: the stream ends inside the second file, or a read error on the host left zeros where its end was.
        for harm in ("cut", "zeros"):
            self.assertEqual(run(harm), ("BACKUP_GAPS", {reviews.name: "missing", journal.name: "missing"}), harm)
        for gone, kept in ((journal, reviews), (reviews, journal)):
            away = gone.rename(self.base / "away")
            self.assertEqual(run(), ("BACKUP_GAPS", {gone.name: "missing"}))
            self.assertEqual(arrived(kept)[0], sha(kept.read_bytes()))
            away.rename(gone)
        # A backup by hand, past the unit, has the log and ends well after the unit's run failed (third RETURN of #2673).
        for name, reason in (("the log is locked", "backup_failed"), ("docker does not start", "backup_run_failed")):
            self.assertEqual(run(), ("BACKUP_OK", {}))
            rows = self.rows()
            with self.subTest(name), open(self.log, "ab") as by_hand:
                fcntl.flock(by_hand, fcntl.LOCK_EX)
                if name == "docker does not start":
                    docker.unlink()
                self.assertNotEqual(start().returncode, 0)
                self.assertEqual(self.rows(), rows)
                by_hand.write(json.dumps({**rows[0], "at": datetime.now(timezone.utc).isoformat()}).encode() + b"\n")
            self.assertEqual((self.rows()[-1]["code"], health()), ("BACKUP_OK", reason), name)

    # --- nothing private is printed --------------------------------------------------------------------------------------

    def test_no_name_path_or_text_is_printed_or_logged(self):
        """Planted values, through the real command line, good and bad runs; they may stand only in the private list."""
        self.project = self.project.rename(self.base / "SENTINEL-project")
        self.write("SENTINEL-folder/SENTINEL-name.jsonl", b"SENTINEL text")
        self.write("SENTINEL-folder/secrets/SENTINEL-key", b"SENTINEL key")
        os.symlink("/SENTINEL-target", self.project / "SENTINEL-link")
        self.row("INSERT INTO originals VALUES(?, ?)", "SENTINEL-hash", "/SENTINEL-off/SENTINEL.pdf")
        self.row("INSERT INTO occurrences VALUES(?)", "SENTINEL {not json", rel=daily.INTAKE)
        said, base = [], self.base / "SENTINEL-backup"

        def command(name, *args):
            done = subprocess.run([sys.executable, "-B", "-m", "campaign_tool.records", name, *map(str, args)], cwd=ROOT, capture_output=True, text=True, timeout=120)
            said.append(done.stdout + done.stderr)
            self.assertEqual((done.stderr, len(done.stdout.splitlines())), ("", 1))
            return json.loads(done.stdout)

        daily_args = ("--project", self.project, "--into", base, "--floor", 1)
        row = command("backup-daily", *daily_args)
        self.assertEqual(row["code"], "BACKUP_GAPS")
        self.assertIn("SENTINEL", (base / "sets" / row["set"]).read_text())
        digests = ("--digests", self.base / "SENTINEL-backup-alerts" / daily.DIGESTS)
        self.assertEqual(command("backup-verify", "--into", base, "--set", row["set"], *digests)["code"], "VERIFY_GAPS")
        self.assertEqual(command("backup-restore", "--into", base, "--set", row["set"], *digests, "--to", self.base / "SENTINEL-new", "--floor", 1)["code"], "RESTORE_GAPS")
        self.assertEqual(command("backup-restore", "--into", base, "--set", row["set"], *digests, "--to", self.base / "SENTINEL-no/x", "--floor", 1)["code"], "RESTORE_FAILED:ENOENT")
        self.assertEqual(command("backup-verify", "--into", base, "--set", "SENTINEL", *digests)["code"], "VERIFY_FAILED:digest_not_trusted")
        self.assertEqual(command("backup-daily", *daily_args, "--also", "SENTINEL/relative")["code"], "BACKUP_FAILED:path_unsafe")
        self.assertEqual(command("backup-daily", "--project", self.base / "SENTINEL-none", *daily_args[2:])["code"], "BACKUP_FAILED:ENOENT")
        (base / "objects").rename(self.base / "SENTINEL-away")
        (base / "objects").write_bytes(b"")
        self.assertEqual(command("backup-daily", *daily_args)["code"], "BACKUP_FAILED:EEXIST")
        self.assertNotIn("SENTINEL", "".join(said) + (self.base / "SENTINEL-backup-alerts" / daily.DIGESTS).read_text())
        for value in (str(self.base), "originals", "not json", "Traceback"):
            self.assertNotIn(value, "".join(said))

    # --- the import of an old set ----------------------------------------------------------------------------------------

    def old_set(self, name, legacy, files):
        folder = self.into / name
        (folder / "payload").mkdir(parents=True)
        rows = []
        for index, (rel, data) in enumerate(files.items()):
            (folder / "payload" / ("f%04d" % index)).write_bytes(data)
            rows.append({"path": "payload/f%04d" % index, "source": str(self.project / rel), "sha256": sha(data), "bytes": len(data)})
        raw = json.dumps({"roots": [str(self.project)], "files": rows, "excluded": [
            {"source": str(self.project / rel), "reason": "out_of_scope_legacy"} for rel in legacy]
            + [{"source": str(self.project / "run.lock"), "reason": "process_state"}]}).encode()
        (folder / "manifest.json").write_bytes(raw)
        with (self.into / daily.DIGESTS).open("a") as log:
            log.write(json.dumps({"set": str(folder), "manifest_sha256": sha(raw)}) + "\n")
        return folder

    def test_old_sets_come_over_and_outside_txt_is_written_once(self):
        with closing(sqlite3.connect(self.project / daily.LEDGER)) as con:
            con.execute("PRAGMA journal_mode=DELETE")
        files = {daily.LEDGER: (self.project / daily.LEDGER).read_bytes(), "approvals/queue.jsonl": b"old queue\n",
                 str(self.original.relative_to(self.project)): b"an original"}
        self.write("ocr-review-v1/reviews.jsonl", b"r\n")
        self.write("analysis-packets-imported.jsonl", b"a\n")
        self.write("legacy-1/x", b"x")
        self.write("mail-history/m", b"m")
        newest = self.old_set("set-20261209T061000123456Z", ("ocr-review-v1", "analysis-packets-imported.jsonl", "legacy-1", "mail-history"), files)
        older = self.old_set("set-20261201T061000123456Z", ("legacy-2",), {**files, "approvals/queue.jsonl": b"older queue\n"})
        bring = lambda old, floor=1: self.call(import_backup_v2.main, "--into", self.into, "--set", old, "--floor", floor)  # noqa: E731
        kept = {str(p): p.read_bytes() for old in (newest, older) for p in old.rglob("*") if p.is_file()}
        self.assertEqual(bring(newest, 1 << 60)["code"], "BACKUP_FAILED:disk_low")
        self.assertEqual((self.objects(), (self.log.parent / daily.OUTSIDE).exists()), (set(), False))
        first = bring(newest)
        self.assertEqual((first["code"], first["set"], first["gaps"]), ("BACKUP_IMPORTED", newest.name + ".json", 0))
        self.assertEqual((self.log.parent / daily.OUTSIDE).read_text(), "legacy-1\n")
        self.assertEqual((bring(older)["code"], (self.log.parent / daily.OUTSIDE).read_text()), ("BACKUP_IMPORTED", "legacy-1\n"))
        self.assertEqual(bring(newest)["code"], "BACKUP_IMPORTED")  # again, as after a run that died before its row
        self.assertEqual([row["code"] for row in self.rows()], ["BACKUP_FAILED:disk_low"] + ["BACKUP_IMPORTED"] * 3)
        self.assertEqual(self.run_daily()["code"], "BACKUP_OK")
        self.assertLessEqual({"ocr-review-v1/reviews.jsonl", "analysis-packets-imported.jsonl", "mail-history/m"}, set(self.body["files"]))
        self.assertEqual(self.body["skipped"]["legacy-1/"], ["outside", 1])
        self.assertEqual(self.restore(first, self.base / "new"), "RESTORE_OK")
        self.assertEqual({rel: (self.base / "new/project" / rel).read_bytes() for rel in files}, files)
        self.assertEqual({str(p): p.read_bytes() for old in (newest, older) for p in old.rglob("*") if p.is_file()}, kept)

    def test_an_old_set_that_changed_or_has_no_row_is_not_brought_over(self):
        raw = (self.project / daily.LEDGER).read_bytes()
        bring = lambda old: self.call(import_backup_v2.main, "--into", self.into, "--set", old, "--floor", 1)["code"]  # noqa: E731
        good = self.old_set("set-20261209T061000123456Z", (), {daily.LEDGER: raw})
        (good / "payload/f0000").write_bytes(raw[:-1] + b"!")
        self.assertEqual(bring(good), "BACKUP_FAILED:object_damaged:" + sha(raw)[:12])
        self.assertFalse((self.log.parent / daily.OUTSIDE).exists())
        (good / "payload/f0000").write_bytes(raw)
        row = self.call(import_backup_v2.main, "--into", self.into, "--set", good, "--floor", 1)
        self.assertEqual((row["code"], row["gaps"]), ("BACKUP_GAPS", 1))  # its ledger names an original it never held
        self.assertEqual(self.verify(row), "VERIFY_GAPS")
        self.assertEqual(bring(self.old_set("set-20261208T061000123456Z", (), {daily.LEDGER: b"no database"})), "BACKUP_GAPS")
        (good / "manifest.json").write_bytes(b"{}")
        self.assertEqual(bring(good), "BACKUP_FAILED:list_changed")
        good.rename(self.into / "set-20261210T061000123456Z")
        self.assertEqual(bring(self.into / "set-20261210T061000123456Z"), "BACKUP_FAILED:digest_not_trusted")

    def test_an_old_set_inside_its_project_is_refused_before_anything_is_written(self):
        self.into = self.project / "backup"
        old = self.old_set("set-20261209T061000123456Z", (), {"approvals/queue.jsonl": b"{}\n"})
        self.write("backup/stage/not-ours", b"x")
        tree = lambda: {str(p): p.is_file() and p.read_bytes() for p in self.project.rglob("*")}  # noqa: E731
        before = tree()
        row = self.call(import_backup_v2.main, "--into", self.into, "--set", old, "--floor", 1)
        self.assertEqual((row["code"], tree()), ("BACKUP_FAILED:folders_overlap", before))

    def test_a_damaged_old_list_or_log_ends_in_a_code_and_writes_nothing(self):
        old = self.old_set("set-20261209T061000123456Z", (), {})
        tree = lambda: {str(p): p.is_file() and p.read_bytes() for p in self.base.rglob("*")}  # noqa: E731
        lists = ((b"{", "JSONDecodeError"), (b"{}", "KeyError"), (b'{"roots": ["\\u0000"]}', "ValueError"), (b'{"roots": [null]}', "TypeError"))
        for raw, code in (*lists, (None, "AttributeError")):  # None: a line of the log that is JSON, but no row
            with self.subTest(code), (self.into / daily.DIGESTS).open("a") as log:
                log.write("null\n" if raw is None else json.dumps({"set": str(old), "manifest_sha256": sha(raw)}) + "\n")
                log.flush()
                if raw is not None:
                    (old / "manifest.json").write_bytes(raw)
                before = tree()
                row = self.call(import_backup_v2.main, "--into", self.into, "--set", old, "--floor", 1)
                self.assertEqual((row, tree()), ({"code": "BACKUP_FAILED:" + code}, before))


if __name__ == "__main__":
    unittest.main()
