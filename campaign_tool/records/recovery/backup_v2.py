"""Bounded declared-scope recovery library. No CLI or live-writer discovery."""
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import time

from campaign_tool import __version__
from .backup import (RecoveryError, canonical, sha, require, parent_fd,
                     source_fd, new_directory, write_new, copy_exact,
                     snapshot_ledger, require_standalone_snapshot, fingerprint, MAX_FILE, MAX_TOTAL,
                     MAX_ENTRIES, MAX_MANIFEST)

SCHEMA = "records-backup-v2"
REQUIRED_ROLES = frozenset(("canonical_ledger", "intake_ledger", "original_blob",
                            "receipt", "cursor", "review_bundle"))
# Required roles a profile may declare absent because their source does not exist at all (no mail checkpoint table,
# no approvals or public-packets journal). The base roles are always required.
CONDITIONAL_ROLES = frozenset(("cursor", "review_bundle"))
BASE_ROLES = REQUIRED_ROLES - CONDITIONAL_ROLES
ABSENT_REASON = "source_absent"
ROLES = REQUIRED_ROLES | frozenset(("rules", "configuration", "derived_resume",
                                   "queue_store", "publication_store", "resolution_policy"))
EXCLUSIONS = frozenset(("credential", "sqlite_sidecar", "process_state", "rebuildable", "prior_backup",
                        "out_of_scope_legacy"))
NAME = re.compile(r"[a-z][a-z0-9_-]{0,79}")
HASH = re.compile(r"[0-9a-f]{64}")
MAX_REFS = 10000
BOUNDARY_SECONDS = 120
# One set copies every file with its own fsync: 33,600 live files at 10 to 15 ms each need 350 to 500 s (2026-12-21).
OPERATION_SECONDS = 1800


@dataclass(frozen=True)
class Store:
    name: str
    source: str
    roles: tuple = ()
    kind: str = "file"
    included: bool = True
    exclusion: str = ""
    expected_sha256: str = ""
    required_tables: tuple = ()
    schema_sha256: str = ""
    reference_sql: tuple = ()


@dataclass(frozen=True)
class Profile:
    roots: tuple
    stores: tuple
    directories: tuple = ()  # declared structural (possibly empty) directories; any other directory is unknown
    # Declared out-of-scope entries (files or directories inside a root) the walk never enters or opens. Each is
    # recorded in the manifest as an ``out_of_scope_legacy`` exclusion, so a set never claims to cover them.
    outside: tuple = ()
    # Conditional required roles whose source does not exist at all (BACKUP-FIT-1 Q2a); recorded in the manifest.
    absent_roles: tuple = ()


@dataclass(frozen=True)
class CallerQuiescence:
    roots: tuple
    observed_utc: str
    evidence_sha256: str
    basis: str = "independent_all_writer_audit"
    all_writers_stopped: bool = False


def _absolute(value):
    require(type(value) is str and value and "\0" not in value, "invalid_path")
    p = Path(value)
    require(p.is_absolute() and str(p) == value and ".." not in p.parts, "absolute_canonical_path_required")
    return p


def _inside(p, root):
    return p == root or root in p.parents


def _digest(value):
    return type(value) is str and HASH.fullmatch(value) is not None


def _private(info, directory=False):
    require(info.st_uid == os.getuid(), "wrong_owner")
    require(stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode),
            "directory_required" if directory else "regular_file_required")
    require(stat.S_IMODE(info.st_mode) == 0o700 if directory else
            stat.S_IMODE(info.st_mode) in (0o400, 0o600), "owner_only_permissions_required")
    if not directory:
        require(info.st_nlink == 1, "hardlink_rejected")


def _root_dir(info):
    """A source root: a directory, possibly owned by another user and group-readable, never group- or other-writable."""
    require(stat.S_ISDIR(info.st_mode), "directory_required")
    require(not stat.S_IMODE(info.st_mode) & 0o022, "root_group_or_other_writable")


def root_owner(root):
    """``caller`` or ``other``: the owner of a source root, read without following any symlink."""
    with parent_fd(root) as (parent, name):
        info = os.stat(name, dir_fd=parent, follow_symlinks=False)
    return "caller" if info.st_uid == os.getuid() else "other"


def _strict(roots, stores):
    """Paths that keep the owner-only rule: each included file and every directory from it up to, not including, its
    root. Everything else a source walk meets is metadata only."""
    out = set()
    for item in stores:
        if item.included:
            p = Path(item.source)
            out.add(str(p))
            out.update(str(q) for q in p.parents if any(q != r and _inside(q, r) for r in roots))
    return frozenset(out)


