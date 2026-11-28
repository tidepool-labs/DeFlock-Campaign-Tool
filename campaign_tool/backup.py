"""Verified backup and restore of a campaign directory (docs/BACKUP.md).

``export(root, out_path)`` writes one uncompressed tar (originals are usually
already compressed; the archive is meant to be encrypted and stored by the
organizer) containing ``campaign.json``, ``content/``, ``kit/``,
``private/ledger.sqlite``, ``private/objects/**`` and a ``manifest.json`` with
the SHA-256 and size of every member, counts and the engine version.

``verify(path, expected_manifest_sha256=None)`` re-hashes every member against
the manifest and reports. The manifest is inside the archive, so on its own
this is an integrity (corruption and consistency) check, not tamper
detection: whoever can rewrite a member can rewrite ``manifest.json`` too.
``export`` therefore returns ``manifest_sha256`` (the digest of the manifest
bytes as written); record it somewhere the archive is not, and pass it to
``verify`` to detect a rewritten archive.
``restore(path, root)`` refuses a non-empty root, rejects unsafe member names,
extracts with private modes (0700 directories, 0600 files) and re-verifies the
files on disk. Restore owns only what it creates: the target state is captured
first and revalidated once verification has finished, every entry is created
exclusively and recorded by inode, and a failure removes only those entries
(never a caller's directory, an unrelated arrival or a replacement).

``export_hosted(client, out_path)`` builds the same archive for a hosted
campaign from the workspace Worker: the D1 export (``/api/runner/export.json``)
becomes ``private/d1-export.json``, every ``original`` row is fetched by hash
and verified before it is stored under ``private/objects/<sha256>``, and
``campaign.json`` is derived from the campaign row. ``client`` needs a single
method ``get(path) -> bytes``; the runner supplies one bound to its token.
"""
import contextlib
import hashlib
import io
import json
import os
import re
import shutil
import sqlite3
import stat
import tarfile
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from . import __version__, backup_crypt

SCHEMA_VERSION = 1
MANIFEST = "manifest.json"
PRIVATE_PREFIX = "private/"
INCLUDED_DIRS = ("content", "kit")
MAX_MEMBER_BYTES = 2 * 1024 * 1024 * 1024
MAX_MEMBERS = 200_000
HEX64 = frozenset("0123456789abcdef")
# Private finding work that ``export(..., private_work=True)`` adds to an encrypted archive: (path, file-name
# pattern for a folder's direct files, or None for a single file). verify, restore, backup-diff, backup-list
# and backup-drill accept exactly these names; a later private member is one more entry here.
_FINDING_FILE = re.compile(r"[A-Za-z0-9_-]{1,64}\.json")
PRIVATE_WORK = (("private/drafts", _FINDING_FILE),
                ("private/reviews", re.compile(r"[A-Za-z0-9_-]{1,64}\.json|binding-log\.jsonl")),
                ("private/review-assignments", _FINDING_FILE),
                ("private/reviewers.json", None),
                ("private/reply-asks.json", None),  # DF1125-04: the day each agency was really asked
                ("private/campaign-id.json", None))  # the receipt-binding id the carried review receipts need
# The stable lock files the review and assignment writers leave behind (findings._locked); skipped, never archived.
PRIVATE_WORK_LOCKS = frozenset(("private/reviews/.lock", "private/review-assignments/.lock"))


class BackupError(ValueError):
    """Export, verification or restore refused; a failed restore never removes entries it did not create."""


def _sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _members(root):
    """Yield (archive_name, path) for every included regular file, sorted."""
    root = Path(root)
    wanted = []
    campaign = root / "campaign.json"
    if campaign.is_file() and not campaign.is_symlink():
        wanted.append(("campaign.json", campaign))
    for name in INCLUDED_DIRS:
        base = root / name
        if base.is_dir() and not base.is_symlink():
            for path in sorted(base.rglob("*")):
                if path.is_file() and not path.is_symlink():
                    wanted.append((path.relative_to(root).as_posix(), path))
    ledger = root / "private" / "ledger.sqlite"
    if ledger.is_file() and not ledger.is_symlink():
        wanted.append(("private/ledger.sqlite", ledger))
    hosted = root / "private" / "d1-export.json"
    if hosted.is_file() and not hosted.is_symlink():
        wanted.append(("private/d1-export.json", hosted))
    objects = root / "private" / "objects"
    if objects.is_dir() and not objects.is_symlink():
        for path in sorted(objects.iterdir()):
            if path.is_file() and not path.is_symlink() and len(path.name) == 64 and set(path.name) <= HEX64:
                wanted.append(("private/objects/" + path.name, path))
    return wanted


def _private_work_name(name):
    """True only for a name in the PRIVATE_WORK profile (exact string match)."""
    for path, pattern in PRIVATE_WORK:
        if pattern is None:
            if name == path:
                return True
        elif name.startswith(path + "/") and pattern.fullmatch(name[len(path) + 1:]) is not None:
            return True
    return False


def _private_work_members(root):
    """(archive_name, path) for every PRIVATE_WORK file; anything else under those paths refuses the whole backup.

    Refusals name an archive member or a PRIVATE_WORK path, never a full path or an unexpected file name.
    """
    wanted = []
    try:
        parent = os.lstat(Path(root) / "private").st_mode
    except FileNotFoundError:
        return wanted  # no private folder at all: there is no private work to carry
    if not stat.S_ISDIR(parent):
        raise BackupError("private_work: private must be a real folder, not a link or a file; nothing was written")
    for rel, pattern in PRIVATE_WORK:
        path = Path(root) / rel
        try:
            mode = os.lstat(path).st_mode
        except FileNotFoundError:
            continue
        if pattern is None:
            if not stat.S_ISREG(mode):
                raise BackupError(f"private_work: {rel} is not a regular file (a link or special file); nothing was written")
            wanted.append((rel, path))
            continue
        if not stat.S_ISDIR(mode):
            raise BackupError(f"private_work: {rel} must be a real folder, not a link or a file; nothing was written")
        for entry in sorted(os.listdir(path)):
            if f"{rel}/{entry}" in PRIVATE_WORK_LOCKS:
                if not stat.S_ISREG(os.lstat(path / entry).st_mode):
                    raise BackupError(f"private_work: {rel}/{entry} is not a regular file (a link or special file); "
                                      "nothing was written")
                continue  # the writers' own lock file: expected, never archived
            if pattern.fullmatch(entry) is None:
                raise BackupError(f"private_work: unexpected name under {rel}/; nothing was written")
            if not stat.S_ISREG(os.lstat(path / entry).st_mode):
                raise BackupError(f"private_work: {rel}/{entry} is not a regular file (a link or special file); "
                                  "nothing was written")
            wanted.append((f"{rel}/{entry}", path / entry))
    return wanted


