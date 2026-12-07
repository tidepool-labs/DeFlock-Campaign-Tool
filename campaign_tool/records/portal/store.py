"""Bounded private SQLite sidecar, independent of the canonical ledger schema."""
import contextlib
import fcntl
import hashlib
import json
import os
import re
import sqlite3
import stat
import time
from pathlib import Path
from .policy import PortalError, hostname, safe_ancestors, url_parts

SCHEMA = """
CREATE TABLE IF NOT EXISTS portal_meta(version INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS portal_items(
 id TEXT PRIMARY KEY, host TEXT NOT NULL, request_id TEXT NOT NULL, item_id TEXT NOT NULL,
 last_url_private TEXT NOT NULL, generation INTEGER NOT NULL DEFAULT 1,
 state TEXT NOT NULL DEFAULT 'pending', reason TEXT, tries INTEGER NOT NULL DEFAULT 0,
 next_attempt REAL NOT NULL DEFAULT 0, current_sha256 TEXT,
 UNIQUE(host,request_id,item_id));
CREATE TABLE IF NOT EXISTS portal_notices(
 item TEXT REFERENCES portal_items(id), source_sha256 TEXT NOT NULL,
 PRIMARY KEY(item,source_sha256));
CREATE TABLE IF NOT EXISTS portal_attempts(
 id INTEGER PRIMARY KEY, item TEXT REFERENCES portal_items(id), generation INTEGER NOT NULL,
 started REAL NOT NULL, finished REAL, result TEXT NOT NULL, evidence_json TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS portal_versions(
 id TEXT PRIMARY KEY, item TEXT REFERENCES portal_items(id), sha256 TEXT NOT NULL,
 byte_count INTEGER NOT NULL, previous_sha256 TEXT, attempt INTEGER REFERENCES portal_attempts(id),
 provenance_json TEXT NOT NULL, ledger_state TEXT NOT NULL DEFAULT 'pending', UNIQUE(item,sha256,previous_sha256,attempt));
CREATE TABLE IF NOT EXISTS portal_notice_links(
 item TEXT NOT NULL REFERENCES portal_items(id), source_sha256 TEXT NOT NULL,
 url_sha256 TEXT NOT NULL, PRIMARY KEY(item,source_sha256,url_sha256));
CREATE TABLE IF NOT EXISTS portal_link_revisions(
 item TEXT NOT NULL REFERENCES portal_items(id), generation INTEGER NOT NULL,
 source_sha256 TEXT NOT NULL, url_sha256 TEXT NOT NULL, previous_url_sha256 TEXT,
 reason TEXT NOT NULL, PRIMARY KEY(item,generation));
CREATE TABLE IF NOT EXISTS portal_delivery_attempts(
 id INTEGER PRIMARY KEY, version TEXT NOT NULL REFERENCES portal_versions(id),
 result TEXT NOT NULL, reason TEXT);
CREATE INDEX IF NOT EXISTS portal_delivery_version ON portal_delivery_attempts(version,id);
CREATE TABLE IF NOT EXISTS portal_refusals(
 id INTEGER PRIMARY KEY, host TEXT NOT NULL, reason TEXT NOT NULL,
 source_sha256 TEXT NOT NULL, url_sha256 TEXT NOT NULL,
 first_seen REAL NOT NULL, last_seen REAL NOT NULL, count INTEGER NOT NULL DEFAULT 1,
 UNIQUE(host,reason,source_sha256,url_sha256));
"""


def digest_bytes(raw):
    return hashlib.sha256(raw).hexdigest()


def check_hash(value):
    if not isinstance(value, str) or not re.fullmatch(r"[a-f0-9]{64}", value):
        raise PortalError("invalid_hash")
    return value


def identifier(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,159}", value):
        raise PortalError("invalid_identity")
    return value


