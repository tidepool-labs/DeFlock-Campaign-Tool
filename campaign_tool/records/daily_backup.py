"""records backup-daily, backup-verify --into, backup-restore: a verified backup that needs no hand (docs/RECORDS-DAILY-BACKUP.md).

``backup-daily`` stops nothing. Files named by the hash of their content are stored once, in DIR/objects. All other files
are copied, then looked at again until two looks are equal: then the copies belong to one moment, what a power cut would
have left. SQLite opens the copies only. DIR/sets/set-<utc>.json is the private list of one set, DIR-alerts/ holds the
digest log (one row of codes and counts per run) and outside.txt, the legacy folders left out on purpose. Every file is in
the set, or is named in the list by the rule that left it out, or is a gap. No code here deletes a set, writes into the
project, or prints a path.
"""
import argparse
import errno
import fcntl
import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
import time
from collections import Counter
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

SCHEMA, DIGESTS, OUTSIDE, LAST_RUN = "records-backup-v3", "backup-digests.jsonl", "outside.txt", "last-run"
WAIT, PAUSE = 1800, 1  # seconds: the longest wait for a quiet moment, and the time between two looks
FRESH = 10**9  # ns: a change time younger than this may still hide a later write (file systems with whole-second times)
LEDGER, INTAKE, PORTAL = ("processing-v1/ledger.sqlite", "processing-v1/intake/intake.sqlite",
                          "portal-queue-v1/portal.sqlite")
# Files named by the SHA-256 of their own bytes; they never change after they appear.
NAMED = re.compile(r"(?:processing-v1/(?:intake/(?:blobs|verification-receipts|local-capture-receipts|document-receipts"
                   r"|resolution-policies)|artifacts/evidence)|portal-queue-v1/objects)/([0-9a-f]{64})"
                   r"|processing-v1/captured-inputs/([0-9a-f]{64})\.sqlite")
CREDENTIAL = re.compile(r"(?is)(?:^|/)(?:\.runtime|\.env(?:\.[^/]*)?|credentials|secrets|signing[_-]key|passwords?|tokens?"
                        r"|[^/]*\.(?:key|pem))(?:/|\Z)")
# The other files a set leaves out; a folder is matched with its slash. outside.txt can name folders only.
SKIP = (("shm", re.compile(r".*\.sqlite-shm")), ("lock", re.compile(r"(?:.*/)?[^/]*\.lock")),
        ("prior_backup", re.compile(r"processing-v1/backups/[^/]+/(?:(?:ledger|intake)\.sqlite(?:-wal|-journal)?|manifest\.json)")),
        ("rebuildable", re.compile(r"run-outputs/|run-report\.json|processing-v1/extract/extract-[^/]+/"
                                   r"|processing-v1/runs/(?!mail-seen-[^/]+\.json$).+")))
# Every (path, sha256) a row depends on, by table; the tables marked True must exist. The policy of a portal or
# document-drop resolution is a constant, every other schema (also one not known here) has it as a file.
REFS = {LEDGER: (
    ("originals", True, "SELECT storage_path, sha256 FROM originals WHERE storage_path IS NOT NULL"),
    ("occurrences", True, "SELECT json_extract(evidence,'$.verification_receipt_path'), json_extract(evidence,'$.receipt_sha256')"
     " FROM occurrences WHERE json_extract(evidence,'$.verification_receipt_path') IS NOT NULL"),
    ("original_resolutions", False, "SELECT json_extract(payload_json,'$.storage_path'), original_sha256 FROM original_resolutions"),
    ("original_resolutions", False, "SELECT replace(json_extract(payload_json,'$.storage_path'), 'blobs/' || original_sha256,"
     " 'resolution-policies/' || policy_sha256), policy_sha256 FROM original_resolutions WHERE json_extract(payload_json,'$.schema')"
     " NOT IN ('original_resolution_portal_v1','original_resolution_document_drop_v1')"),
    ("extraction_adapter_imports", False, "SELECT json_extract(a.value,'$.path'), json_extract(a.value,'$.sha256')"
     " FROM extraction_adapter_imports, json_each(manifest_json,'$.artifacts') a"),
    ("units", False, "SELECT derived_path, substr(derived_path, -64) FROM units WHERE derived_path LIKE '/%'")),
        INTAKE: (("preservations", True, "SELECT path, sha FROM preservations"),),
        PORTAL: (("portal_versions", True, "SELECT 'portal-queue-v1/objects/' || sha256, sha256 FROM portal_versions"),)}


class BackupError(Exception):
    """Carries a fixed code only, never a path or a value."""


