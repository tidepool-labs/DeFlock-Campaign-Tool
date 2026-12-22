"""Verified local PDF/XLSX/CSV acquisition. No fabricated mail or origin claims."""
from contextlib import suppress
import csv
import ctypes
from datetime import date
import errno
import hashlib
import io
import json
import os
from pathlib import Path
import re
import stat
import tempfile
from urllib.parse import urlsplit
import zipfile
from . import folder

CSV_LIMIT = 2 * 1024 * 1024
RELEASE_FILE = "public-releases.json"
MAX_REPLY = 256 * 1024
MAX_BOARD = 64 * 1024 * 1024
JOB = re.compile(r"[0-9a-f]{32}")
EXPECTED_HELDS = frozenset({"decoder_needed", "unsupported_rfc822_part", "ambiguous_inline_body_part", "ambiguous_inline_text_part"})
MAIL_CODES = frozenset({
    "invalid_mime_content_type",
    "invalid_related_container",
    "ambiguous_related_content_id",
    "invalid_related_content_id",
    "invalid_related_start",
    "missing_related_root",
    "related_root_type_mismatch",
    "invalid_multipart_disposition",
    "unsupported_attached_multipart_part",
    "invalid_mime_container",
    "invalid_leaf_disposition",
    "empty_message", "message_size_limit", "invalid_identity_numbers", "export_identity_conflict",
    "part_payload_mismatch", "export_scope_mismatch", "attachment_occurrence_missing", "receipt_changed",
    "mime_part_limit", "mime_payload_size_limit", "invalid_eml", "receipt_size_limit",
    "receipt_total_size_limit", "attachment_count_limit", "invalid_receipt_file", "incomplete_receipt",
    "invalid_receipt_bytes", "invalid_eml_bytes", "existing_blob_invalid", "new_blob_cleanup_failed",
    "mail_delta_io_or_ledger_error", "missing_output", "unsafe_output_path", "output_not_owner_only",
    "unsafe_output_type", "invalid_source_path", "source_path_escape", "source_is_output",
    "invalid_sha256", "invalid_account", "invalid_folder", "invalid_uidvalidity", "invalid_uid",
}) | EXPECTED_HELDS
INTAKE_CODES = frozenset({"imap_fetch_failed", "imap_fetch_empty", "message_size_limit"})


class Rejected(Exception):
    """Fixed-state rejection, never carrying private input text."""


def require(condition):
    if not condition:
        raise Rejected()