def _inventory(root, skip=frozenset(), strict=None):
    """FD-anchored metadata walk; never opens excluded file contents and never enters a ``skip`` path.

    ``strict=None`` (a backup set) keeps the owner-only rule on every entry. A source walk passes ``strict``, the paths
    the backup reads: those keep the owner-only rule, the root must not be group- or other-writable, and every other
    entry is checked as metadata only (symlinks, special files and hard links are still refused).
    """
    found = {}
    def visit(fd, p):
        if strict is None or str(p) in strict:
            _private(os.fstat(fd), True)
        elif p == root:
            _root_dir(os.fstat(fd))
        found[str(p)] = ("directory", fingerprint(os.fstat(fd)))
        with os.scandir(fd) as entries:
            names = sorted(entry.name for entry in entries if str(p / entry.name) not in skip)
        require(len(found) + len(names) <= MAX_ENTRIES * 4, "scope_entry_bound")
        for name in names:
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            require(not stat.S_ISLNK(info.st_mode), "symlink_rejected")
            target = p / name
            if stat.S_ISDIR(info.st_mode):
                child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                try:
                    require((info.st_dev, info.st_ino) == (os.fstat(child).st_dev, os.fstat(child).st_ino),
                            "directory_changed")
                    visit(child, target)
                finally:
                    os.close(child)
            else:
                if strict is None or str(target) in strict:
                    _private(info)
                else:
                    require(stat.S_ISREG(info.st_mode), "regular_file_required")
                    require(info.st_nlink == 1, "hardlink_rejected")
                require(info.st_size <= MAX_FILE, "file_size_bound")
                found[str(target)] = ("file", fingerprint(info))
    with parent_fd(root) as (parent, name):
        fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
        try:
            visit(fd, root)
        finally:
            os.close(fd)
    return found


def _credential(path):
    for part in path.parts:
        lower = part.lower()
        if lower in (".runtime", ".env", "credentials", "secrets", "signing_key", "signing-key",
                     "password", "passwords", "token", "tokens") or lower.startswith(".env.") or lower.endswith((".key", ".pem")):
            return True
    return False


def _queries(value):
    require(type(value) in (tuple, list) and len(value) <= 20, "reference_query_bound")
    for sql in value:
        require(type(sql) is str and 1 <= len(sql) <= 4096 and
                re.match(r"^\s*SELECT\b", sql, re.I) and ";" not in sql, "read_only_reference_query_required")


def _policy_store(path, roles, kind, included, digest):
    # Policies cannot be silently excluded or labelled as rebuildable; a policy
    # label cannot authorize an arbitrary historical path either.
    in_directory = "resolution-policies" in path.parts
    is_policy = "resolution_policy" in roles
    if in_directory or is_policy:
        require(included and is_policy and kind == "file" and
                path.parent.name == "resolution-policies" and
                _digest(digest) and path.name == digest,
                "resolution_policy_store_invalid")


def _tables(value):
    require(type(value) in (tuple, list) and value and len(value) <= 100 and
            all(type(t) is str and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,99}", t) for t in value) and
            len(set(value)) == len(value), "required_tables_invalid")