def sync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class Queue:
    def __init__(self, root):
        self.root = safe_ancestors(root)
        self.root.mkdir(mode=0o700, parents=False, exist_ok=True)
        self.objects = self.root / "objects"
        self.objects.mkdir(mode=0o700, exist_ok=True)
        for path in (self.root, self.objects):
            info = path.lstat()
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
                raise PortalError("store_not_private")
        self.database = self.root / "portal.sqlite"
        fd = os.open(self.database, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077 or info.st_nlink != 1:
                raise PortalError("database_not_private")
        finally:
            os.close(fd)
        self.db = sqlite3.connect(self.database, timeout=5)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.execute("PRAGMA synchronous=FULL")
        with self.lock():
            self.db.executescript(SCHEMA)
            versions = self.db.execute("SELECT version FROM portal_meta").fetchall()
            if not versions:
                self.db.execute("INSERT INTO portal_meta VALUES(1)")
                self.db.commit()
            elif len(versions) != 1 or versions[0][0] != 1:
                raise PortalError("schema_version_unsupported")

    def close(self):
        self.db.close()

    @contextlib.contextmanager
    def lock(self):
        fd = os.open(self.root / ".lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077 or info.st_nlink != 1:
                raise PortalError("lock_not_private")
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise PortalError("queue_busy") from None
            yield
        finally:
            os.close(fd)

    def inventory(self, host, request_id, item_id, url, source_sha256, *, refresh=False, expected_generation=None):
        hostname(host)
        identifier(request_id)
        identifier(item_id)
        check_hash(source_sha256)
        if type(refresh) is not bool or (refresh and (type(expected_generation) is not int or expected_generation < 1)) or (not refresh and expected_generation is not None):
            raise PortalError("explicit_refresh_generation_required")
        if url_parts(url).hostname != host:
            raise PortalError("initial_host_mismatch")
        key = digest_bytes(json.dumps([host, request_id, item_id], separators=(",", ":")).encode())
        with self.lock(), self.db:
            row = self.db.execute("SELECT * FROM portal_items WHERE id=?", (key,)).fetchone()
            seen = self.db.execute("SELECT 1 FROM portal_notices WHERE item=? AND source_sha256=?", (key,source_sha256)).fetchone() is not None
            url_hash = digest_bytes(url.encode())
            known_url = self.db.execute("SELECT 1 FROM portal_notice_links WHERE item=? AND url_sha256=?", (key,url_hash)).fetchone() is not None
            if refresh and (row is None or row["generation"] != expected_generation):
                raise PortalError("refresh_generation_conflict")
            revision = None
            if row is None:
                self.db.execute("INSERT INTO portal_items(id,host,request_id,item_id,last_url_private) VALUES(?,?,?,?,?)", (key,host,request_id,item_id,url))
                revision = (1,None,"initial_notice")
            elif row["last_url_private"] != url and (refresh or (not seen and not known_url)):
                self.db.execute("UPDATE portal_items SET last_url_private=?,generation=generation+1,state='pending',reason=NULL,tries=0,next_attempt=0 WHERE id=?", (url,key))
                revision = (row["generation"]+1,digest_bytes(row["last_url_private"].encode()),
                            "explicit_refresh" if refresh else "new_notice_observation")
            self.db.execute("INSERT OR IGNORE INTO portal_notices VALUES(?,?)", (key,source_sha256))
            self.db.execute("INSERT OR IGNORE INTO portal_notice_links VALUES(?,?,?)", (key,source_sha256,url_hash))
            if revision:
                generation,previous,reason = revision
                self.db.execute("INSERT INTO portal_link_revisions VALUES(?,?,?,?,?,?)",
                                (key,generation,source_sha256,url_hash,previous,reason))
        return key

    def requeue(self, item, *, expected_generation):
        """Operator re-arm of ONE blocked item for its stored link (e.g. after an engine fix).

        Only a blocked item at exactly ``expected_generation`` is changed: a new generation,
        pending, tries 0. The stored link, notices, attempts and versions are unchanged, and
        every approval/egress check runs again at fetch time. Recorded as an explicit_requeue
        link revision.
        """
        check_hash(item)
        if type(expected_generation) is not int or expected_generation < 1:
            raise PortalError("explicit_refresh_generation_required")
        with self.lock(), self.db:
            row = self.db.execute("SELECT * FROM portal_items WHERE id=?", (item,)).fetchone()
            if row is None or row["generation"] != expected_generation:
                raise PortalError("refresh_generation_conflict")
            if row["state"] != "blocked":
                raise PortalError("requeue_not_blocked")
            url_hash = digest_bytes(row["last_url_private"].encode())
            source = self.db.execute("SELECT source_sha256 FROM portal_notice_links WHERE item=? AND url_sha256=? "
                                     "ORDER BY source_sha256 LIMIT 1", (item, url_hash)).fetchone()
            if source is None:
                raise PortalError("queue_notice_missing")
            self.db.execute("UPDATE portal_items SET generation=generation+1,state='pending',reason=NULL,tries=0,"
                            "next_attempt=0 WHERE id=?", (item,))
            self.db.execute("INSERT INTO portal_link_revisions VALUES(?,?,?,?,?,?)",
                            (item, expected_generation + 1, source[0], url_hash, url_hash, "explicit_requeue"))
        return item

    def refuse(self, host, reason, url, source_sha256, *, now=None):
        """Record a non-allowlisted notice host; never enroll it for fetching.

        The full signed URL is never retained: only its hash, the host and the
        fixed reason code are stored so an operator can report the refusal
        without re-exposing the private link.
        """
        hostname(host)
        if not isinstance(reason, str) or not re.fullmatch(r"[a-z_]{1,80}", reason):
            raise PortalError("invalid_refusal_reason")
        check_hash(source_sha256)
        if url_parts(url).hostname != host:
            raise PortalError("initial_host_mismatch")
        url_hash = digest_bytes(url.encode())
        clock = now if now is not None else time.time()
        if isinstance(clock, bool) or not isinstance(clock, (int, float)):
            raise PortalError("invalid_refusal_clock")
        try:
            stamp = float(clock)
        except (OverflowError, TypeError, ValueError):
            raise PortalError("invalid_refusal_clock") from None
        if stamp != stamp or stamp == float("inf") or stamp == float("-inf"):
            raise PortalError("invalid_refusal_clock")
        with self.lock(), self.db:
            row = self.db.execute(
                "SELECT id,count FROM portal_refusals WHERE host=? AND reason=? AND source_sha256=? AND url_sha256=?",
                (host, reason, source_sha256, url_hash)).fetchone()
            if row is None:
                self.db.execute(
                    "INSERT INTO portal_refusals(host,reason,source_sha256,url_sha256,first_seen,last_seen,count) VALUES(?,?,?,?,?,?,1)",
                    (host, reason, source_sha256, url_hash, stamp, stamp))
            else:
                self.db.execute(
                    "UPDATE portal_refusals SET count=count+1,last_seen=? WHERE id=?",
                    (stamp, row["id"]))
        return url_hash

    def status(self):
        return {"items": [dict(row) for row in self.db.execute(
            "SELECT id,host,request_id,item_id,generation,state,reason,tries,current_sha256 FROM portal_items ORDER BY id")],
            "attempts": self.db.execute("SELECT count(*) FROM portal_attempts").fetchone()[0],
            "versions": self.db.execute("SELECT count(*) FROM portal_versions").fetchone()[0],
            "ledger_pending": self.db.execute("SELECT count(*) FROM portal_versions WHERE ledger_state='pending'").fetchone()[0],
            "ledger_failures": [dict(row) for row in self.db.execute(
                "SELECT a.version,a.reason,a.id AS attempt_id FROM portal_delivery_attempts a "
                "JOIN portal_versions v ON v.id=a.version WHERE v.ledger_state='pending' AND a.result='failed' "
                "AND a.id=(SELECT max(b.id) FROM portal_delivery_attempts b WHERE b.version=a.version) ORDER BY a.id LIMIT 1000")],
            "refused_hosts": self.db.execute("SELECT count(DISTINCT host) FROM portal_refusals").fetchone()[0],
            "refusals": [dict(row) for row in self.db.execute(
                "SELECT host,reason,source_sha256,url_sha256,count,first_seen,last_seen FROM portal_refusals ORDER BY host,reason,source_sha256 LIMIT 1000")]}

    def verify_object(self, digest, size):
        check_hash(digest)
        fd = os.open(self.objects / digest, os.O_RDONLY | os.O_NOFOLLOW)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o277 or info.st_size != size:
                raise PortalError("object_integrity_failed")
            sha = hashlib.sha256()
            while chunk := os.read(fd, 65536):
                sha.update(chunk)
            if sha.hexdigest() != digest:
                raise PortalError("object_integrity_failed")
        finally:
            os.close(fd)

    def promote(self, path, digest, size):
        check_hash(digest)
        destination = self.objects / digest
        try:
            os.chmod(path, 0o400)
            os.link(path, destination, follow_symlinks=False)
            sync_dir(self.objects)
        except FileExistsError:
            pass
        self.verify_object(digest, size)

    def deliver(self, ledger, limit=100):
        """Bounded fair outbox drain, called under queue.lock; WP1 owns enrollment."""
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise PortalError("invalid_delivery_limit")
        outcome = {"attempted":0,"delivered":0,"failed":0,"failures":[],"configured":ledger is not None}
        if ledger is None:
            return outcome
        # New/unattempted entries precede retries. Oldest retry goes first, so a
        # poison entry cannot starve other items even when limit is one.
        rows = self.db.execute(
            "SELECT v.* FROM portal_versions v WHERE ledger_state='pending' "
            "ORDER BY COALESCE((SELECT max(a.id) FROM portal_delivery_attempts a WHERE a.version=v.id),0),v.rowid LIMIT ?",
            (limit,)).fetchall()
        for row in rows:
            outcome["attempted"] += 1
            try:
                self.verify_object(row["sha256"], row["byte_count"])
                receipt = dict(row)
                receipt.pop("ledger_state")
                receipt["provenance"] = json.loads(receipt.pop("provenance_json"))
                ledger.record_original(receipt, self.objects / row["sha256"])
            except Exception as exc:
                reason = str(exc) if isinstance(exc,PortalError) else "ledger_delivery_failed"
                if not re.fullmatch(r"[a-z_]{1,80}",reason):
                    reason = "ledger_delivery_failed"
                # If the sidecar itself cannot persist the failure, propagate the
                # storage error. Never report a silently dropped operational error.
                with self.db:
                    self.db.execute("INSERT INTO portal_delivery_attempts(version,result,reason) VALUES(?,'failed',?)",(row["id"],reason))
                outcome["failed"] += 1
                outcome["failures"].append({"version":row["id"],"reason":reason})
                continue
            with self.db:
                self.db.execute("UPDATE portal_versions SET ledger_state='delivered' WHERE id=?", (row["id"],))
                self.db.execute("INSERT INTO portal_delivery_attempts(version,result,reason) VALUES(?,'delivered',NULL)",(row["id"],))
            outcome["delivered"] += 1
        return outcome