class Unreadable(BackupError):
    """The source could not be read, code ``missing`` or ``unreadable``; a failed write stays an OSError."""


def _reading(call, *args, what=""):
    try:
        return call(*args)
    except OSError as error:
        raise Unreadable(what + ("missing" if error.errno in (errno.ENOENT, errno.ENOTDIR) else "unreadable")) from None


def digest(path, out=None):
    """(sha256, bytes) of one plain file, read once; ``out`` gets the same bytes."""
    h, size, fd = hashlib.sha256(), 0, _reading(os.open, path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        while block := _reading(os.read, fd, 1 << 20):
            h.update(block)
            size += len(block)
            if out is not None:
                out.write(block)
    finally:
        os.close(fd)
    return h.hexdigest(), size


def room(folder, need, floor):
    disk = os.statvfs(folder)
    if disk.f_bavail * disk.f_frsize < floor + need:
        raise BackupError("disk_low")


def apart(folder, *others):
    """``folder`` and each other folder: neither lies in the other."""
    for other in others:
        one, two = Path(os.path.realpath(folder)), Path(os.path.realpath(other))
        if one in (two, *two.parents) or two in one.parents:
            raise BackupError("folders_overlap")


def place(root, key):
    """Where a list key lives under a stage or a restored folder; a key that would leave it is refused."""
    if os.path.normpath(key) != key or key.startswith(("../", "//")) or key in ("..", "."):
        raise BackupError("path_unsafe")
    return root / ("outside" + key if key.startswith("/") else "project/" + key)


def is_database(key):
    return key.endswith(".sqlite") and not NAMED.fullmatch(key)


def kinds(files):
    return {re.sub(r"[0-9a-f]{8,}|\d+", "*", key) for key in files}


class Store:
    """DIR/objects/<sha256>: complete or absent. DIR/stage: this run's copies, emptied before and after every run."""

    def __init__(self, into, floor):
        self.into, self.floor, self.written = into, floor, 0
        self.objects, self.sets, self.stage = into / "objects", into / "sets", into / "stage"
        self.sealed = self.stage / "sealed"
        if self.stage.exists():
            shutil.rmtree(self.stage)
        for folder in (into, self.objects, self.sets, self.stage, self.sealed):
            folder.mkdir(mode=0o700, exist_ok=True)

    def path(self, sha):
        done = self.objects / sha
        return done if done.exists() else self.sealed / sha

    def copy(self, src, dst):
        """Plain copy into the stage; a source that cannot be read leaves no file there, never an empty or half one."""
        room(self.into, _size(src), self.floor)
        dst.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            with open(dst, "wb") as out:
                return digest(src, out)
        except Unreadable:
            dst.unlink()
            raise

    def seal(self, staged):
        sha, size = digest(staged)
        if self.path(sha).exists():
            staged.unlink()
        else:
            os.chmod(staged, 0o400)
            os.rename(staged, self.sealed / sha)
            self.written += size
        return sha, size

    def commit(self, name, **body):
        """One sync for everything new, then the objects get their names, then the list gets its own: no list, no set."""
        raw = json.dumps({"schema": SCHEMA, **body}, sort_keys=True, separators=(",", ":")).encode()
        staged, final = self.stage / "list", self.sets / name
        if final.exists() and final.read_bytes() != raw:
            raise BackupError("set_exists")
        staged.write_bytes(raw)
        os.chmod(staged, 0o400)
        os.sync()
        for new in list(self.sealed.iterdir()):
            os.rename(new, self.objects / new.name)
        _sync_folder(self.objects)
        os.rename(staged, final)
        _sync_folder(self.sets)
        return hashlib.sha256(raw).hexdigest()


def _sync_folder(folder):
    fd = os.open(folder, os.O_RDONLY)
    os.fsync(fd)
    os.close(fd)


def _size(path):
    try:
        return os.lstat(path).st_size
    except OSError:
        return 0


def look(project, also, outside):
    """One pass over names and metadata: ({named: sha}, {changing: identity}, {skipped: rule}, {key: gap code}).

    identity = (look time while the file is fresh else 0, inode, bytes, mtime, ctime, mode). The look time differs in every
    look, so a fresh file, or a file or folder that went away under this look, equals nothing and forces another look."""
    named, changing, skipped, gaps, stack, now = {}, {}, {}, {}, [""], time.time_ns()
    gone = (now, 0, 0, 0, 0, 0)

    def note(key, listed=True):
        try:
            s = os.lstat(project / key)
        except FileNotFoundError:
            (changing if listed else gaps)[key] = gone if listed else "missing"
        except OSError:
            gaps[key] = "unreadable"
        else:
            if stat.S_ISREG(s.st_mode):
                changing[key] = (now if now - s.st_ctime_ns < FRESH else 0, s.st_ino, s.st_size, s.st_mtime_ns,
                                 s.st_ctime_ns, stat.S_IMODE(s.st_mode))
            elif listed and stat.S_ISLNK(s.st_mode) and Path(os.path.realpath(project / key)).is_relative_to(project):
                skipped[key] = "link"  # no bytes of its own; what it leads to is judged under its own name
            else:
                gaps[key] = "not_a_file"

    while stack:
        base = stack.pop()
        try:
            with os.scandir(project / base) as found:
                entries = list(found)
        except OSError as error:
            if not base:
                raise
            if error.errno in (errno.ENOENT, errno.ENOTDIR):
                changing[base] = gone
            else:
                gaps[base] = "unreadable"
            continue
        for entry in entries:
            rel, folder = base + entry.name, entry.is_dir(follow_symlinks=False)
            key = rel + "/" * folder
            rule = ("credential" if CREDENTIAL.search(rel) else "outside" if folder and rel in outside
                    else next((name for name, pattern in SKIP if pattern.fullmatch(key)), None))
            if rule:
                skipped[key] = rule
            elif folder:
                stack.append(key)
            elif (m := NAMED.fullmatch(rel)) and entry.is_file(follow_symlinks=False):
                named[rel] = m[1] or m[2]
            else:
                note(rel)
    for key in also:
        note(key, listed=False)
    return named, changing, skipped, gaps


def references(key, path):
    """The (path, sha256) pairs of a copied database, after SQLite's own checks. Never given a project file."""
    try:
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as con:
            if con.execute("PRAGMA integrity_check").fetchall() != [("ok",)] or con.execute("PRAGMA foreign_key_check").fetchone():
                raise BackupError("database_damaged")
            tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if any(must and table not in tables for table, must, _ in REFS.get(key, ())):
                raise BackupError("table_missing")
            return [r for table, _, sql in REFS.get(key, ()) if table in tables for r in con.execute(sql)]
    except sqlite3.Error:
        raise BackupError("database_damaged") from None


def unmet(project, files, gaps, where):
    """Each (key, sha256) that a database of the set names, that ``files`` does not hold and that is no gap yet. A database
    that cannot answer becomes a gap."""
    for db in [key for key in files if is_database(key) and key not in gaps]:
        try:
            rows = references(db, where(files[db][0]))
        except BackupError as error:
            gaps[db] = str(error)
            continue
        for path, sha in rows:
            key = str(path).removeprefix(str(project) + "/")
            if key not in gaps and (key not in files or sha and files[key][0] != sha):
                yield key, str(sha)


def fold(store, key, changing, gaps):
    """Replay or roll back the log beside a copied database, as after a power cut. Returns the log files that need no place
    of their own: empty ones, and those that are inside the database now. SQLite works on a second copy, because it may
    delete the log of a database it cannot read; then both stay as they were copied."""
    logs = {side: place(store.stage, side) for side in (key + "-wal", key + "-journal") if side in changing}
    empty, there = {side for side in logs if not changing[side][2]}, {side for side, path in logs.items() if path.exists()}
    main, trial = place(store.stage, key), place(store.stage / "fold", key)
    if not there - empty or not main.exists():
        return empty
    for side in ("", *(side.removeprefix(key) for side in there)):
        store.copy(Path(str(main) + side), Path(str(trial) + side))
    try:
        with closing(sqlite3.connect(trial)) as con:
            con.execute("PRAGMA journal_mode=DELETE").fetchall()
            con.execute("SELECT count(*) FROM sqlite_master").fetchall()
    except sqlite3.Error:
        gaps[key] = "database_damaged"
        return empty
    os.replace(trial, main)
    return empty | there


def take(project, store, also, outside):
    """Copy one moment of the project into the store and write its list. Returns (set name, sha256 of the list)."""
    before, deadline = None, time.monotonic() + WAIT
    while True:
        named, changing, skipped, gaps = look(project, also, outside)
        if changing == before:
            break  # two equal looks: every staged copy is what the project held between them
        if before is None:
            room(store.into, sum(seen[2] for seen in changing.values())
                 + sum(_size(project / key) for key, sha in named.items() if not store.path(sha).exists()), store.floor)
        if time.monotonic() > deadline:
            raise BackupError("project_never_quiet")
        for key, seen in changing.items():
            if seen[1] and (before or {}).get(key) != seen:
                try:
                    store.copy(project / key, place(store.stage, key))
                except Unreadable as error:
                    if str(error) == "missing":
                        changing[key] = None  # equals nothing: look again
        before = changing
        time.sleep(PAUSE)
    at = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    files, folded = {}, set()
    for key in filter(is_database, changing):
        folded |= fold(store, key, changing, gaps)
    skipped.update(dict.fromkeys(folded, "log_in_database"))
    for key in changing.keys() - folded:
        staged = place(store.stage, key)
        if staged.exists():
            files[key] = (*store.seal(staged), changing[key][5])
        else:
            gaps[key] = "unreadable"

    def add(key, sha, as_it_is=False):  # a file whose hash is known: from the project, else from an earlier set
        path, staged, stored, got = project / key, store.stage / "one", store.path(sha).exists(), None
        try:
            got = (digest(path) if stored else store.copy(path, staged))[0]
        except Unreadable as error:
            if not stored or not key.startswith("/") or os.path.exists(path.parent):  # else its folder is out of sight here, and the set has the bytes
                gaps[key] = str(error)
        if got and got != sha:
            gaps[key] = "changed"
        if got and not stored and (got == sha or as_it_is):
            sha = store.seal(staged)[0]  # as_it_is: wrong bytes under a hash name are kept too when the right ones are nowhere
        if store.path(sha).exists():
            files[key] = (sha, _size(store.path(sha)), stat.S_IMODE(os.lstat(path).st_mode) if got else 0o400)

    for key, sha in named.items():
        add(key, sha, as_it_is=True)
    for db in REFS:
        if db not in files and (db != PORTAL or (project / PORTAL).parent.exists()):
            gaps.setdefault(db, "missing")
    for key, sha in unmet(project, files, gaps, store.path):
        path = str(project / key)
        if "\0" in key or os.path.normpath(key) != key or key.startswith("//") or os.path.realpath(path) != path:
            gaps[key] = "path_unsafe"
        elif CREDENTIAL.search(key):
            gaps[key] = "credential_named"
        elif key in files:
            gaps[key] = "changed"
        elif not re.fullmatch("[0-9a-f]{64}", sha):
            gaps[key] = "hash_unknown"
        else:
            add(key, sha)
    try:
        known = kinds(json.loads(max(store.sets.iterdir()).read_bytes())["files"])
    except (ValueError, KeyError):  # no list yet, or a damaged one: that must not stop today's set
        known = set()
    name = "set-%s.json" % at
    return name, store.commit(name, project=str(project), at=at, outside=sorted(outside), gaps=gaps, files=files,
                              skipped={key: (rule, _count(project, key)) for key, rule in skipped.items()},
                              new_kinds=sorted(kinds(files) - known))


def _count(project, key):
    """Files left out under a skipped key: names only, nothing is opened; a folder that cannot be listed counts as one."""
    errors = []
    return sum(len(names) for _, _, names in os.walk(project / key, onerror=errors.append)) + len(errors) if key.endswith("/") else 1


def verify(into, name, trusted):
    """The list has the trusted digest, every object its hash and size, every database opens and all it names is there."""
    raw = _reading((into / "sets" / name).read_bytes, what="list_")
    if hashlib.sha256(raw).hexdigest() != trusted:
        raise BackupError("list_changed")
    body = json.loads(raw)
    files, gaps = body["files"], dict(body["gaps"])
    for key in files:
        place(into, key)
    for sha, size in {(entry[0], entry[1]) for entry in files.values()}:
        try:
            good = digest(into / "objects" / sha) == (sha, size)
        except Unreadable:
            good = False
        if not good:
            raise BackupError("object_damaged:" + sha[:12])
    if any(True for _ in unmet(body["project"], files, gaps, lambda sha: into / "objects" / sha)):
        raise BackupError("reference_not_in_set")
    if gaps != body["gaps"]:
        raise BackupError("database_damaged")
    return body


def restore(into, name, trusted, to, floor):
    """``to``/project and ``to``/outside from a set that verifies. ``to`` must not exist; nothing is written before that."""
    body = verify(into, name, trusted)
    apart(to, body["project"], into)
    if os.path.lexists(to):
        raise BackupError("destination_exists")
    room(to.parent, sum(entry[1] for entry in body["files"].values()), floor)
    os.mkdir(to, 0o700)
    for key, (sha, size, mode) in body["files"].items():
        target = place(to, key)
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with open(target, "xb") as out:
            digest(into / "objects" / sha, out)
        if digest(target) != (sha, size):
            raise BackupError("restore_damaged")
        os.chmod(target, mode)
    os.sync()
    return body


def code_of(error):
    """All that is said about a failure: a fixed code, an errno name or a class name. The message may hold a path."""
    return str(error) if isinstance(error, BackupError) else errno.errorcode.get(getattr(error, "errno", None), type(error).__name__)


def summary(code, body):
    return {"code": code + ("_GAPS" if body["gaps"] else "_OK"), "files": len(body["files"]), "gaps": len(body["gaps"]),
            "sqlite_snapshots": sum(map(is_database, body["files"]))}


def row_of(store, name, trusted):
    body = verify(store.into, name, trusted)
    return {**summary("BACKUP", body), "set": name, "manifest_sha256": trusted, "new_bytes": store.written,
            "new_kinds": len(body["new_kinds"]), "skipped": Counter(rule for rule, _ in body["skipped"].values())}


def logged(into, work, project=None):
    """One run, one row, good or bad: ``work(DIR-alerts)`` runs under the lock of the digest log, its row is appended and
    printed. Returns the row."""
    os.umask(0o077)
    state = into.with_name(into.name + "-alerts")
    try:
        if project:  # before the first folder is made: nothing is ever written into the project
            apart(project, into, state)
        state.mkdir(mode=0o700, exist_ok=True)
        with open(state / DIGESTS, "a+b", buffering=0) as log:
            try:
                fcntl.flock(log, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:  # no row in the log: the run that holds the lock writes it
                raise BackupError("already_running") from None
            try:
                row = work(state)
            except Exception as error:  # noqa: BLE001 - a run always ends in a row, and no message is printed
                row = {"code": "BACKUP_FAILED:" + code_of(error)}
            shutil.rmtree(into / "stage", ignore_errors=True)
            row["at"] = datetime.now(timezone.utc).isoformat()
            log.seek(max(log.seek(0, os.SEEK_END) - 1, 0))
            cut = log.read(1) not in (b"", b"\n")  # a run that died inside its row: keep this row on a line of its own
            line = b"\n" * cut + json.dumps(row, sort_keys=True).encode() + b"\n"
            if log.write(line) != len(line):
                raise OSError(errno.ENOSPC, "")
            os.fsync(log)
    except (BackupError, OSError) as error:
        row = {"code": "BACKUP_FAILED:" + ("" if isinstance(error, BackupError) else "log_") + code_of(error),
               "at": datetime.now(timezone.utc).isoformat()}
    print(json.dumps(row, sort_keys=True))
    return row


def trusted_digest(digests, name):
    found = None
    for line in _reading(Path(digests).read_bytes, what="digests_").splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue  # the cut row of a run that died
        if row.get("set") == name:
            found = row["manifest_sha256"]
    if not found:
        raise BackupError("digest_not_trusted")
    return found


def _arguments(command, argv, *names, **more):
    parser = argparse.ArgumentParser(prog="records backup-" + command, description=__doc__.split("\n")[0])
    for name in names:
        parser.add_argument("--" + name, required=True, type=int if name == "floor" else str)
    for name, options in more.items():
        parser.add_argument("--" + name, **options)
    args = parser.parse_args(argv)
    args.into = Path(os.path.abspath(args.into))
    return args


def daily_main(argv=None):
    args = _arguments("daily", argv, "project", "into", "floor", also={"action": "append", "default": []})

    def work(state):
        if (os.path.realpath(args.project) != args.project  # rows name files by the project's real path
                or any("/" + os.path.normpath(key).lstrip("/") != key for key in args.also)):
            raise BackupError("path_unsafe")
        if any(map(is_database, args.also)):  # nothing looks for its log: the set would say OK without the last commits
            raise BackupError("also_database")
        listed = state / OUTSIDE
        outside = frozenset(listed.read_text(errors="surrogateescape").split("\n")) - {""} if listed.exists() else frozenset()
        store = Store(args.into, args.floor)
        return row_of(store, *take(Path(args.project), store, args.also, outside))

    return int(logged(args.into, work, args.project)["code"] != "BACKUP_OK")


def _answer(code, work):
    os.umask(0o077)
    try:
        row = summary(code, work())
    except Exception as error:  # noqa: BLE001 - codes only, see code_of
        row = {"code": code + "_FAILED:" + code_of(error)}
    print(json.dumps(row, sort_keys=True))
    return int(row["code"] != code + "_OK")


def verify_main(argv=None):
    args = _arguments("verify", argv, "into", "set", "digests")
    return _answer("VERIFY", lambda: verify(args.into, args.set, trusted_digest(args.digests, args.set)))


def restore_main(argv=None):
    args = _arguments("restore", argv, "into", "set", "digests", "to", "floor")
    return _answer("RESTORE", lambda: restore(args.into, args.set, trusted_digest(args.digests, args.set),
                                              Path(os.path.abspath(args.to)), args.floor))