def _profile(profile):
    require(type(profile) is Profile and type(profile.roots) is tuple and
            1 <= len(profile.roots) <= 16 and type(profile.stores) is tuple and
            1 <= len(profile.stores) <= MAX_ENTRIES, "profile_required")
    roots = tuple(_absolute(p) for p in profile.roots)
    require(len(set(roots)) == len(roots) and not any(_inside(a, b) for a in roots for b in roots if a != b),
            "duplicate_or_nested_roots")
    names, sources, roles, databases = set(), set(), set(), []
    for item in profile.stores:
        require(type(item) is Store and type(item.name) is str and NAME.fullmatch(item.name),
                "store_identity_invalid")
        p = _absolute(item.source)
        require(item.name not in names and p not in sources, "duplicate_store")
        names.add(item.name); sources.add(p)
        require(sum(_inside(p, r) for r in roots) == 1 and p not in roots, "store_outside_scope")
        require(type(item.included) is bool and item.kind in ("file", "sqlite") and type(item.roles) is tuple,
                "store_shape_invalid")
        _policy_store(p, item.roles, item.kind, item.included, item.expected_sha256)
        if not item.included:
            require(not item.roles and item.kind == "file" and item.exclusion in EXCLUSIONS and
                    not item.expected_sha256 and not item.required_tables and not item.schema_sha256 and
                    not item.reference_sql, "excluded_store_invalid")
            if _credential(p):
                require(item.exclusion == "credential", "credential_classification_required")
            continue
        require(item.roles and len(set(item.roles)) == len(item.roles) and set(item.roles) <= ROLES and
                not item.exclusion, "included_store_roles_invalid")
        require(not _credential(p), "credential_inclusion_forbidden")
        require(not item.expected_sha256 or _digest(item.expected_sha256), "expected_hash_invalid")
        if set(item.roles) & {"receipt", "review_bundle"}:
            require(_digest(item.expected_sha256), "review_or_receipt_hash_required")
        roles.update(item.roles)
        if item.kind == "sqlite":
            _tables(item.required_tables); _queries(item.reference_sql)
            require(_digest(item.schema_sha256) and item.reference_sql, "sqlite_schema_and_closure_queries_required")
            if "cursor" in item.roles:
                require("mail_checkpoints" in item.required_tables, "cursor_table_required")
            databases.append(p)
        else:
            require(not item.required_tables and not item.schema_sha256 and not item.reference_sql,
                    "file_cannot_declare_database_schema")
    absent = profile.absent_roles
    require(type(absent) is tuple and len(set(absent)) == len(absent) and set(absent) <= CONDITIONAL_ROLES,
            "absent_roles_invalid")
    require(not set(absent) & roles, "absent_role_present")
    require(REQUIRED_ROLES - set(absent) <= roles and len(databases) >= 2, "required_roles_and_two_databases")
    for item in profile.stores:
        if not item.included and item.exclusion == "sqlite_sidecar":
            require(any(item.source == str(db) + suffix for db in databases
                        for suffix in ("-wal", "-shm", "-journal")), "unpaired_sqlite_sidecar")
    require(type(profile.outside) is tuple and len(profile.stores) + len(profile.outside) <= MAX_ENTRIES,
            "declared_outside_invalid")
    outside = set()
    for o in map(_absolute, profile.outside):
        require(sum(_inside(o, r) for r in roots) == 1 and o not in roots and o not in sources and o not in outside
                and not _credential(o), "declared_outside_invalid")
        outside.add(o)
    # Nothing declared may sit under an out-of-scope entry: the walk would never see it.
    require(not any(q in outside for p in (*sources, *outside) for q in p.parents), "declared_outside_invalid")
    skip = frozenset(str(o) for o in outside)
    strict = _strict(roots, profile.stores)
    inventories = {}
    for r in roots:
        inventories.update(_inventory(r, skip, strict))
    expected = set(str(p) for p in sources)
    expected_dirs = set(str(r) for r in roots)
    for p in (*sources, *outside):
        r = next(r for r in roots if _inside(p, r))
        expected_dirs.update(str(q) for q in p.parents if _inside(q, r))
    require(type(profile.directories) is tuple and len(profile.directories) <= MAX_ENTRIES * 4, "declared_directories_invalid")
    for d in map(_absolute, profile.directories):
        require(sum(_inside(d, r) for r in roots) == 1 and d not in roots, "store_outside_scope")
        require(d not in outside and not any(q in outside for q in d.parents), "declared_outside_invalid")
        expected_dirs.update(str(q) for q in (d, *d.parents) if any(_inside(q, r) for r in roots))
    require(set(inventories) == expected | expected_dirs, "unknown_or_missing_scope_store")
    require(all(inventories[str(p)][0] == "file" for p in sources), "store_must_be_regular_file")
    return roots, inventories


def _boundary(q, roots, limit=BOUNDARY_SECONDS):
    """The attestation must be fresh (<= BOUNDARY_SECONDS) when a backup starts. The end-of-backup recheck passes
    BOUNDARY_SECONDS + OPERATION_SECONDS: the operation deadline already bounds the elapsed time, and completion also
    requires the full source inventory and root owners to be unchanged, so a large set that copies for longer than
    BOUNDARY_SECONDS is not refused merely for taking that long."""
    require(type(q) is CallerQuiescence and q.all_writers_stopped is True and
            q.basis == "independent_all_writer_audit" and _digest(q.evidence_sha256) and
            q.roots == tuple(str(r) for r in roots), "independent_caller_quiescence_required")
    require(type(q.observed_utc) is str and q.observed_utc.endswith("+00:00"), "utc_boundary_required")
    try:
        observed = datetime.fromisoformat(q.observed_utc)
    except ValueError:
        raise RecoveryError("utc_boundary_required") from None
    require(observed.tzinfo is not None and 0 <= (datetime.now(timezone.utc) - observed).total_seconds() <= limit,
            "quiescence_attestation_expired")
    return {"basis": q.basis, "observed_utc": q.observed_utc, "evidence_sha256": q.evidence_sha256,
            "caller_confirmed_all_writers_stopped": True, "independently_verified_by_library": False}