def _valid_sha(value):
    return isinstance(value, str) and len(value) == 64 and set(value) <= HEX64


def _valid_size(value):
    return type(value) is int and 0 <= value <= MAX_MEMBER_BYTES


def _unique_json(raw, label):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise BackupError(f"{label}: duplicate_json_key")
            result[key] = value
        return result

    try:
        return json.loads(raw, object_pairs_hook=unique)
    except (UnicodeDecodeError, json.JSONDecodeError, TypeError, RecursionError) as exc:
        raise BackupError(f"{label}: unreadable JSON ({type(exc).__name__})") from None


def _originals(rows, label):
    originals = {}
    for sha, size in rows:
        if not _valid_sha(sha) or not _valid_size(size):
            raise BackupError(f"{label}: invalid_object_metadata")
        if sha in originals:
            raise BackupError(f"{label}: duplicate_object_metadata")
        originals[sha] = size
        if len(originals) + 1 > MAX_MEMBERS:
            raise BackupError("member_limit_exceeded")
    return originals


def _reference(sha, originals, label):
    if not _valid_sha(sha):
        raise BackupError(f"{label}: invalid_object_reference")
    if sha not in originals:
        raise BackupError(f"{label}: dangling_object_reference {sha}")


def _ledger_metadata(ledger_path):
    """Read closure from a closed, standalone snapshot, never the live ledger."""
    db = None
    try:
        db = sqlite3.connect(Path(ledger_path).resolve().as_uri() + "?mode=ro&immutable=1", uri=True)
        db.execute("PRAGMA trusted_schema=OFF")
        if db.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
            raise BackupError("invalid_ledger: integrity check failed")
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not {"objects", "receipts"} <= tables:
            raise BackupError("invalid_ledger: missing objects or receipts table")
        originals = _originals(db.execute("SELECT sha256, byte_count FROM objects"), "invalid_ledger")
        receipts = 0
        for sha, in db.execute("SELECT object_sha256 FROM receipts"):
            _reference(sha, originals, "invalid_ledger")
            receipts += 1
        if db.execute("PRAGMA foreign_key_check").fetchone() is not None:
            raise BackupError("invalid_ledger: foreign_key_check failed")
    except sqlite3.Error as exc:
        raise BackupError(f"invalid_ledger: {exc}") from None
    finally:
        if db is not None:
            db.close()
    return originals, {"objects": len(originals), "receipts": receipts}


def _hosted_metadata(export_doc):
    if not isinstance(export_doc, dict) or type(export_doc.get("schema_version")) is not int \
            or export_doc["schema_version"] != 1:
        raise BackupError("invalid_d1_export: unsupported shape")
    rows, tables = export_doc.get("rows"), export_doc.get("tables")
    if not isinstance(rows, dict) or not isinstance(tables, list) \
            or not all(isinstance(t, str) for t in tables) or len(set(tables)) != len(tables) \
            or set(tables) != set(rows) or not {"campaign", "original", "receipt_occurrence"} <= set(rows):
        raise BackupError("invalid_d1_export: incomplete table inventory")
    if any(not isinstance(items, list) or any(not isinstance(r, dict) for r in items) for items in rows.values()):
        raise BackupError("invalid_d1_export: invalid rows")
    if len(rows["campaign"]) != 1 or not isinstance(export_doc.get("campaign_id"), str) \
            or not export_doc["campaign_id"] or rows["campaign"][0].get("campaign_id") != export_doc["campaign_id"]:
        raise BackupError("invalid_d1_export: invalid campaign row")
    for items in rows.values():
        if any("campaign_id" in r and r["campaign_id"] != export_doc["campaign_id"] for r in items):
            raise BackupError("invalid_d1_export: campaign mismatch")
    originals = _originals(((r.get("sha256"), r.get("byte_count")) for r in rows["original"]), "invalid_d1_export")
    for table, column in (("receipt_occurrence", "sha256"), ("extraction", "sha256"),
                          ("digest", "sha256"), ("correspondence", "raw_sha256")):
        for row in rows.get(table, []):
            sha = row.get(column)
            if table == "correspondence" and sha is None:
                continue
            _reference(sha, originals, "invalid_d1_export: " + table)
    for row in rows.get("finding", []):
        finding = _unique_json(row.get("finding_json"), "invalid_d1_export: finding_json")
        # Draft findings may not have any sources yet. Preserve them while
        # checking every source reference that has actually been declared.
        if not isinstance(finding, dict) or not isinstance(finding.get("sources", []), list):
            raise BackupError("invalid_d1_export: invalid finding sources")
        for source in finding.get("sources", []):
            _reference(source.get("sha256") if isinstance(source, dict) else None,
                       originals, "invalid_d1_export: finding source")
    return originals, {"objects": len(originals), "receipts": len(rows["receipt_occurrence"]), "tables": len(rows)}


def _metadata(paths):
    ledger, hosted = paths.get("private/ledger.sqlite"), paths.get("private/d1-export.json")
    if ledger and hosted:
        raise BackupError("ambiguous_metadata: both local ledger and D1 export present")
    if ledger:
        return _ledger_metadata(ledger)
    if hosted:
        return _hosted_metadata(_unique_json(Path(hosted).read_bytes(), "invalid_d1_export"))
    return {}, {"objects": 0, "receipts": 0}


def _closure(files, originals, counts, manifest_counts=None, *, has_metadata):
    if not has_metadata and any(name.startswith("private/objects/") for name in files):
        raise BackupError("missing_metadata: objects require a ledger or D1 export")
    for sha, size in originals.items():
        name = "private/objects/" + sha
        if name not in files:
            raise BackupError(f"{name}: missing_object")
        if files[name]["sha256"] != sha:
            raise BackupError(f"{name}: object_hash_mismatch")
        if files[name]["bytes"] != size:
            raise BackupError(f"{name}: object_size_mismatch")
    if manifest_counts is not None:
        for key, value in counts.items():
            if manifest_counts.get(key) != value:
                raise BackupError(f"{key}: count_mismatch")


def _manifest(files, counts, source):
    return {"schema_version": SCHEMA_VERSION, "engine_version": __version__, "created_at": _now(),
            "source": source, "files": files,
            "counts": {**counts, "files": len(files), "bytes": sum(f["bytes"] for f in files.values())}}


def _add_bytes(tar, name, data, mode=0o600):
    info = tarfile.TarInfo(name)
    info.size = len(data)
    info.mode = mode
    info.mtime = int(datetime.now(timezone.utc).timestamp())
    info.uid = info.gid = 0
    info.uname = info.gname = ""
    tar.addfile(info, io.BytesIO(data))