def encoded(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def _pairs(items):
    result = {}
    for key, value in items:
        require(key not in result)
        result[key] = value
    return result


def decoded(raw, limit=MAX_REPLY):
    require(len(raw) <= limit)
    return json.loads(raw, object_pairs_hook=_pairs,
                      parse_constant=lambda _: (_ for _ in ()).throw(Rejected()))


def _absolute(path):
    require(isinstance(path, str) and len(path) <= 4096 and path.startswith("/"))
    parts = path.split("/")[1:]
    require(parts and all(part not in ("", ".", "..") for part in parts)
            and not any(ord(character) < 32 for character in path))
    return parts


def _fingerprint(value):
    return (value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns, value.st_ctime_ns)


class PrivateDir:
    """No symlinks, trusted non-writable parents, pinned owner-only final directory."""
    def __init__(self, path, *, private=True):
        self.path = os.fspath(path)
        parts = [] if self.path == "/" and not private else _absolute(self.path)
        fd = os.open("/", os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            value = os.fstat(fd)
            for part in parts:
                new = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                              dir_fd=fd)
                os.close(fd)
                fd = new
                value = os.fstat(fd)
                require(value.st_uid in (0, os.getuid()) and not value.st_mode & 0o022)
            value = os.fstat(fd)
            if private:
                require(value.st_uid == os.getuid() and stat.S_IMODE(value.st_mode) == 0o700)
            self.fd, self.private = fd, private
            self.inode = (value.st_dev, value.st_ino)
        except BaseException:
            os.close(fd)
            raise

    def check(self):
        value = os.fstat(self.fd)
        named = os.stat(self.path, follow_symlinks=False)
        require(stat.S_ISDIR(named.st_mode) and (named.st_dev, named.st_ino) == self.inode
                and value.st_uid in (0, os.getuid()) and not value.st_mode & 0o022)
        if self.private:
            require(value.st_uid == os.getuid() and stat.S_IMODE(value.st_mode) == 0o700)

    def open_file(self, name, *, create=False):
        self.check()
        require("/" not in name and name not in ("", ".", ".."))
        flags = os.O_RDWR if create else os.O_RDONLY
        flags |= os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
        if create:
            flags |= os.O_CREAT
        fd = os.open(name, flags, 0o600, dir_fd=self.fd)
        try:
            value = os.fstat(fd)
            require(stat.S_ISREG(value.st_mode) and value.st_uid == os.getuid()
                    and value.st_nlink == 1 and stat.S_IMODE(value.st_mode) == 0o600)
            return fd
        except BaseException:
            os.close(fd)
            raise

    def read(self, name, limit=MAX_REPLY):
        fd = self.open_file(name)
        try:
            before = os.fstat(fd)
            require(before.st_size <= limit)
            raw = os.read(fd, limit + 1)
            require(len(raw) == before.st_size and _fingerprint(before) == _fingerprint(os.fstat(fd)))
            return raw, _fingerprint(before)
        finally:
            os.close(fd)

    def write(self, name, raw, *, fresh=False):
        self.check()
        require("/" not in name and name not in ("", ".", "..") and len(raw) <= MAX_BOARD)
        temporary = ".atomic-" + os.urandom(16).hex()
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                     0o600, dir_fd=self.fd)
        try:
            os.fchmod(fd, 0o600)
            view = memoryview(raw)
            while view:
                written = os.write(fd, view)
                require(written > 0)
                view = view[written:]
            os.fsync(fd)
            if fresh:
                os.link(temporary, name, src_dir_fd=self.fd, dst_dir_fd=self.fd, follow_symlinks=False)
            else:
                # Refuse non-owner, symlink, hardlinked or malformed replacement targets.
                try:
                    old = self.open_file(name)
                except FileNotFoundError:
                    os.link(temporary, name, src_dir_fd=self.fd, dst_dir_fd=self.fd, follow_symlinks=False)
                else:
                    os.close(old)
                    os.replace(temporary, name, src_dir_fd=self.fd, dst_dir_fd=self.fd)
            os.fsync(self.fd)
        finally:
            os.close(fd)
            try:
                os.unlink(temporary, dir_fd=self.fd)
            except FileNotFoundError:
                pass  # os.replace already consumed this temporary name.

    def child(self, name, *, fresh=False):
        require(JOB.fullmatch(name) is not None)
        if fresh:
            self.check()
            os.mkdir(name, 0o700, dir_fd=self.fd)
            os.fsync(self.fd)
        return PrivateDir(self.path + "/" + name)

    def close(self):
        os.close(self.fd)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


def fixed_code(error):
    from . import imap_intake, mail_delta
    allowed = MAIL_CODES if type(error) is mail_delta.Rejected else INTAKE_CODES if type(error) is imap_intake.IntakeError else ()
    if len(error.args) == 1 and type(error.args[0]) is str and error.args[0] in allowed:
        return error.args[0]
    return "fetch_or_preserve_failed"