def _db_check(path, row, deadline, absent=()):
    with source_fd(path):
        con = sqlite3.connect(Path(path).as_uri() + "?mode=ro&immutable=1", uri=True, timeout=1)
        try:
            con.execute("PRAGMA query_only=ON")
            con.set_progress_handler(lambda: int(time.monotonic() > deadline), 1000)
            require([r[0] for r in con.execute("PRAGMA integrity_check")] == ["ok"], "database_integrity_failed")
            require(con.execute("PRAGMA foreign_key_check").fetchone() is None, "database_foreign_key_failed")
            schema = [list(r) for r in con.execute(
                "SELECT type,name,tbl_name,sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' ORDER BY type,name")]
            schema_hash = sha(canonical(schema))
            require(schema_hash == row["schema_sha256"], "database_schema_identity_mismatch")
            tables = {r[1] for r in schema if r[0] == "table"}
            require(set(row["required_tables"]) <= tables, "database_required_table_missing")
            # An absent cursor means the ledger has no checkpoint table at all, never one left out of the set.
            require(not ("cursor" in absent and "canonical_ledger" in row["roles"] and "mail_checkpoints" in tables),
                    "absent_role_source_present")
            refs = []
            for sql in row["reference_sql"]:
                cursor = con.execute(sql)
                require(len(cursor.description or ()) == 3, "reference_query_columns")
                for ref in cursor:
                    require(len(refs) < MAX_REFS, "reference_count_bound")
                    role, source, digest = tuple(ref)
                    require(type(role) is str and role in ROLES and type(source) is str and _digest(digest),
                            "reference_row_invalid")
                    _absolute(source)
                    refs.append((role, source, digest))
            refs.extend(_resolution_refs(con, tables))
            require(len(refs) <= MAX_REFS, "reference_count_bound")
            return refs
        finally:
            con.close()