def _snapshot_ledger(ledger, tmpdir):
    """Consistent copy of the SQLite ledger via the backup API (no torn pages)."""
    target = Path(tmpdir) / "ledger.sqlite"
    source = None
    try:
        source = sqlite3.connect(Path(ledger).as_uri() + "?mode=ro", uri=True)
        dest = sqlite3.connect(target)
        try:
            source.backup(dest)
            # A standalone archive carries no WAL/SHM sidecars. Finalize the
            # snapshot's journal format while it is still open, before hashing.
            if dest.execute("PRAGMA journal_mode=DELETE").fetchone() != ("delete",):
                raise BackupError("invalid_ledger: snapshot journal was not finalized")
        finally:
            dest.close()
    except sqlite3.Error as exc:
        raise BackupError(f"invalid_ledger: {exc}") from None
    finally:
        if source is not None:
            source.close()
    return target


@contextlib.contextmanager
def _staged_archive(out_path):
    """Yield a payload path inside a private (0700) sibling staging directory of ``out_path``.

    Plain archive bytes never exist under the requested name before they are verified. The
    directory is removed on ordinary failure, KeyboardInterrupt and SystemExit; an abrupt
    process exit can leave it behind (never a final-name archive). Only this run's own
    directory is ever touched.
    """
    out_path = Path(out_path)
    with tempfile.TemporaryDirectory(prefix=".deflock-archive-", dir=out_path.parent) as staging:
        os.chmod(staging, 0o700)
        yield Path(staging) / "archive.partial"