def identity_digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _validate_public_release(value):
    require(type(value) is dict and set(value) == {"agency_id", "source_url", "released_on"})
    agency, url, day = (value[k] for k in ("agency_id", "source_url", "released_on"))
    require(isinstance(agency, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}", agency))
    if not isinstance(url, str) or not isinstance(day, str):
        raise Rejected()
    require(0 < len(url) <= 2048 and url.isascii()
            and not any(ord(c) <= 32 or ord(c) == 127 or c == "\\" for c in url))
    require(re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", day))
    try:
        date.fromisoformat(day)
        parsed = urlsplit(url)
        require(parsed.scheme in ("http", "https") and parsed.hostname and parsed.username is None
                and (parsed.port is None or parsed.port > 0))
    except ValueError:
        raise Rejected() from None


def snapshot(path, *, expected=None, readonly=False, prior=None):
    """Bounded flat owner-only document snapshot; no format parsing or callbacks."""
    entries, signatures, total, metadata_size = [], [], 0, 0
    releases = {}
    with PrivateDir(path) as directory:
        before = _fingerprint(os.fstat(directory.fd))
        if readonly:
            require(bool(os.fstatvfs(directory.fd).f_flag & os.ST_RDONLY))
        names = sorted(os.listdir(directory.fd))
        require(len(names) - (RELEASE_FILE in names) <= 200)
        for name in names:
            suffix = Path(name).suffix.lower()
            metadata = name == RELEASE_FILE
            require(metadata or (suffix in {".pdf", ".xlsx", ".csv"} and len(name) <= 255
                                 and not any(ord(c) < 32 for c in name)))
            fd = directory.open_file(name)
            try:
                value = os.fstat(fd)
                require(0 < value.st_size <= (CSV_LIMIT if metadata or suffix == ".csv" else 64 * 1024 * 1024))
                if metadata:
                    metadata_size = value.st_size
                else:
                    total += value.st_size
                require(total + metadata_size <= 256 * 1024 * 1024)
                if readonly:
                    require(bool(os.fstatvfs(fd).f_flag & os.ST_RDONLY))
                signatures.append((name, _fingerprint(value)))
                if prior is None and metadata:
                    raw = os.read(fd, value.st_size + 1)
                    require(len(raw) == value.st_size)
                    try:
                        releases = decoded(raw, CSV_LIMIT)
                    except (ValueError, RecursionError):
                        raise Rejected() from None
                    require(type(releases) is dict and set(releases) <= set(names) - {RELEASE_FILE})
                    for release in releases.values():
                        _validate_public_release(release)
                elif prior is None:
                    hasher, consumed = hashlib.sha256(), 0
                    while True:
                        chunk = os.read(fd, min(1024 * 1024, value.st_size - consumed + 1))
                        if not chunk:
                            break
                        consumed += len(chunk)
                        require(consumed <= value.st_size)
                        hasher.update(chunk)
                    require(consumed == value.st_size)
                    entries.append({"name": name, "bytes": consumed, "sha256": hasher.hexdigest()})
                require(_fingerprint(value) == _fingerprint(os.fstat(fd)))
            finally:
                os.close(fd)
        directory.check()
        require(before == _fingerprint(os.fstat(directory.fd)))
    signature = (before, tuple(signatures))
    if prior is not None:
        require(signature == prior["signature"])
        result = prior
    else:
        for entry in entries:
            if entry["name"] in releases:
                entry["public_release"] = releases[entry["name"]]
        result = {"sha256": digest(encoded(entries)), "documents": len(entries), "entries": entries,
                  "bytes": total, "signature": signature}
    require(expected is None or result["sha256"] == expected)
    return result



def read_entry(path, manifest, entry):
    require(entry in manifest["entries"])
    with PrivateDir(path) as directory:
        require(_fingerprint(os.fstat(directory.fd)) == manifest["signature"][0])
        signatures = dict(manifest["signature"][1])
        if RELEASE_FILE in signatures:
            require(_fingerprint(os.stat(RELEASE_FILE, dir_fd=directory.fd, follow_symlinks=False))
                    == signatures[RELEASE_FILE])
        fd = directory.open_file(entry["name"])
        try:
            before = os.fstat(fd)
            require(bool(os.fstatvfs(fd).f_flag & os.ST_RDONLY))
            expected = signatures[entry["name"]]
            require(_fingerprint(before) == expected)
            chunks, consumed = [], 0
            while True:
                chunk = os.read(fd, min(1024 * 1024, entry["bytes"] - consumed + 1))
                if not chunk:
                    break
                consumed += len(chunk)
                require(consumed <= entry["bytes"])
                chunks.append(chunk)
            raw = b"".join(chunks)
            require(consumed == entry["bytes"] and digest(raw) == entry["sha256"])
            require(_fingerprint(os.fstat(fd)) == expected)
            require(_fingerprint(os.stat(entry["name"], dir_fd=directory.fd, follow_symlinks=False)) == expected)
            if RELEASE_FILE in signatures:
                require(_fingerprint(os.stat(RELEASE_FILE, dir_fd=directory.fd, follow_symlinks=False))
                        == signatures[RELEASE_FILE])
            directory.check()
            require(_fingerprint(os.fstat(directory.fd)) == manifest["signature"][0])
            return raw
        finally:
            os.close(fd)


def _csv_table(raw):
    """Check a bounded UTF-8 table. Treat cells as opaque strings, even formulas."""
    if len(raw) > CSV_LIMIT or b"\x00" in raw:
        return False
    try:
        reader = csv.reader(io.StringIO(raw.decode("utf-8-sig"), newline=""), strict=True)
        header = next(reader, [])
        if not 2 <= len(header) <= 128:
            return False
        names = {value.strip().casefold() for value in header}
        if "" in names or len(names) != len(header) or max(map(len, header)) > 1024:
            return False
        count = 0
        for count, row in enumerate(reader, 1):
            if (count > 50000 or count * len(header) > 250000
                    or len(row) != len(header) or max(map(len, row)) > 65536):
                return False
        return count > 0
    except (csv.Error, UnicodeDecodeError):
        return False


def inspect_format(name, raw):
    suffix = Path(name).suffix.lower()
    if suffix == ".csv" and _csv_table(raw):
        return "csv"
    if suffix == ".pdf" and raw.startswith(b"%PDF-"):
        return "pdf"
    if suffix != ".xlsx" or not raw.startswith(b"PK"):
        raise ValueError("document_format_invalid")
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        items = archive.infolist()
        names = [item.filename for item in items]
        require(len(items) <= 10000 and len(set(names)) == len(names)
                and {"[Content_Types].xml", "xl/workbook.xml"} <= set(names))
        require(sum(item.file_size for item in items) <= 256 * 1024 * 1024)
        for item in items:
            require(not item.flag_bits & 1 and item.file_size <= 64 * 1024 * 1024
                    and item.file_size <= max(1, item.compress_size) * 1000
                    and not item.filename.startswith("/")
                    and "\\" not in item.filename
                    and all(part not in (".", "..") for part in item.filename.split("/")))
    return "xlsx"


def capture(output, path, manifest, entry):
    if "public_release" in entry:
        _validate_public_release(entry["public_release"])
    raw = read_entry(path, manifest, entry)
    output = Path(output)
    fd, temporary = tempfile.mkstemp(prefix=".document-", dir=output)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        folder.seal_blob(temporary, entry["sha256"], output)
    finally:
        Path(temporary).unlink(missing_ok=True)
    # Invalid formats still retain exact CAS bytes, but receive no accepted stage.
    form = inspect_format(entry["name"], raw)
    source = {"schema": "document-drop-source-v1", "root": str(Path(path).absolute()),
              "name": entry["name"], "manifest_sha256": manifest["sha256"]}
    receipt = {"schema": "document-drop-receipt-v1", "source": source,
               "sha256": entry["sha256"], "bytes": entry["bytes"], "form": form,
               "source_stat": dict(manifest["signature"][1])[entry["name"]]}
    if "public_release" in entry:
        receipt["public_release"] = entry["public_release"]
    body = encoded(receipt)
    receipt_sha = digest(body)
    directory = output / "document-receipts"
    directory.mkdir(mode=0o700, exist_ok=True)
    with PrivateDir(str(directory)) as target:
        try:
            existing, _ = target.read(receipt_sha, 16384)
            require(existing == body)
        except FileNotFoundError:
            pending = ".receipt-" + os.urandom(16).hex()
            fd = os.open(pending, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                         0o600, dir_fd=target.fd)
            try:
                with os.fdopen(fd, "wb") as stream:
                    os.fchmod(stream.fileno(), 0o600)
                    stream.write(body)
                    stream.flush()
                    os.fsync(stream.fileno())
                target.check()
                # The records runtime requires Linux RENAME_NOREPLACE. Unlike
                # linking then unlinking, this keeps the published inode single-linked.
                rename = getattr(ctypes.CDLL(None, use_errno=True), "renameat2", None)
                if rename is None:
                    raise OSError(errno.ENOSYS, "no_replace_rename_unavailable")
                rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
                rename.restype = ctypes.c_int
                if rename(target.fd, os.fsencode(pending), target.fd, os.fsencode(receipt_sha), 1):
                    code = ctypes.get_errno()
                    if code != errno.EEXIST:
                        raise OSError(code, os.strerror(code))
                    existing, _ = target.read(receipt_sha, 16384)
                    require(existing == body)
            finally:
                with suppress(FileNotFoundError):  # Successful rename consumed the temporary name.
                    os.unlink(pending, dir_fd=target.fd)
        os.fsync(target.fd)
    return receipt, receipt_sha, str(directory / receipt_sha)


def occurrence_evidence(receipt, receipt_sha, receipt_path):
    evidence = {"receipt_sha256": receipt_sha, "cas_sha256": receipt["sha256"],
                "bytes": receipt["bytes"], "verification_receipt_path": receipt_path}
    if "public_release" in receipt:
        evidence["public_release"] = receipt["public_release"]
    return evidence


def read_local_receipt(row, output, subject):
    """Verify the occurrence's receipt binding without opening the original."""
    source = decoded(row["source_ref"], 16384)
    evidence = decoded(row["evidence"], 16384)
    digest_ = evidence["receipt_sha256"]
    require(isinstance(digest_, str) and len(digest_) == 64
            and all(c in "0123456789abcdef" for c in digest_))
    directory = Path(output) / "document-receipts"
    require(evidence["verification_receipt_path"] == str(directory / digest_))
    with PrivateDir(str(directory)) as target:
        body, _ = target.read(digest_, 16384)
    require(digest(body) == digest_)
    receipt = decoded(body, 16384)
    if "public_release" in receipt:
        _validate_public_release(receipt["public_release"])
    require(set(receipt) - {"public_release"} == {"schema", "source", "sha256", "bytes", "form", "source_stat"}
            and receipt["schema"] == "document-drop-receipt-v1"
            and receipt["source"] == source and source["schema"] == "document-drop-source-v1"
            and set(source) == {"schema", "root", "name", "manifest_sha256"}
            and receipt["sha256"] == subject and row["parent_occurrence_id"] is None
            and row["id"] == folder.hid(folder.js(["document-drop-v1", source, subject]))
            and evidence == occurrence_evidence(receipt, digest_, str(directory / digest_)))
    return digest_, receipt


def verify_local_occurrence(row, output, subject):
    digest_, receipt = read_local_receipt(row, output, subject)
    with folder.secure_open(Path(output) / "blobs" / subject) as stream:
        raw = stream.read(64 * 1024 * 1024 + 1)
    require(len(raw) == receipt["bytes"] and digest(raw) == subject
            and inspect_format(receipt["source"]["name"], raw) == receipt["form"])
    return digest_, receipt["form"]


def _progress(database, account, path, manifest, safety):
    from ..ledger import store
    key = "document-drop-progress-v1:" + identity_digest([account, str(Path(path).absolute())])
    with store.ledger(database, readonly=True) as con:
        row = con.execute("SELECT value FROM ledger_meta WHERE key=?", (key,)).fetchone()
    cursor = 0
    if row:
        try:
            value = json.loads(row[0])
            require(type(value) is dict and set(value) == {"schema", "manifest_sha256", "next"}
                    and value["schema"] == "document-drop-progress-v1"
                    and type(value["manifest_sha256"]) is str
                    and len(value["manifest_sha256"]) == 64
                    and all(c in "0123456789abcdef" for c in value["manifest_sha256"])
                    and type(value["next"]) is int and 0 <= value["next"] <= 200)
            if value["manifest_sha256"] == manifest["sha256"]:
                require(value["next"] == 0 if manifest["documents"] == 0
                        else value["next"] < manifest["documents"])
                cursor = value["next"]
        except Exception:
            safety.stop("invalid_safety_state")
            raise ValueError("invalid_safety_state") from None
    return key, cursor


def _save_progress(database, key, manifest, cursor):
    from ..ledger import store
    value = {"schema": "document-drop-progress-v1", "manifest_sha256": manifest["sha256"], "next": cursor}
    with store.ledger(database) as con:
        con.execute("INSERT INTO ledger_meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (key, json.dumps(value, sort_keys=True)))
        con.commit()


def ingest(pipeline, path, expected):
    from ..runner.canonical_documents import CanonicalDocumentsBackend
    require(pipeline.model is None and pipeline.challenge is None)
    manifest = snapshot(path, expected=expected, readonly=True)
    safety = getattr(pipeline, "safety", None)
    if safety is None:
        safety = pipeline._document_safety()
    progress_key, cursor = _progress(pipeline.root.ledger, pipeline.account, path, manifest, safety)
    report = {"cursor_start": cursor, "cursor_next": cursor, "input_mode": "documents", "manifest_sha256": manifest["sha256"],
              "messages": 0, "documents": manifest["documents"], "preserved": [],
              "replayed": [], "failures": [], "deferred": 0}
    backend = CanonicalDocumentsBackend(pipeline.root.sub("mail"), pipeline.root.intake, pipeline.root.ledger)
    identity = pipeline._identity()
    identity["run_id"] = "document-" + pipeline.run_id
    backend.start_run(identity)
    try:
        for position, entry in enumerate(manifest["entries"][cursor:], start=cursor):
            binding = identity_digest([pipeline.account, "document-drop", str(Path(path).absolute()),
                                       manifest["sha256"], entry["name"], entry["sha256"]])
            if not safety.begin("intake", binding):
                report["deferred"] = manifest["documents"] - position
                break
            try:
                replay = backend.preserve_document(path, manifest, entry)
                next_cursor = position + 1 if position + 1 < manifest["documents"] else 0
                _save_progress(pipeline.root.ledger, progress_key, manifest, next_cursor)
                safety.finish()
                report["cursor_next"] = next_cursor
                report["replayed" if replay else "preserved"].append({"original_sha256": entry["sha256"]})
            except Exception as error:
                code = fixed_code(error)
                safety.finish("fault", code, (entry["sha256"],))
                report["failures"].append({"identity_sha256": binding, "code": code, "kind": "fault"})
                report["deferred"] = manifest["documents"] - position - 1
                if safety.stopped:
                    break
    finally:
        backend.finish_run(identity, "completed_with_gaps" if report["failures"] else "slice_completed",
                           {"documents": len(report["preserved"]), "failures": len(report["failures"])})
    return report