def _resolution_refs(con, tables):
    """Fixed dependency reader; caller SQL cannot omit resolution evidence.

    Historical paths are identities only, never opened. This checks recovery
    closure, not approval authenticity or a runnable effective-original view.
    Both payload variants retain the unchanged Option B table/trigger pin.
    """
    if "original_resolutions" not in tables:
        return []
    from ..ledger import original_resolution as resolution
    from ..ledger.mail_resolution_policy import decode
    rows = con.execute("SELECT original_sha256,binding_sha256,declaration_sha256,"
                       "policy_sha256,capture_receipt_sha256,capture_occurrence_id,payload_json "
                       "FROM original_resolutions").fetchmany(MAX_REFS // 3 + 1)
    require(len(rows) <= MAX_REFS // 3, "reference_count_bound")
    if not rows:
        return []
    require(resolution.installed(con), "original_resolution_schema_required")
    refs = []
    for subject, binding, declaration, policy, receipt, occurrence, raw in rows:
        payload = decode(raw)
        require(type(payload) is dict, "resolution_backup_payload_invalid")
        mail = payload.get("schema") == resolution.MAIL_SCHEMA
        # A portal resolution (#2189) keeps its capture receipt inside the ledger occurrence and its policy is the
        # code-constant adapter hash, so the only file it depends on is the preserved blob.
        portal = payload.get("schema") == resolution.PORTAL_SCHEMA
        require(not portal or policy == resolution._portal_policy(), "resolution_backup_payload_invalid")
        document = payload.get("schema") == resolution.DOCUMENT_SCHEMA
        require(not document or policy == resolution._document_policy(), "resolution_backup_payload_invalid")
        require(set(payload) == (resolution.MAIL_FIELDS if mail else resolution.FIELDS) and
                payload["schema"] in (resolution.MAIL_SCHEMA, "original_resolution_v1", resolution.PORTAL_SCHEMA,
                                      resolution.DOCUMENT_SCHEMA) and
                raw == resolution.store.canonical(payload) and resolution.digest(payload) == binding and
                payload["original_sha256"] == subject and payload["declaration_sha256"] == declaration and
                payload["policy_sha256"] == policy and
                payload["verification_receipt_sha256" if mail else "capture_receipt_sha256"] == receipt and
                payload["occurrence_id" if mail else "capture_occurrence_id"] == occurrence and
                all(_digest(v) for v in (subject, binding, declaration, policy, receipt)),
                "resolution_backup_payload_invalid")
        storage = _absolute(payload["storage_path"])
        require(storage.name == subject and storage.parent.name == "blobs", "resolution_backup_storage_invalid")
        output = storage.parent.parent
        if portal:
            refs.append(("original_blob", str(storage), subject))
            continue
        if document:  # its policy is a code constant too; its receipt is a file beside the blobs
            refs.extend((("original_blob", str(storage), subject),
                         ("receipt", str(output / "document-receipts" / receipt), receipt)))
            continue
        refs.extend((("original_blob", str(storage), subject),
                     ("resolution_policy", str(output / "resolution-policies" / policy), policy),
                     ("receipt", str(output / ("verification-receipts" if mail else "local-capture-receipts") / receipt), receipt)))
    return refs


def _closure(rows, references, absent=()):
    by_source = {row["source"]: row for row in rows}
    for role, source, digest in references:
        require(source in by_source and role in by_source[source]["roles"] and
                digest == by_source[source]["sha256"], "database_reference_not_closed")
    # Every required evidence category must be bound by a database closure query,
    # not merely an arbitrary unreferenced file carrying the right label.
    bound_roles = {r[0] for r in references}
    require({"original_blob", "receipt", "review_bundle"} - set(absent) <= bound_roles,
            "required_evidence_not_database_bound")


def _separate(destination, roots):
    target = _absolute(destination)
    require(not any(_inside(target, r) or _inside(r, target) for r in roots), "destination_must_be_isolated")
    with parent_fd(target) as (fd, name):
        _private(os.fstat(fd), True)
        try:
            os.stat(name, dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            return target
        raise RecoveryError("destination_exists_no_overwrite")


def _deadline(deadline):
    require(time.monotonic() <= deadline, "operation_timeout")


def _wal_state(source):
    """None when the source needs the WAL-aware v1 path; otherwise the empty-WAL identity to recheck.

    A rollback journal, or a WAL holding any bytes (frames), keeps the v1 path. A WAL that is absent or empty means
    every committed page is in the main file, so an immutable read is complete and never opens or rewrites -shm.
    """
    if os.path.lexists(str(source) + "-journal"):
        return None
    try:
        info = os.lstat(str(source) + "-wal")
    except FileNotFoundError:
        return "absent"
    if not stat.S_ISREG(info.st_mode) or info.st_size != 0:
        return None
    return fingerprint(info)


def _snapshot_quiescent(source, destination, deadline):
    """No rollback journal and no WAL frames: immutable SQLite read, never create or touch source WAL/SHM.

    Immutable mode is safe only under the required independent caller boundary. A leftover empty -wal and its -shm
    (left by a closed WAL-mode writer) are never opened, so the source inventory stays unchanged. A non-empty WAL or
    a rollback journal retains the WAL-aware v1 snapshot path, not immutable mode.
    """
    _deadline(deadline)
    wal = _wal_state(source)
    if wal is None:
        result = snapshot_ledger(source, destination)
        _deadline(deadline)
        return result
    with source_fd(source) as (source_file, before), parent_fd(destination) as (parent, name):
        out = os.open(name, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600, dir_fd=parent)
        os.close(out)
        snapshot_deadline = min(deadline, time.monotonic() + 30)
        live = sqlite3.connect(Path(source).as_uri() + "?mode=ro&immutable=1", uri=True, timeout=1)
        try:
            live.execute("PRAGMA query_only=ON")
            page_size = live.execute("PRAGMA page_size").fetchone()[0]
            require(page_size * live.execute("PRAGMA page_count").fetchone()[0] <= MAX_FILE, "ledger_size_bound")
            def progress(status, remaining, total):
                _deadline(snapshot_deadline)
                require(total * page_size <= MAX_FILE, "ledger_snapshot_bound")
            target = sqlite3.connect(destination, timeout=1)
            try:
                live.backup(target, pages=128, progress=progress, sleep=0.01)
            finally:
                target.close()
        finally:
            live.close()
        require_standalone_snapshot(parent, name)
        _deadline(deadline)
        with parent_fd(source) as (src_parent, src_name):
            after = os.stat(src_name, dir_fd=src_parent, follow_symlinks=False)
        require(fingerprint(before) == fingerprint(os.fstat(source_file)) == fingerprint(after),
                "ledger_path_changed")
        require(_wal_state(source) == wal, "ledger_wal_changed_during_snapshot")
        with source_fd(destination) as (fd, info):
            digest = hashlib.sha256()
            while block := os.read(fd, 1024 * 1024):
                _deadline(deadline)
                digest.update(block)
            require(info.st_size <= MAX_FILE, "ledger_snapshot_bound")
            os.fsync(fd); os.fchmod(fd, 0o400)
        os.fsync(parent)
        _deadline(deadline)
        return {"sha256": digest.hexdigest(), "bytes": info.st_size}


def backup_v2(destination, profile, *, quiescence):
    """Caller must establish quiescence independently before calling this library."""
    started = time.monotonic()
    try:
        roots, before = _profile(profile)
        _deadline(started + OPERATION_SECONDS)
        boundary = _boundary(quiescence, roots)
        absent = tuple(sorted(profile.absent_roles))
        owners = {str(r): root_owner(r) for r in roots}
        target = _separate(destination, roots)
        new_directory(target); new_directory(target / "payload")
        rows, excluded, references, total = [], [], [], 0
        for item in sorted(profile.stores, key=lambda s: s.name):
            require(time.monotonic() - started <= OPERATION_SECONDS, "operation_timeout")
            if not item.included:
                excluded.append({"name": item.name, "source": item.source, "reason": item.exclusion})
                continue
            copied = (_snapshot_quiescent(item.source, target / "payload" / item.name, started + OPERATION_SECONDS)
                      if item.kind == "sqlite" else copy_exact(item.source, target / "payload" / item.name))
            _deadline(started + OPERATION_SECONDS)
            total += copied["bytes"]
            require(total <= MAX_TOTAL, "total_size_bound")
            require(not item.expected_sha256 or copied["sha256"] == item.expected_sha256, "expected_hash_mismatch")
            if "original_blob" in item.roles:
                require(Path(item.source).name == copied["sha256"], "original_content_address_mismatch")
            row = {"name": item.name, "path": "payload/" + item.name, "source": item.source,
                   "roles": list(item.roles), "kind": item.kind, **copied,
                   "required_tables": list(item.required_tables), "schema_sha256": item.schema_sha256,
                   "reference_sql": list(item.reference_sql)}
            rows.append(row)
            if item.kind == "sqlite":
                references.extend(_db_check(target / row["path"], row, started + OPERATION_SECONDS, absent))
            _deadline(started + OPERATION_SECONDS)
        _deadline(started + OPERATION_SECONDS)
        _closure(rows, references, absent)
        _deadline(started + OPERATION_SECONDS)
        names = {item.name for item in profile.stores}
        for index, source in enumerate(sorted(profile.outside)):
            name = "outside-%05d" % index
            require(name not in names, "duplicate_store")
            excluded.append({"name": name, "source": source, "reason": "out_of_scope_legacy"})
        after = {}
        for r in roots:
            _deadline(started + OPERATION_SECONDS)
            after.update(_inventory(r, frozenset(profile.outside), _strict(roots, profile.stores)))
            _deadline(started + OPERATION_SECONDS)
        require(before == after and owners == {str(r): root_owner(r) for r in roots}, "scope_changed_during_backup")
        _boundary(quiescence, roots, BOUNDARY_SECONDS + OPERATION_SECONDS)
        _deadline(started + OPERATION_SECONDS)
        manifest = {"schema": SCHEMA, "engine_version": __version__, "scope": "declared_profile_closed",
                    "roots": [str(r) for r in roots], "required_roles": sorted(REQUIRED_ROLES - set(absent)),
                    "absent_roles": {role: ABSENT_REASON for role in absent}, "root_owner": owners,
                    "quiescence": boundary, "files": rows, "excluded": excluded, "total_bytes": total,
                    "activation": False, "sends": False, "replay": False, "live_pipeline_recovery_proven": False}
        raw = canonical(manifest)
        _deadline(started + OPERATION_SECONDS)
        require(len(raw) <= MAX_MANIFEST, "manifest_size_bound")
        manifest_digest = sha(raw)
        _deadline(started + OPERATION_SECONDS)
        write_new(target / "manifest.json", raw)
        _deadline(started + OPERATION_SECONDS)
        return {"schema": SCHEMA, "manifest_sha256": manifest_digest, "files": len(rows), "sqlite_snapshots":
                sum(r["kind"] == "sqlite" for r in rows), "declared_scope_closed": True,
                "live_pipeline_recovery_proven": False}
    except RecoveryError:
        raise
    except (OSError, ValueError, TypeError, sqlite3.Error):
        raise RecoveryError("backup_v2_refused") from None


def _manifest(source, digest):
    require(_digest(digest), "trusted_manifest_digest_required")
    with source_fd(source / "manifest.json") as (fd, info):
        require(info.st_size <= MAX_MANIFEST, "manifest_size_bound")
        raw = os.read(fd, MAX_MANIFEST + 1)
    require(sha(raw) == digest, "trusted_manifest_digest_mismatch")
    def unique(pairs):
        out = {}
        for k, v in pairs:
            require(k not in out, "duplicate_json_key")
            out[k] = v
        return out
    m = json.loads(raw, object_pairs_hook=unique, parse_constant=lambda _: require(False, "json_constant_rejected"))
    expected = {"schema", "engine_version", "scope", "roots", "required_roles", "quiescence", "files",
                "excluded", "total_bytes", "activation", "sends", "replay", "live_pipeline_recovery_proven"}
    # A set written before BACKUP-FIT-1 has neither absent_roles nor root_owner; a newer set has both.
    require(type(m) is dict and set(m) in (expected, expected | {"absent_roles", "root_owner"}) and
            m["schema"] == SCHEMA and
            m["scope"] == "declared_profile_closed" and m["engine_version"] == __version__ and
            all(m[k] is False for k in ("activation", "sends", "replay", "live_pipeline_recovery_proven")),
            "manifest_schema_invalid")
    absent = m.get("absent_roles", {})
    required = m["required_roles"]
    require(type(absent) is dict and all(v == ABSENT_REASON for v in absent.values()) and
            type(required) is list and all(type(r) is str for r in required) and required == sorted(set(required)) and
            BASE_ROLES <= set(required) and not set(required) & set(absent) and
            set(required) | set(absent) == REQUIRED_ROLES, "manifest_schema_invalid")
    require(type(m["roots"]) is list and 1 <= len(m["roots"]) <= 16, "manifest_roots_invalid")
    roots = [_absolute(r) for r in m["roots"]]
    require(len(set(roots)) == len(roots) and not any(_inside(a,b) for a in roots for b in roots if a != b),
            "manifest_roots_invalid")
    owners = m.get("root_owner", {r: "caller" for r in m["roots"]})
    require(type(owners) is dict and set(owners) == set(m["roots"]) and
            all(v in ("caller", "other") for v in owners.values()), "manifest_roots_invalid")
    q = m["quiescence"]
    require(type(q) is dict and set(q) == {"basis","observed_utc","evidence_sha256",
            "caller_confirmed_all_writers_stopped","independently_verified_by_library"} and
            q["basis"] == "independent_all_writer_audit" and _digest(q["evidence_sha256"]) and
            type(q["observed_utc"]) is str and q["observed_utc"].endswith("+00:00") and
            q["caller_confirmed_all_writers_stopped"] is True and q["independently_verified_by_library"] is False,
            "manifest_quiescence_invalid")
    datetime.fromisoformat(q["observed_utc"])
    require(type(m["files"]) is list and type(m["excluded"]) is list and
            1 <= len(m["files"]) + len(m["excluded"]) <= MAX_ENTRIES, "manifest_entry_bound")
    names, sources, roles, total, databases = set(), set(), set(), 0, []
    for row in m["files"]:
        fields = {"name","path","source","roles","kind","sha256","bytes","required_tables","schema_sha256","reference_sql"}
        require(type(row) is dict and set(row) == fields and type(row["name"]) is str and
                NAME.fullmatch(row["name"]) and row["path"] == "payload/" + row["name"], "manifest_member_invalid")
        p = _absolute(row["source"])
        require(row["name"] not in names and p not in sources and
                sum(_inside(p,r) for r in roots) == 1 and p not in roots, "manifest_duplicate_or_outside_store")
        names.add(row["name"]); sources.add(p)
        require(not _credential(p) and type(row["roles"]) is list and row["roles"] and
                len(set(row["roles"])) == len(row["roles"]) and set(row["roles"]) <= ROLES and
                row["kind"] in ("file","sqlite") and _digest(row["sha256"]) and
                type(row["bytes"]) is int and 0 <= row["bytes"] <= MAX_FILE, "manifest_member_invalid")
        _policy_store(p, row["roles"], row["kind"], True, row["sha256"])
        roles.update(row["roles"]); total += row["bytes"]
        if "original_blob" in row["roles"]:
            require(p.name == row["sha256"], "original_content_address_mismatch")
        if row["kind"] == "sqlite":
            _tables(row["required_tables"]); _queries(row["reference_sql"])
            require(_digest(row["schema_sha256"]) and row["reference_sql"], "manifest_database_invalid")
            if "cursor" in row["roles"]:
                require("mail_checkpoints" in row["required_tables"], "cursor_table_required")
            databases.append(p)
        else:
            require(row["required_tables"] == [] and row["reference_sql"] == [] and row["schema_sha256"] == "",
                    "manifest_file_schema_invalid")
    require(set(required) <= roles and len(databases) >= 2 and total <= MAX_TOTAL and
            type(m["total_bytes"]) is int and total == m["total_bytes"], "manifest_scope_or_totals_invalid")
    require(not set(absent) & roles, "absent_role_present")
    for row in m["excluded"]:
        require(type(row) is dict and set(row) == {"name","source","reason"} and type(row["name"]) is str and
                NAME.fullmatch(row["name"]) and row["reason"] in EXCLUSIONS, "manifest_exclusion_invalid")
        p = _absolute(row["source"])
        _policy_store(p, (), "file", False, "")
        require(row["name"] not in names and p not in sources and sum(_inside(p,r) for r in roots) == 1 and p not in roots,
                "manifest_duplicate_or_outside_store")
        names.add(row["name"]); sources.add(p)
        require(not _credential(p) or row["reason"] == "credential", "credential_classification_required")
        if row["reason"] == "sqlite_sidecar":
            require(any(str(p) == str(db) + suffix for db in databases for suffix in ("-wal","-shm","-journal")),
                    "unpaired_sqlite_sidecar")
    return m


def verify_v2(source, *, manifest_sha256):
    """No historical source path is opened; exact trusted digest is mandatory."""
    started = time.monotonic()
    try:
        source = _absolute(source)
        inventory = _inventory(source)
        m = _manifest(source, manifest_sha256)
        expected = {str(source), str(source / "payload"), str(source / "manifest.json")}
        expected.update(str(source / row["path"]) for row in m["files"])
        require(set(inventory) == expected, "unclassified_backup_member")
        references = []
        for row in m["files"]:
            require(time.monotonic() - started <= OPERATION_SECONDS, "operation_timeout")
            target = source / row["path"]
            with source_fd(target) as (fd, info):
                h = hashlib.sha256()
                while block := os.read(fd, 1024 * 1024):
                    require(time.monotonic() - started <= OPERATION_SECONDS, "operation_timeout")
                    h.update(block)
                require(info.st_size == row["bytes"] and h.hexdigest() == row["sha256"], "member_hash_or_size_mismatch")
            if row["kind"] == "sqlite":
                references.extend(_db_check(target, row, started + OPERATION_SECONDS, tuple(m.get("absent_roles", {}))))
        _closure(m["files"], references, tuple(m.get("absent_roles", {})))
        require(inventory == _inventory(source), "backup_changed_during_verification")
        return {"schema": SCHEMA, "manifest_sha256": manifest_sha256, "files": len(m["files"]),
                "sqlite_snapshots": sum(r["kind"] == "sqlite" for r in m["files"]),
                "declared_scope_closed": True, "live_pipeline_recovery_proven": False}
    except RecoveryError:
        raise
    except (OSError, ValueError, TypeError, sqlite3.Error):
        raise RecoveryError("verify_v2_refused") from None


def restore_v2(source, destination, *, manifest_sha256):
    """Fresh target only. Preserves bytes, absolute references and signatures."""
    deadline = time.monotonic() + OPERATION_SECONDS
    try:
        source = _absolute(source)
        # Prevent restoring into an ancestor/descendant of the recovery set.
        target = _separate(destination, (source,))
        verify_v2(str(source), manifest_sha256=manifest_sha256)
        _deadline(deadline)
        m = _manifest(source, manifest_sha256)
        target = _separate(destination, (source, *(_absolute(r) for r in m["roots"])))
        _deadline(deadline)
        new_directory(target); new_directory(target / "payload")
        for row in m["files"]:
            _deadline(deadline)
            copy_exact(source / row["path"], target / row["path"],
                       expected={"sha256": row["sha256"], "bytes": row["bytes"]})
            _deadline(deadline)
        # Keep original manifest bytes. No regenerated signatures or rebased paths.
        with source_fd(source / "manifest.json") as (fd, info):
            raw = os.read(fd, MAX_MANIFEST + 1)
        require(sha(raw) == manifest_sha256, "manifest_changed_during_restore")
        _deadline(deadline)
        write_new(target / "manifest.json", raw)
        _deadline(deadline)
        verified = verify_v2(str(target), manifest_sha256=manifest_sha256)
        _deadline(deadline)
        # Completion is signalled only by return, not by activating a runnable tree.
        return {**verified, "isolated": True, "activation": False, "sends": 0, "replay": 0,
                "runnable_reconciliation_proven": False}
    except RecoveryError:
        raise
    except (OSError, ValueError, TypeError, sqlite3.Error):
        raise RecoveryError("restore_v2_refused") from None