def _publish_archive(staged, out_path):
    """Commit a closed, verified staged archive under ``out_path`` without ever replacing anything."""
    fd = os.open(staged, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    try:
        os.link(staged, out_path)  # same-filesystem hard link: the no-replace commit point
    except FileExistsError:
        raise BackupError("archive appeared before publication; choose a new file name") from None


def export(root, out_path, encrypt_to=None, private_work=False):
    """Write the archive; returns the manifest dict. Refuses to overwrite ``out_path``.

    With ``encrypt_to`` (a public key file) the plain tar exists only in a private
    temp dir and ``out_path`` is the OpenPGP message encrypted to that key.
    ``private_work`` also archives the PRIVATE_WORK files and needs ``encrypt_to``.
    """
    if private_work and encrypt_to is None:
        raise BackupError("private_work: needs an encryption key (--encrypt-to, or backup.encrypt_to in campaign.json "
                          "with --into): drafts, review receipts and the roster hold reviewer names; nothing was written")
    root = Path(root).resolve()
    out_path = Path(out_path)
    if not (root / "campaign.json").is_file():
        raise BackupError("campaign.json not found; is this a campaign directory?")
    if os.path.lexists(out_path):
        raise BackupError(f"{out_path} exists; choose a new file name")
    if (root / "private").is_symlink():
        raise BackupError("unsafe_private_directory: private must not be a symlink")
    if encrypt_to is not None:
        backup_crypt.recipient_ids(encrypt_to)
    files = {}
    with tempfile.TemporaryDirectory(prefix="deflock-backup-") as tmp:
        ledger = root / "private" / "ledger.sqlite"
        snapshot = None
        if ledger.exists() or ledger.is_symlink():
            if not ledger.is_file() or ledger.is_symlink() or ledger.parent.is_symlink():
                raise BackupError("invalid_ledger: expected a regular non-symlink file")
            snapshot = _snapshot_ledger(ledger, tmp)
        # Take the database snapshot before enumerating mutable source paths.
        # Its references, not the later live database, define the required bytes.
        members = [(n, p) for n, p in _members(root) if n != "private/ledger.sqlite"]
        if private_work:
            members.extend(_private_work_members(root))
        if snapshot:
            members.append(("private/ledger.sqlite", snapshot))
        if len(members) + 1 > MAX_MEMBERS:
            raise BackupError("member_limit_exceeded")
        paths = dict(members)
        originals, counts = _metadata(paths)
        staged = []
        for name, path in members:
            size = path.stat().st_size
            if size > MAX_MEMBER_BYTES:
                raise BackupError(f"{name}: larger than the archive member limit")
            digest = _sha256(path)
            if name.startswith("private/objects/") and name[16:] != digest:
                raise BackupError(f"{name}: stored object does not match its hash; intake integrity problem")
            files[name] = {"sha256": digest, "bytes": size}
            staged.append((name, path))
        _closure(files, originals, counts, has_metadata=bool(snapshot or paths.get("private/d1-export.json")))
        manifest = _manifest(files, counts, {"kind": "local", "root_name": root.name})
        manifest_bytes = json.dumps(manifest, indent=2, sort_keys=True).encode("utf-8") + b"\n"
        manifest["manifest_sha256"] = hashlib.sha256(manifest_bytes).hexdigest()
        def write_tar(tar_path):
            fd = os.open(tar_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as handle, tarfile.open(fileobj=handle, mode="w", format=tarfile.PAX_FORMAT) as tar:
                _add_bytes(tar, MANIFEST, manifest_bytes)
                for name, path in staged:
                    info = tar.gettarinfo(str(path), arcname=name)
                    info.mode = 0o600
                    info.uid = info.gid = 0
                    info.uname = info.gname = ""
                    with open(path, "rb") as source:
                        tar.addfile(info, source)
            # Detect source files changing between hashing and archive writing.
            verify(tar_path, expected_manifest_sha256=manifest["manifest_sha256"])

        if encrypt_to is not None:
            plain = Path(tmp) / "plain.tar"
            write_tar(plain)
            manifest["recipient"] = backup_crypt.encrypt(plain, out_path, encrypt_to)
            manifest["encrypted"] = True
        else:
            with _staged_archive(out_path) as partial:
                write_tar(partial)
                _publish_archive(partial, out_path)
    return manifest


def scheduled_name(now=None):
    return "deflock-backup-" + (now or datetime.now(timezone.utc)).astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + ".tar"


def export_into(root, folder, encrypt_to=None, now=None, private_work=False):
    """New timestamped archive in ``folder``, never overwriting; returns ``(name, manifest)``. ``backup: `` messages are whole lines."""
    folder, root = Path(folder), Path(root)
    mode = os.lstat(folder).st_mode if os.path.lexists(folder) else 0
    if stat.S_ISLNK(mode) or not stat.S_ISDIR(mode) or mode & 0o022:
        raise BackupError("backup: --into: must be an existing real folder that group and others cannot write")
    try:  # only an absent "backup"/"encrypt_to" means plain; anything supplied but invalid is refused, never ignored
        doc = json.loads((root / "campaign.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        doc = None
    cfg = doc.get("backup", {}) if isinstance(doc, dict) else None
    if not isinstance(cfg, dict) or not isinstance(cfg.get("encrypt_to", ""), str):
        raise BackupError('campaign.json backup.encrypt_to: campaign.json must be readable JSON and "backup" an object holding a key-file path')
    key = cfg.get("encrypt_to")
    if encrypt_to is None and key is not None:
        encrypt_to = root / key
        try:
            backup_crypt.recipient_ids(encrypt_to)
        except BackupError as exc:
            raise BackupError(f"campaign.json backup.encrypt_to: {exc}") from None
    name, lock = scheduled_name(now) + (".gpg" if encrypt_to else ""), folder / ".deflock-backup.lock"
    try:
        os.close(os.open(lock, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
    except FileExistsError:
        raise BackupError("another backup is running") from None
    try:
        if os.path.lexists(folder / name):
            raise BackupError(f"backup: {name} exists; not overwritten")
        return name, export(root, folder / name, encrypt_to=encrypt_to, private_work=private_work)
    finally:
        lock.unlink(missing_ok=True)


DIFF_NAME_CAP = 200


def diff(archive, root, expected_manifest_sha256=None, gnupg_home=None):
    """Names added/removed/changed in ``root`` since the backup; re-verifies first, writes nothing in ``root``.

    An encrypted archive is decrypted once into a private temp copy that the whole comparison uses and
    that is removed afterwards; its report carries ``encrypted: true`` (plain reports gain no key).
    """
    if backup_crypt.is_encrypted(archive):
        with backup_crypt.decrypted(archive, gnupg_home) as plain:
            try:
                result = _diff_tar(plain, root, expected_manifest_sha256)
            except tarfile.TarError:
                raise BackupError("invalid encrypted archive") from None
        result["encrypted"] = True
        return result
    return _diff_tar(archive, root, expected_manifest_sha256)


def _diff_tar(archive, root, expected_manifest_sha256=None):
    report = _verify_tar(archive, expected_manifest_sha256)
    with tarfile.open(archive, mode="r:") as tar:
        manifest = _read_manifest(tar)
    if manifest["manifest_sha256"] != report["manifest_sha256"]:
        raise BackupError("manifest_digest_mismatch: archive changed during diff")
    root = Path(root).resolve()
    if not (root / "campaign.json").is_file():
        raise BackupError("campaign.json not found; is this a campaign directory?")
    if (root / "private").is_symlink():
        raise BackupError("unsafe_private_directory: private must not be a symlink")
    with tempfile.TemporaryDirectory(prefix="deflock-diff-") as tmp:
        members = dict(_members(root))
        if any(_private_work_name(name) for name in manifest["files"]):
            members.update(_private_work_members(root))  # compare private work only against an archive that holds it
        ledger = root / "private" / "ledger.sqlite"
        if ledger.exists() or ledger.is_symlink():
            if not ledger.is_file() or ledger.is_symlink():
                raise BackupError("invalid_ledger: expected a regular non-symlink file")
            # Same rule as export: hash a consistent temp snapshot, never the live file.
            members["private/ledger.sqlite"] = _snapshot_ledger(ledger, tmp)
        live = {name: {"sha256": _sha256(path), "bytes": path.stat().st_size} for name, path in members.items()}
    old = manifest["files"]
    lists = {"added": sorted(set(live) - set(old)), "removed": sorted(set(old) - set(live)),
             "changed": sorted(n for n in set(old) & set(live)
                               if (old[n]["sha256"], old[n]["bytes"]) != (live[n]["sha256"], live[n]["bytes"]))}
    result = {"archive_created_at": manifest.get("created_at"), "current": not any(lists.values())}
    result.update({key: names[:DIFF_NAME_CAP] for key, names in lists.items()})
    result["unchanged"] = len(set(old) & set(live)) - len(lists["changed"])
    more = {key: len(names) - DIFF_NAME_CAP for key, names in lists.items() if len(names) > DIFF_NAME_CAP}
    if more:
        result["more"] = more
    return result


DRILL_STEPS = ("verify", "restore", "store_check", "doctor")


_ABS_PATH = re.compile(
    r"(?<![\w>.<])/[^\s'\"<>:;,)]+"          # POSIX absolute
    r"|(?<![\w])[A-Za-z]:[\\/][^\s'\"<>;,)]+"  # Windows drive
    r"|\\\\[^\s'\"<>;,)]+")                 # Windows UNC


def _drill_detail(exc, tmp, archive=None):
    """Failure text for a receipt: no absolute paths, no temp path, no member digests, bounded."""
    text = f"{type(exc).__name__}: {exc}".replace(tmp, "<copy>")
    if archive is not None:
        archive = Path(archive)
        for shown in {str(archive), str(archive.absolute()), str(archive.resolve())}:
            text = text.replace(shown, archive.name)
    text = _ABS_PATH.sub("<path>", text)
    return re.sub(r"[0-9a-fA-F]{64}", "<sha256>", text)[:300]


def drill(archive, expected_manifest_sha256=None, *, doctor=None, store_check=None, tmp_parent=None, gnupg_home=None):
    """Restore ``archive`` into a fresh temp dir, check the copy, remove it; returns a receipt.

    Only the archive is read: the source campaign directory is never opened. An encrypted archive is
    decrypted once into a private temp copy that every step uses and that is removed afterwards.
    """
    if store_check is None:
        from .store_check import check_store as store_check
    if doctor is None:
        from .cli import doctor_report as doctor
    archive = Path(archive)
    if not archive.is_file():
        raise BackupError(f"{archive.name}: archive not found")
    steps = []
    try:
        encrypted = backup_crypt.is_encrypted(archive)
    except OSError:  # unreadable: the verify step records it
        encrypted = False
    receipt = {"schema": "deflock-backup-drill-v1", "archive_name": archive.name,
               "encrypted": encrypted, "manifest_sha256": None,
               "created_at": None, "drilled_at": _now(), "engine_version": None, "files": None,
               "passed": False, "steps": steps}
    with tempfile.TemporaryDirectory(prefix="deflock-drill-", dir=tmp_parent) as tmp, contextlib.ExitStack() as stack:
        copy = Path(tmp) / "campaign"
        source = [archive]

        def run_verify():
            if receipt["encrypted"]:
                source[0] = stack.enter_context(backup_crypt.decrypted(archive, gnupg_home))
            report = verify(source[0], expected_manifest_sha256=expected_manifest_sha256)
            receipt.update({key: report[key] for key in ("manifest_sha256", "created_at", "engine_version", "files")})
            return f"{report['verified']} of {report['files']} files re-hashed"

        def run_store_check():
            count = len(store_check(copy)["problems"])
            return count == 0, f"{count} problem" + ("" if count == 1 else "s")

        def run_doctor():
            report = doctor(copy)
            return report.get("config_readable") is True, {
                "law_package_status": report.get("law_package_status"),
                "agencies_selected": report.get("agencies_selected")}

        actions = {"verify": lambda: (True, run_verify()),
                   "restore": lambda: (True, f"{restore(source[0], copy)['files']} files restored to a temp copy"),
                   "store_check": run_store_check, "doctor": run_doctor}
        for name in DRILL_STEPS:
            if steps and steps[-1]["ok"] is not True:
                steps.append({"step": name, "ok": None, "detail": "not run"})
                continue
            try:
                ok, detail = actions[name]()
            except Exception as exc:  # a drill records every failure instead of stopping
                ok, detail = False, _drill_detail(exc, tmp, archive)
            steps.append({"step": name, "ok": ok, "detail": detail})
    receipt["passed"] = all(step["ok"] is True for step in steps)
    return receipt


KEEP_LIMITS = {"keep_daily": 366, "keep_weekly": 260}


def keep_count(top):
    """argparse type for --keep-daily/--keep-weekly: an integer 0..top, else ValueError (exit 2)."""
    def count(text):
        if not 0 <= int(text) <= top:
            raise ValueError(f"must be 0-{top}")
        return int(text)
    return count


def _created(report):
    """The manifest's created_at as an aware UTC datetime; BackupError when it is not one."""
    try:
        when = datetime.fromisoformat(report["created_at"])
    except (TypeError, ValueError):
        when = None
    if when is None or when.tzinfo is None:
        raise BackupError("invalid_manifest: created_at is not an ISO time with a UTC offset")
    return when.astimezone(timezone.utc)


def list_archives(folder, keep_daily=None, keep_weekly=None, gnupg_home=None):
    """Re-verify every ``*.tar`` and ``*.tar.gpg`` directly in ``folder`` and name what a keep rule would keep; writes nothing."""
    folder = Path(folder)
    if folder.is_symlink() or not folder.is_dir():
        raise BackupError(f"{folder}: not a directory (a symlink is refused)")
    for key, value in (("keep_daily", keep_daily), ("keep_weekly", keep_weekly)):
        if value is not None and (type(value) is not int or not 0 <= value <= KEEP_LIMITS[key]):
            raise BackupError(f"{key} must be an integer 0-{KEEP_LIMITS[key]}")
    good, failed, skipped = [], [], []
    with os.scandir(folder) as entries:
        entries = sorted(entries, key=lambda entry: entry.name)
    for entry in entries:
        if not entry.name.lower().endswith((".tar", ".tar.gpg")):
            continue
        if entry.is_symlink():
            skipped.append({"name": entry.name, "reason": "symlink"})
            continue
        if not entry.is_file(follow_symlinks=False):
            continue
        item = {"name": entry.name, "encrypted": False, "bytes": entry.stat(follow_symlinks=False).st_size,
                "created_at": None, "manifest_sha256": None, "engine_version": None, "files": None}
        try:
            item["encrypted"] = backup_crypt.is_encrypted(entry.path)  # by content, not by file name
            report = verify(entry.path, gnupg_home=gnupg_home)
            when = _created(report)
        except (BackupError, tarfile.TarError, OSError, ValueError) as exc:
            failed.append(dict(item, verify="failed", reason=str(exc).replace(entry.path, entry.name)[:200]))
            continue
        item.update({key: report[key] for key in ("created_at", "manifest_sha256", "engine_version", "files")})
        good.append((when, dict(item, verify="ok")))
    good.sort(key=lambda pair: pair[0], reverse=True)  # stable: equal times stay in name order
    result: dict = {"archives": [item for _, item in good] + failed, "skipped": skipped}
    if keep_daily is None and keep_weekly is None:
        return result
    keep = set()
    for count, period in ((keep_daily, lambda when: when.date()), (keep_weekly, lambda when: when.isocalendar()[:2])):
        newest = {}
        for when, item in good:  # newest first, so the first archive seen in a period is its newest
            newest.setdefault(period(when), item["name"])
        keep.update(list(newest.values())[:count or 0])
    result["rule"] = {"keep_daily": keep_daily, "keep_weekly": keep_weekly,
                      "keep": [item["name"] for _, item in good if item["name"] in keep],
                      "would_not_keep": [item["name"] for _, item in good if item["name"] not in keep],
                      "failed_never_kept": [item["name"] for item in failed]}
    return result


def _safe_name(name):
    if not isinstance(name, str) or not name or name.startswith("/") or "\\" in name or "\x00" in name:
        return False
    parts = name.split("/")
    if any(part in ("", ".", "..") for part in parts):
        return False
    if ":" in parts[0] and len(parts[0]) >= 2 and parts[0][1] == ":":
        return False
    return True


def _archive_members(tar):
    members, seen = [], set()
    for member in tar:
        if len(members) >= MAX_MEMBERS:
            raise BackupError("member_limit_exceeded")
        if member.name in seen:
            raise BackupError(f"{member.name}: duplicate_member")
        seen.add(member.name)
        members.append(member)
    return members


def _supported_member_path(name):
    """True only for names the exporter can produce and restore can recreate (exact string match)."""
    if name in ("campaign.json", "private/ledger.sqlite", "private/d1-export.json") or _private_work_name(name):
        return True
    top, _, rest = name.partition("/")
    if top in INCLUDED_DIRS:
        return bool(rest)
    return name.startswith("private/objects/") and _valid_sha(name[len("private/objects/"):])


def _read_manifest(tar, members=None):
    members = _archive_members(tar) if members is None else members
    member = next((m for m in members if m.name == MANIFEST), None)
    if member is None:
        raise BackupError("manifest.json missing from archive") from None
    if not member.isfile() or member.size > 64 * 1024 * 1024:
        raise BackupError("manifest.json is not a regular file of sane size")
    raw = tar.extractfile(member).read()
    manifest = _unique_json(raw, "invalid_manifest")
    if not isinstance(manifest, dict) or type(manifest.get("schema_version")) is not int \
            or manifest["schema_version"] != SCHEMA_VERSION \
            or not isinstance(manifest.get("files"), dict):
        raise BackupError("invalid_manifest: unsupported shape")
    files = manifest["files"]
    if len(files) + 1 > MAX_MEMBERS:
        raise BackupError("member_limit_exceeded")
    for name, entry in files.items():
        if not _safe_name(name) or name == MANIFEST:
            raise BackupError("invalid_manifest: unsafe_member_name")
        if not isinstance(entry, dict) or not _valid_sha(entry.get("sha256")) or not _valid_size(entry.get("bytes")):
            raise BackupError(f"{name}: invalid_manifest entry")
        if name.startswith("private/objects/") and (not _valid_sha(name[16:]) or entry["sha256"] != name[16:]):
            raise BackupError(f"{name}: object_hash_mismatch")
        if any(parent.as_posix() in files for parent in Path(name).parents if parent != Path(".")):
            raise BackupError("invalid_manifest: conflicting_member_paths")
    for name in files:
        if not _supported_member_path(name):
            raise BackupError("invalid_manifest: unsupported_member_path")
    if "campaign.json" not in files:
        raise BackupError("invalid_manifest: campaign.json missing")
    counts = manifest.get("counts")
    if not isinstance(counts, dict) or not {"files", "bytes", "objects", "receipts"} <= counts.keys() \
            or any(type(value) is not int or value < 0 for value in counts.values()):
        raise BackupError("invalid_manifest: invalid counts")
    if counts["files"] != len(files) or counts["bytes"] != sum(e["bytes"] for e in files.values()):
        raise BackupError("manifest.json: count_mismatch")
    source = manifest.get("source")
    if not isinstance(source, dict) or source.get("kind") not in ("local", "hosted"):
        raise BackupError("invalid_manifest: invalid source")
    if source["kind"] == "hosted" and "private/d1-export.json" not in files:
        raise BackupError("missing_metadata: hosted archive requires D1 export")
    manifest["manifest_sha256"] = hashlib.sha256(raw).hexdigest()
    return manifest


def _check_member(member, expected):
    if not _safe_name(member.name):
        return "unsafe_member_name"
    if member.islnk() or member.issym() or member.isdev() or member.isfifo():
        return "unsafe_member_type"
    if not member.isfile():
        return "unsafe_member_type"
    if member.size < 0 or member.size > MAX_MEMBER_BYTES:
        return "member_size_limit_exceeded"
    if member.name == MANIFEST:
        return None
    if member.name not in expected:
        return "not_in_manifest"
    if member.size != expected[member.name]["bytes"]:
        return "size_mismatch"
    return None


def verify(path, expected_manifest_sha256=None, gnupg_home=None):
    """Verify a plain or OpenPGP-encrypted archive (decrypted with the organizer's key into a temp copy)."""
    if backup_crypt.is_encrypted(path):
        with backup_crypt.decrypted(path, gnupg_home) as plain:
            return dict(_verify_tar(plain, expected_manifest_sha256), path=str(Path(path)), encrypted=True)
    return _verify_tar(path, expected_manifest_sha256)


def _verify_tar(path, expected_manifest_sha256=None):
    """Re-hash every member against the manifest. Returns a report; raises on any problem.

    With ``expected_manifest_sha256`` (recorded out of band at export time) a
    rewritten manifest is detected too; without it this is an integrity check.
    """
    path = Path(path)
    problems = []
    with tarfile.open(path, mode="r:") as tar:
        members = _archive_members(tar)
        manifest = _read_manifest(tar, members)
        if expected_manifest_sha256 and manifest["manifest_sha256"] != expected_manifest_sha256.strip().lower():
            problems.append({"member": MANIFEST, "problem": "manifest_digest_mismatch"})
        expected = manifest["files"]
        seen = set()
        bad = set()
        for member in members:
            problem = _check_member(member, expected)
            if problem:
                problems.append({"member": member.name, "problem": problem})
                if problem == "size_mismatch":
                    # the member is present, just wrong: report once, not also as missing
                    seen.add(member.name)
                    bad.add(member.name)
                continue
            if not member.isfile() or member.name == MANIFEST:
                continue
            seen.add(member.name)
            digest = hashlib.sha256()
            source = tar.extractfile(member)
            for chunk in iter(lambda: source.read(1024 * 1024), b""):
                digest.update(chunk)
            if digest.hexdigest() != expected[member.name]["sha256"]:
                problems.append({"member": member.name, "problem": "hash_mismatch"})
                bad.add(member.name)
        for name in sorted(set(expected) - seen):
            problems.append({"member": name, "problem": "missing_member"})
        if not problems:
            with tempfile.TemporaryDirectory(prefix="deflock-verify-") as tmp:
                paths = {}
                for member in members:
                    if member.name in ("private/ledger.sqlite", "private/d1-export.json"):
                        target = Path(tmp) / Path(member.name).name
                        with tar.extractfile(member) as incoming, target.open("xb") as outgoing:
                            shutil.copyfileobj(incoming, outgoing)
                        paths[member.name] = target
                originals, counts = _metadata(paths)
                _closure(expected, originals, counts, manifest["counts"], has_metadata=bool(paths))
    report = {"path": str(path), "ok": not problems, "files": len(expected), "verified": len(seen - bad), "problems": problems,
        "manifest_sha256": manifest["manifest_sha256"],
        "engine_version": manifest.get("engine_version"), "created_at": manifest.get("created_at"),
        "counts": manifest.get("counts", {})}
    if problems:
        raise BackupError("verification failed: " + "; ".join(f"{p['member']}: {p['problem']}" for p in problems[:10]))
    return report


def restore(path, root, gnupg_home=None):
    """Restore a plain or OpenPGP-encrypted archive (decrypted into a temp copy first)."""
    if backup_crypt.is_encrypted(path):
        with backup_crypt.decrypted(path, gnupg_home) as plain:
            return dict(_restore_tar(plain, root), path=str(Path(path)), encrypted=True)
    return _restore_tar(path, root)


_TARGET_CHANGED_VERIFY = "restore target changed during verification; nothing restored"
_TARGET_CHANGED_RESTORE = "restore target changed during restore; refusing unowned entries"
_O_CLOEXEC = getattr(os, "O_CLOEXEC", 0)
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_DIR_FLAGS = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | _O_NOFOLLOW | _O_CLOEXEC
_FILE_READ_FLAGS = os.O_RDONLY | _O_NOFOLLOW | _O_CLOEXEC
_FILE_NEW_FLAGS = os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_NOFOLLOW | _O_CLOEXEC


_DIR_FD_OPS = all(func in os.supports_dir_fd for func in (os.open, os.mkdir, os.stat, os.unlink, os.rmdir))


def _identity(st):
    return (st.st_dev, st.st_ino)


class _RestoreTarget:
    """Ownership ledger for one restore: it creates, checks and removes only its own entries.

    The caller's directory is captured with lstat (absent, or a real empty directory with its
    inode and mode) and revalidated after verification. Everything extracted is created
    exclusively through descriptors held on the owned directories, and its inode is recorded
    right away, so rollback removes an entry only while it is still the inode this restore
    created. Nothing is ever deleted recursively and a caller-existing root is never removed.
    """

    def __init__(self, root):
        if not _DIR_FD_OPS:
            raise BackupError("restore needs directory-relative file operations, which this platform lacks")
        self.root = Path(root)
        self.ident = None   # captured inode of an existing empty root; None when it is absent
        self.mode = None
        try:
            st = os.lstat(self.root)
        except (FileNotFoundError, NotADirectoryError):
            st = None
        if st is not None:
            if stat.S_ISLNK(st.st_mode):
                raise BackupError("restore target must not be a symlink")
            if not stat.S_ISDIR(st.st_mode) or os.listdir(self.root):
                raise BackupError(f"{self.root} is not an empty directory; restore refuses to overwrite")
            self.ident, self.mode = _identity(st), stat.S_IMODE(st.st_mode)
        self.root_created = False
        self.mode_changed = False
        self.rootfd = None
        self.dirs = {}       # relative directory ("" is the root) -> descriptor held open
        self.owned = []      # (relative path, "file" | "dir", identity) in creation order
        self.files = {}      # relative file path -> identity
        self.parents = []    # (path, identity) of missing ancestors this restore created

    def begin(self):
        """Revalidate the captured state after verification, then take the root."""
        if self.ident is None:
            self._create_root()
        else:
            self._open_root()
        self.dirs[""] = self.rootfd

    def _create_root(self):
        if os.path.lexists(self.root):
            raise BackupError(_TARGET_CHANGED_VERIFY)
        missing = []
        probe = self.root.parent
        while probe != probe.parent and not os.path.lexists(probe):
            missing.append(probe)
            probe = probe.parent
        for path in reversed(missing):
            try:
                os.mkdir(path)
            except FileExistsError:
                if not os.path.isdir(path):
                    raise
                continue   # a directory that arrived meanwhile is an existing ancestor, not ours
            self.parents.append((path, _identity(os.lstat(path))))
        try:
            os.mkdir(self.root, 0o700)
        except FileExistsError:
            raise BackupError(_TARGET_CHANGED_VERIFY) from None
        self.root_created = True
        self.ident = _identity(os.lstat(self.root))
        fd = self._open_dir(self.root, _TARGET_CHANGED_RESTORE)
        try:
            if _identity(os.fstat(fd)) != self.ident:
                raise BackupError(_TARGET_CHANGED_RESTORE)
            os.fchmod(fd, 0o700)
        except BaseException:
            os.close(fd)
            raise
        self.rootfd = fd

    def _open_root(self):
        try:
            same = _identity(os.lstat(self.root)) == self.ident
        except OSError:
            same = False
        if not same:
            raise BackupError(_TARGET_CHANGED_VERIFY)
        fd = self._open_dir(self.root, _TARGET_CHANGED_VERIFY)
        try:
            if _identity(os.fstat(fd)) != self.ident or os.listdir(fd):
                raise BackupError(_TARGET_CHANGED_VERIFY)
        except BaseException:
            os.close(fd)
            raise
        self.rootfd = fd
        self.mode_changed = True
        os.fchmod(fd, 0o700)

    def _open_dir(self, name, message, dir_fd=None):
        try:
            return os.open(name, _DIR_FLAGS, dir_fd=dir_fd)
        except OSError:
            raise BackupError(message) from None

    def ensure_dir(self, rel):
        """Descriptor of an owned directory, creating it exclusively when it is new."""
        if rel in self.dirs:
            return self.dirs[rel]
        parent, _, leaf = rel.rpartition("/")
        parent_fd = self.ensure_dir(parent)
        try:
            os.mkdir(leaf, 0o700, dir_fd=parent_fd)
        except FileExistsError:
            raise BackupError(_TARGET_CHANGED_RESTORE) from None
        try:
            ident = _identity(os.stat(leaf, dir_fd=parent_fd, follow_symlinks=False))
        except OSError:
            raise BackupError(_TARGET_CHANGED_RESTORE) from None
        self.owned.append((rel, "dir", ident))
        fd = self._open_dir(leaf, _TARGET_CHANGED_RESTORE, dir_fd=parent_fd)
        try:
            if _identity(os.fstat(fd)) != ident:
                raise BackupError(_TARGET_CHANGED_RESTORE)
            os.fchmod(fd, 0o700)
        except BaseException:
            os.close(fd)
            raise
        self.dirs[rel] = fd
        return fd

    def write_file(self, rel, source):
        parent, _, leaf = rel.rpartition("/")
        parent_fd = self.ensure_dir(parent)
        try:
            fd = os.open(leaf, _FILE_NEW_FLAGS, 0o600, dir_fd=parent_fd)
        except FileExistsError:
            raise BackupError(_TARGET_CHANGED_RESTORE) from None
        try:
            ident = _identity(os.fstat(fd))
            self.owned.append((rel, "file", ident))
            self.files[rel] = ident
            handle = os.fdopen(fd, "wb")
        except BaseException:
            os.close(fd)
            raise
        with handle:
            shutil.copyfileobj(source, handle)
            os.fchmod(handle.fileno(), 0o600)

    def _owned_stat(self, rel):
        parent, _, leaf = rel.rpartition("/")
        try:
            return os.stat(leaf, dir_fd=self.dirs[parent], follow_symlinks=False)
        except (KeyError, OSError):
            return None

    def reverify(self, files):
        """Re-hash the owned files through their own directory descriptors."""
        mismatches = []
        for name, entry in files.items():
            if name not in self.files:
                mismatches.append(name)
                continue
            parent, _, leaf = name.rpartition("/")
            try:
                fd = os.open(leaf, _FILE_READ_FLAGS, dir_fd=self.dirs[parent])
            except (KeyError, OSError):
                raise BackupError(_TARGET_CHANGED_RESTORE) from None
            with os.fdopen(fd, "rb") as handle:
                st = os.fstat(handle.fileno())
                if _identity(st) != self.files[name]:
                    raise BackupError(_TARGET_CHANGED_RESTORE)
                digest = hashlib.sha256()
                for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                    digest.update(chunk)
            if st.st_size != entry["bytes"] or digest.hexdigest() != entry["sha256"]:
                mismatches.append(name)
            elif stat.S_IMODE(st.st_mode) != 0o600:
                mismatches.append(name + " (mode)")
        return mismatches

    def check_root(self):
        """The path must still lead to the directory this restore is filling."""
        try:
            same = _identity(os.lstat(self.root)) == self.ident
        except OSError:
            same = False
        if not same:
            raise BackupError(_TARGET_CHANGED_RESTORE)

    def finish(self):
        """Refuse to report success unless the tree holds exactly the entries this restore made."""
        self.check_root()
        children = {}
        for rel, _kind, _ident in self.owned:
            parent, _, leaf = rel.rpartition("/")
            children.setdefault(parent, set()).add(leaf)
        for rel, fd in self.dirs.items():
            if set(os.listdir(fd)) != children.get(rel, set()):
                raise BackupError(_TARGET_CHANGED_RESTORE)
        for rel, kind, ident in self.owned:
            st = self._owned_stat(rel)
            wanted = stat.S_ISREG if kind == "file" else stat.S_ISDIR
            if st is None or _identity(st) != ident or not wanted(st.st_mode):
                raise BackupError(_TARGET_CHANGED_RESTORE)

    def rollback(self):
        """Best-effort cleanup of owned entries only; never masks the original exception."""
        for rel, kind, ident in reversed(self.owned):
            try:
                st = self._owned_stat(rel)
                if st is None or _identity(st) != ident:
                    continue
                parent, _, leaf = rel.rpartition("/")
                if kind == "file" and stat.S_ISREG(st.st_mode):
                    os.unlink(leaf, dir_fd=self.dirs[parent])
                elif kind == "dir" and stat.S_ISDIR(st.st_mode):
                    os.rmdir(leaf, dir_fd=self.dirs[parent])
            except OSError:
                pass
        if self.mode_changed and self.rootfd is not None:
            try:
                os.fchmod(self.rootfd, self.mode)
            except OSError:
                pass
        removable = [(self.root, self.ident)] if self.root_created else []
        for path, ident in removable + list(reversed(self.parents)):
            try:
                if _identity(os.lstat(path)) == ident:
                    os.rmdir(path)
            except OSError:
                pass

    def close(self):
        for fd in self.dirs.values():
            with contextlib.suppress(OSError):
                os.close(fd)
        if self.rootfd is not None and self.dirs.get("") != self.rootfd:
            with contextlib.suppress(OSError):
                os.close(self.rootfd)
        self.dirs.clear()
        self.rootfd = None


def _restore_tar(path, root):
    """Extract into an absent or empty ``root`` with private modes, then re-verify on disk.

    The target state is captured first and revalidated once verification has finished; every
    entry is created exclusively and recorded, and a failure removes only what this restore
    created (see ``_RestoreTarget``).
    """
    path = Path(path)
    root = Path(root)
    target = _RestoreTarget(root)
    report = verify(path)
    try:
        target.begin()
        with tarfile.open(path, mode="r:") as tar:
            members = _archive_members(tar)
            manifest = _read_manifest(tar, members)
            if manifest["manifest_sha256"] != report["manifest_sha256"]:
                raise BackupError("manifest_digest_mismatch: archive changed before restore")
            for member in members:
                problem = _check_member(member, manifest["files"])
                if problem:
                    raise BackupError(f"{member.name}: {problem}")
            for member in members:
                if not member.isfile() or member.name == MANIFEST:
                    continue
                target.write_file("/".join(Path(member.name).parts), tar.extractfile(member))
        target.ensure_dir("private")
        mismatches = target.reverify(manifest["files"])
        if mismatches:
            raise BackupError("restored files failed re-verification: " + ", ".join(mismatches[:10]))
        target.check_root()
        paths = {name: root / name for name in manifest["files"]
                 if name in ("private/ledger.sqlite", "private/d1-export.json")}
        originals, counts = _metadata(paths)
        _closure(manifest["files"], originals, counts, manifest["counts"], has_metadata=bool(paths))
        target.finish()
    except BaseException:
        target.rollback()
        raise
    finally:
        target.close()
    report["restored_to"] = str(root)
    return report


# --- hosted campaign ---------------------------------------------------------

EXPORT_PATH = "/api/runner/export.json"
ORIGINAL_PATH = "/api/runner/originals/{sha256}"


def export_hosted(client, out_path):
    """Archive a hosted campaign through the workspace runner API; returns the manifest."""
    out_path = Path(out_path)
    if os.path.lexists(out_path):
        raise BackupError(f"{out_path} exists; choose a new file name")
    raw = client.get(EXPORT_PATH)
    if not isinstance(raw, bytes) or len(raw) > MAX_MEMBER_BYTES:
        raise BackupError("invalid_d1_export: export must be bounded bytes")
    export_doc = _unique_json(raw, "invalid_d1_export")
    originals, counts = _hosted_metadata(export_doc)
    rows = export_doc["rows"]
    campaign = rows["campaign"][0]
    campaign_json = json.dumps({
        "schema_version": 1, "name": campaign.get("name"), "county": campaign.get("county_name"),
        "state": str(campaign.get("jurisdiction", "us-xx")).split("-")[-1].upper(), "country": "US",
        "jurisdiction_verified": False, "law_package_status": campaign.get("law_package_status", "unreviewed"),
        "external_sends": campaign.get("external_sends", "disabled"), "publication": "manual",
        "newsletter": {"mode": "not_configured"}, "hosted_campaign_id": campaign.get("campaign_id"),
    }, indent=2, sort_keys=True).encode("utf-8") + b"\n"
    canonical_export = json.dumps(export_doc, indent=None, sort_keys=True, separators=(",", ":")).encode("utf-8") + b"\n"
    members = [("campaign.json", campaign_json), ("private/d1-export.json", canonical_export)]
    if len(originals) + len(members) + 1 > MAX_MEMBERS:
        raise BackupError("member_limit_exceeded")
    files = {}
    with _staged_archive(out_path) as partial:
        fd = os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as handle, tarfile.open(fileobj=handle, mode="w", format=tarfile.PAX_FORMAT) as tar:
            # Manifest is written last in memory but must be first in the archive for
            # streaming verification, so members are buffered to a spool file.
            with tempfile.TemporaryDirectory(prefix="deflock-hosted-") as tmp:
                staged = []
                for name, data in members:
                    if len(data) > MAX_MEMBER_BYTES:
                        raise BackupError(f"{name}: member_size_limit_exceeded")
                    files[name] = {"sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)}
                    staged.append((name, data))
                for sha, size in originals.items():
                    data = client.get(ORIGINAL_PATH.format(sha256=sha))
                    if hashlib.sha256(data).hexdigest() != sha:
                        raise BackupError(f"original {sha[:16]} did not match its hash when fetched; backup stopped")
                    if len(data) != size:
                        raise BackupError(f"original {sha}: object_size_mismatch")
                    spool = Path(tmp) / sha
                    spool.write_bytes(data)
                    files["private/objects/" + sha] = {"sha256": sha, "bytes": len(data)}
                    staged.append(("private/objects/" + sha, spool))
                _closure(files, originals, counts, has_metadata=True)
                manifest = _manifest(files, counts, {"kind": "hosted", "campaign_id": campaign.get("campaign_id"),
                                                     "exported_at": export_doc.get("exported_at")})
                manifest_bytes = json.dumps(manifest, indent=2, sort_keys=True).encode("utf-8") + b"\n"
                manifest["manifest_sha256"] = hashlib.sha256(manifest_bytes).hexdigest()
                _add_bytes(tar, MANIFEST, manifest_bytes)
                for name, item in staged:
                    if isinstance(item, bytes):
                        _add_bytes(tar, name, item)
                    else:
                        info = tar.gettarinfo(str(item), arcname=name)
                        info.mode = 0o600
                        info.uid = info.gid = 0
                        info.uname = info.gname = ""
                        with open(item, "rb") as source:
                            tar.addfile(info, source)
        verify(partial, expected_manifest_sha256=manifest["manifest_sha256"])
        _publish_archive(partial, out_path)
    return manifest
