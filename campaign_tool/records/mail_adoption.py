"""Adopt frozen mail-history export receipts into the canonical records ledger.

Dry-run by default. ``--apply`` saves the message of each pending receipt
through ``original_store.Store`` and tags the run ``source=mail-history``.
It does all of it under one hold of the records-root lock: look at every
receipt once, back up the ledger and the intake catalog if anything will be
written (``run_stages.backup_adoption_dbs``), save, look again at the messages
it touched.

The adoption gate is configuration, never file deletion: when the records root
holds ``.adoption-disabled-v1.json`` the apply step is refused unless an
owner-only adoption config explicitly enables adoption *and* pins the exact
sha256 of that marker. The marker is only read, never moved or removed.

Every receipt is classified against the ledger, read-only:

* ``new`` -- no ``mail_messages`` row for its (account, folder, uidvalidity,
  uid) identity yet;
* ``complete`` -- the ledger holds exactly the rows of this message and the
  store its bytes (``original_store.check``), and every declared original has
  a ``done`` preserve stage;
* ``incomplete`` -- bindings match but preservation is unfinished (for example
  enrollment committed and the process then failed or crashed). Apply resumes
  these through the same step;
* an ``identity_*`` conflict -- the identity is enrolled but this receipt
  declares different bytes or evidence. It is refused, never written, and the
  earlier evidence is left untouched.

A receipt that a save would refuse is a *coded gap*. It is classified
read-only: first the MIME check of a plain receipt (for example
``unsupported_rfc822_part``), then the declared originals (for example
``original_scope_unresolved`` when the EML is already declared as an
unresolved legacy original; the store would raise
``canonical_original_binding_conflict``; a signature picture that is only declared
that way does not count, see ``original_store.declared_pictures``), then a row that names its place in the
mailbox already (``canonical_occurrence_conflict``), then everything else that the
store asks before it writes (``save_refusal``). Coded gaps are never passed to the
store, so nothing of them is written.
They are counted by stable code in every dry-run, apply and run summary and
are never dropped. Codes in ``ACCEPTED_GAP_CODES`` are the classes G accepted
as reported gaps (decision 2026-10-19, option c); any other coded gap blocks
(CLI exit 3).

Only eligible new and incomplete receipts are passed to the store; a run
with nothing pending writes nothing. Reports carry counts and hashes only, no paths,
account names, headers or exception narratives. The export directory is only
read; this command never connects to a mailbox or runs an exporter.
"""
import argparse
from collections import Counter
import contextlib
from email import policy as email_policy
from email.parser import BytesParser
from email.utils import collapse_rfc2231_value, getaddresses
import hashlib
import io
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import sys
import uuid

from .intake import folder as intake_folder, mail_delta
from .original_store import (_stat_fields, _strict_evidence, binding_conflict, check, code_fingerprint, declared_pictures,
                             mail_messages, mail_row, named_occurrences as _occurrence_groups)

SOURCE = "mail-history"
CONFIG_SCHEMA = "mail-history-adoption-v1"
CONFIG_SCHEMA_V2 = "mail-history-adoption-v2"
DISABLE_MARKER = ".adoption-disabled-v1.json"
RUN_PREFIX = "mail-history-"
MAX_RECEIPTS = 10000
MAX_SMALL_FILE = 64 * 1024
# Coded-gap classes G accepted as reported, non-blocking gaps (2026-10-19, option c).
# delivery_status_report (AGE-893, 2026-12-11): validated mail-server bounces of our
# own letters whose readable text a person has read (REVIEWED_DELIVERY_REPORTS);
# they are reported, never adopted, and never block.
ACCEPTED_GAP_CODES = frozenset({"original_scope_unresolved", "unsupported_rfc822_part",
                                "delivery_status_report"})


class AdoptionError(RuntimeError):
    """Safe, non-narrative refusal code."""


def _read_small(path):
    with intake_folder.secure_open(path) as stream:
        raw = stream.read(MAX_SMALL_FILE + 1)
    if len(raw) > MAX_SMALL_FILE:
        raise AdoptionError("adoption_file_bound")
    return raw


def read_regular(path, limit):
    """An owner-only file's bytes: no symlink in any component, bounded, no blocking FIFO open."""
    path = Path(path)
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError("input_file_unsafe")
    directory = os.open(path.anchor, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for part in path.parts[1:-1]:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
            os.close(directory)
            directory = child
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        with os.fdopen(fd, "rb") as stream:
            before = os.fstat(stream.fileno())
            if (not stat.S_ISREG(before.st_mode) or before.st_size > limit
                    or before.st_uid != os.getuid() or stat.S_IMODE(before.st_mode) & 0o077):
                raise ValueError("input_file_unsafe")
            raw = stream.read(limit + 1)
            after = os.fstat(stream.fileno())
            current = os.stat(path.name, dir_fd=directory, follow_symlinks=False)
            if len(raw) > limit or not _stat_fields(before) == _stat_fields(after) == _stat_fields(current):
                raise ValueError("input_file_unsafe")
            return raw
    finally:
        os.close(directory)


def load_config(path):
    """Owner-only adoption config. Returns (config, sha256) or raises AdoptionError.

    A v2 config may still carry its two policy fields, but only empty: old mail is settled by no policy any more.
    """
    try:
        raw = read_regular(os.path.abspath(path), MAX_SMALL_FILE)
        config = _strict_evidence(raw)
        if not isinstance(config, dict):
            raise ValueError("adoption_config_invalid")
    except (OSError, ValueError):
        raise AdoptionError("adoption_config_invalid") from None
    fields = {"schema", "source", "adoption", "disable_marker_sha256"}
    if config.get("schema") == CONFIG_SCHEMA_V2:
        fields |= {"legacy_resolution_policy_sha256", "legacy_resolution_historical_policy_pins"}
    pinned = config.get("disable_marker_sha256")
    if (config.get("schema") not in (CONFIG_SCHEMA, CONFIG_SCHEMA_V2)
            or set(config) - fields or config.get("source") != SOURCE
            or config.get("adoption") not in ("enabled", "disabled")
            or pinned is not None and not (isinstance(pinned, str) and re.fullmatch(r"[0-9a-f]{64}", pinned))):
        raise AdoptionError("adoption_config_invalid")
    if (config.get("legacy_resolution_policy_sha256") is not None
            or config.get("legacy_resolution_historical_policy_pins", []) != []):
        raise AdoptionError("adoption_config_names_policy")
    return config, hashlib.sha256(raw).hexdigest()


def gate(root, config):
    """Return the gate decision; never modifies the marker."""
    marker = Path(root) / DISABLE_MARKER
    try:
        marker_sha = hashlib.sha256(_read_small(marker)).hexdigest()
    except FileNotFoundError:
        marker_sha = None
    except OSError:
        return {"open": False, "state": "disable_marker_unreadable", "marker_sha256": None}
    result = {"marker_present": marker_sha is not None, "marker_sha256": marker_sha}
    if config is None:
        state = "disabled_no_config"
    elif config["adoption"] != "enabled":
        state = "disabled_by_config"
    elif config.get("disable_marker_sha256") != marker_sha:
        # Covers: marker present but not pinned, pinned to other bytes, or a pinned
        # marker that has since disappeared (state drift fails closed).
        state = "disabled_by_marker" if marker_sha is not None else "marker_binding_mismatch"
    else:
        state = "enabled_marker_superseded_by_config" if marker_sha else "enabled"
    result.update(open=state.startswith("enabled"), state=state)
    return result


def _bound_receipt_bytes(path, declaration):
    """Read the receipt once more and return those bytes only if they are ``declaration``.

    ``mail_delta.load_receipt`` (the real parser) has already validated
    ``declaration``. The bytes hashed for ``receipt_sha256`` are read once,
    bounded by the receipt cap, through ``secure_open`` (no symlinks, regular
    file only); the descriptor identity and metadata must be unchanged across
    the read and still be the file at ``path``. Those same bytes must parse to
    exactly the validated declaration, so a receipt changed between or during
    the reads (including A-to-B-to-A) is refused as ``receipt_changed`` rather
    than hashed. Formatting-only differences that parse to the identical typed
    declaration are accepted, and the returned bytes are the ones hashed.
    """
    try:
        if not stat.S_ISREG(path.lstat().st_mode):
            raise mail_delta.Rejected("receipt_changed")
    except FileNotFoundError:
        raise mail_delta.Rejected("receipt_changed") from None
    with intake_folder.secure_open(path) as stream:
        before = os.fstat(stream.fileno())
        if before.st_size > mail_delta.MAX_RECEIPT:
            raise mail_delta.Rejected("receipt_size_limit")
        raw = stream.read(mail_delta.MAX_RECEIPT + 1)
        after = os.fstat(stream.fileno())
    keys = ("st_dev", "st_ino", "st_mode", "st_size", "st_mtime_ns", "st_ctime_ns")
    if (any(getattr(before, key) != getattr(after, key) for key in keys)
            or len(raw) != before.st_size):
        raise mail_delta.Rejected("receipt_changed")
    try:
        current = path.lstat()
    except FileNotFoundError:
        raise mail_delta.Rejected("receipt_changed") from None
    if any(getattr(current, key) != getattr(after, key) for key in keys):
        raise mail_delta.Rejected("receipt_changed")
    try:
        parsed = json.loads(raw)
        # Canonical JSON preserves JSON scalar types (unlike Python ==,
        # where True == 1 == 1.0), object order is irrelevant, arrays are not.
        same = json.dumps(parsed, sort_keys=True) == json.dumps(declaration, sort_keys=True)
    except (UnicodeError, ValueError, RecursionError):
        raise mail_delta.Rejected("receipt_changed") from None
    if not same:
        raise mail_delta.Rejected("receipt_changed")
    return raw


def discover(mail_root, output):
    """Load every receipt under ``<mail_root>/receipts``; invalid ones become coded gaps."""
    receipts_dir = mail_root / "receipts"
    try:
        info = receipts_dir.lstat()
    except FileNotFoundError:
        raise AdoptionError("receipts_directory_missing") from None
    if not stat.S_ISDIR(info.st_mode):
        raise AdoptionError("receipts_directory_unsafe")
    names = []
    with os.scandir(receipts_dir) as entries:
        for entry in entries:
            if entry.name.endswith(".json") and not entry.name.startswith("."):
                names.append(entry.name)
                if len(names) > MAX_RECEIPTS:
                    raise AdoptionError("receipt_count_bound")
    found, gaps, seen = [], Counter(), set()
    for name in sorted(names):
        try:
            path = mail_delta.source_path(mail_root, str(receipts_dir / name), output)
            if not stat.S_ISREG(path.lstat().st_mode):
                raise mail_delta.Rejected("receipt_not_regular_file")
            declaration, identity, items = mail_delta.load_receipt(path)
            native = (declaration.get("native_items")
                      if declaration.get("schema") == "mail-wire-receipt-v2" else None)
            native_shas = frozenset(entry.get("source_original_sha256") for entry in native or ()
                                    if isinstance(entry, dict))
            receipt_sha = hashlib.sha256(_bound_receipt_bytes(path, declaration)).hexdigest()
        except mail_delta.Rejected as error:
            gaps[str(error)] += 1
            continue
        except (OSError, ValueError):
            gaps["receipt_unreadable"] += 1
            continue
        if identity in seen:
            gaps["duplicate_receipt_identity"] += 1
            continue
        seen.add(identity)
        found.append({"path": path, "identity": identity, "attachments": len(items) - 1,
                      "receipt_sha256": receipt_sha, "native_shas": native_shas,
                      "declaration": declaration, "items": items,
                      "originals": tuple((item["sha"], item["size"]) for item in items)})
    return found, gaps


# Mailbox names (case-insensitive) that hold the copies of letters we sent.
SENT_FOLDERS = frozenset({"sent", "sent items", "sent messages"})

# The EML sha256 of every bounce whose human-readable report text a person has read and found to be
# a mail-server notice only. Structure cannot prove that free text holds no agency record, and an
# accepted bounce is never adopted, so a valid bounce is accepted only once it is listed here; any
# other bounce keeps its blocking code. Add a digest only in a reviewed change that says who read
# the text and what it holds.
REVIEWED_DELIVERY_REPORTS = frozenset({
    # 2026-12-11 17:38Z Office 365 non-delivery report (550 5.1.10) of our PRA 26-618 letter. Read
    # by the DeFlock owner (AGE-3213): Microsoft's notice and fix-it text, the hop table and our
    # letter's original headers; the HTML leaf adds no words beyond "dsn" and the agency domain.
    (
        "e504c34c8afa29b7"  # pragma: allowlist secret
        "78541c9fecb16346"  # pragma: allowlist secret
        "2ae38b2e588e6b33"  # pragma: allowlist secret
        "191e749ccbde281a"  # pragma: allowlist secret
    ),
})


def _sent_copy_lookup(item, receipts, mail_root, output):
    """Message-ID -> the verified EML bytes of the one legacy receipt in ``item``'s own
    account's Sent folder with that Message-ID, else None (none, several or unreadable)."""
    def lookup(wanted):
        found = []
        for other in receipts:
            account, mailbox = other["identity"][0], other["identity"][1]
            if (other is item or "schema" in other["declaration"] or account != item["identity"][0]
                    or str(mailbox).lower() not in SENT_FOLDERS):
                continue
            try:
                raw = mail_delta.read_source(other["items"][0], mail_root, output)
            except (OSError, ValueError):
                continue
            ids = BytesParser(policy=email_policy.compat32).parsebytes(raw, headersonly=True).get_all(
                "Message-ID", [])
            if [value.strip() for value in ids] == [wanted]:
                found.append(raw)
        return found[0] if len(found) == 1 else None
    return lookup


def mime_precheck(item, mail_root, output, receipts=()):
    """The MIME check of a plain receipt's message, before any look at the ledger; a safe code or None.

    It comes first because its codes hold accepted gaps (e.g.
    ``unsupported_rfc822_part``) and the bounce rule. Extended receipts
    (``schema``) are left to ``save_refusal``. ``receipts``
    (the whole export) is where a bounce's returned letter must be found as our
    own Sent copy; without it no bounce is accepted.
    """
    if "schema" in item["declaration"]:
        return None
    raw = None
    try:
        raw = mail_delta.read_source(item["items"][0], mail_root, output)
        # BytesIO parsing (legacy_scalar) is what parsing the staged file does.
        mail_delta.mime_candidates(None, raw=raw, legacy_scalar=True)
    except mail_delta.Rejected as error:
        # A mail-server bounce (RFC 6522 multipart/report, report-type delivery-status)
        # puts its human-readable text below the report container, which the body rule
        # calls ambiguous. Name that class instead, only for a valid bounce whose text a
        # person has read (REVIEWED_DELIVERY_REPORTS); the backend's refusal is unchanged.
        if (str(error) == "ambiguous_inline_body_part"
                and item["items"][0]["sha"] in REVIEWED_DELIVERY_REPORTS
                and _is_delivery_report(raw, _sent_copy_lookup(item, receipts, mail_root, output))):
            return "delivery_status_report"
        return str(error)
    except Exception:  # an unexpected parser failure is a blocking code too, never a crash
        return "source_unreadable" if raw is None else "mime_precheck_error"
    return None


_DSN_ACTIONS = frozenset({"failed", "delayed"})
_DSN_STATUS = re.compile(r"[45]\.\d{1,3}\.\d{1,3}")
# "type; value" with a non-empty type token and a non-empty value without spaces (RFC 3464 2.2.2, 2.3.2).
_DSN_TYPED = re.compile(r"\s*([A-Za-z0-9-]+)\s*;\s*(\S+)\s*")
_ADDRESS = re.compile(r"[^@\s<>]+@[^@\s<>]+\.[^@\s<>]+")


def _final_recipient(value):
    """The address of an rfc822-typed Final-Recipient value, or None."""
    match = _DSN_TYPED.fullmatch(value)
    if not match or match.group(1).lower() != "rfc822" or not _ADDRESS.fullmatch(match.group(2)):
        return None
    return match.group(2).lower()


def _addresses(message, *names):
    values = [value for name in names for value in message.get_all(name, [])]
    return {address.strip().lower() for _, address in getaddresses(values) if address.strip()}


def _plain_text_leaves(part):
    """True when ``part`` is text/plain or text/html, or a multipart/alternative of only those."""
    leaves = part.get_payload() if part.get_content_type() == "multipart/alternative" else [part]
    return isinstance(leaves, list) and bool(leaves) and all(
        not isinstance(leaf, str) and leaf.get_content_type() in {"text/plain", "text/html"}
        for leaf in leaves)


def _valid_dsn_recipients(status):
    """RFC 3464 required fields with valid values: one Reporting-MTA "type; name", then per
    recipient one rfc822 Final-Recipient address, Action failed/delayed and a 4.x.x/5.x.x Status.
    Returns the set of failed recipient addresses, or None. An empty block (a trailing blank
    line, as hosted-mail bounces send) is not a recipient."""
    blocks = status.get_payload()
    if not isinstance(blocks, list) or any(isinstance(b, str) for b in blocks):
        return None
    blocks = blocks[:1] + [block for block in blocks[1:] if block.keys() or block.get_payload()]
    if len(blocks) < 2 or any(block.defects for block in blocks):
        return None
    mta = blocks[0].get_all("Reporting-MTA", [])
    if len(mta) != 1 or not _DSN_TYPED.fullmatch(mta[0]):
        return None
    recipients = set()
    for block in blocks[1:]:
        fields = [block.get_all(name, []) for name in ("Final-Recipient", "Action", "Status")]
        if any(len(values) != 1 for values in fields):
            return None
        address = _final_recipient(fields[0][0])
        action, code = fields[1][0].strip().lower(), fields[2][0].strip()
        if address is None or action not in _DSN_ACTIONS or not _DSN_STATUS.fullmatch(code):
            return None
        recipients.add(address)
    return recipients


def _text_leaves(message):
    """(content type, decoded bytes) of every non-container part, in walk order."""
    return [(part.get_content_type(), part.get_payload(decode=True) or b"")
            for part in message.walk() if not part.is_multipart()]


def _returned_own_letter(returned, report, recipients, sent_copy):
    """The returned part is a copy of a letter we hold as our own Sent message, so the bounce
    adds no content the Sent receipt does not carry: a message/rfc822 whose single From address
    is one the report was sent To, whose To/Cc/Bcc name every failed recipient, whose every MIME
    part the engine's own body rule reads as a plain text body (no attachable part, no nesting),
    and whose one Message-ID is that of exactly one message in our own Sent folder with the
    same parts and the same decoded bytes (``sent_copy``). Headers alone never prove provenance."""
    if returned.get_content_type() != "message/rfc822":
        return False
    inner = returned.get_payload()
    if not isinstance(inner, list) or len(inner) != 1:
        return False
    letter = inner[0]
    sender = _addresses(letter, "From")
    if len(sender) != 1 or not sender <= _addresses(report, "To"):
        return False
    if not recipients <= _addresses(letter, "To", "Cc", "Bcc"):
        return False
    try:
        candidates = mail_delta.mime_candidates(None, raw=letter.as_bytes())
    except mail_delta.Rejected:
        return False
    if any(candidate["attachable"] for candidate in candidates):
        return False
    ids = letter.get_all("Message-ID", [])
    copy = sent_copy(ids[0].strip()) if len(ids) == 1 and ids[0].strip() else None
    if copy is None:
        return False
    sent = BytesParser(policy=email_policy.compat32).parsebytes(copy)
    return not sent.defects and _text_leaves(sent) == _text_leaves(letter)


def _is_delivery_report(raw, sent_copy=lambda message_id: None):
    """True only for a valid RFC 6522/3464 bounce of our own letter. Its free readable text is
    not judged here: ``mime_precheck`` also needs the EML in ``REVIEWED_DELIVERY_REPORTS``.

    Top level multipart/report with report-type delivery-status and exactly three
    parts: a readable part (text/plain or text/html, or a multipart/alternative of
    only those), a message/delivery-status part with valid Reporting-MTA and, for
    every recipient, rfc822 Final-Recipient, Action failed/delayed and a
    4.x.x/5.x.x Status, and the returned message/rfc822: sent From the report's
    To address to every failed recipient, with text bodies only, nothing
    attachable, and identical to our own Sent copy (``sent_copy`` maps its
    Message-ID to those bytes; the default finds none, so nothing is accepted).
    No part may carry a filename or an attachment disposition, and any
    parse defect fails closed. Every other report keeps its blocking code.
    """
    message = BytesParser(policy=email_policy.compat32).parsebytes(raw)
    if message.get_content_type() != "multipart/report" or message.defects:
        return False
    report_type = message.get_param("report-type")
    if not report_type or collapse_rfc2231_value(report_type).lower() != "delivery-status":
        return False
    parts = message.get_payload()
    if not isinstance(parts, list) or len(parts) != 3:
        return False
    readable, status, returned = parts
    if not _plain_text_leaves(readable):
        return False
    recipients = (_valid_dsn_recipients(status)
                  if status.get_content_type() == "message/delivery-status" else None)
    if not recipients or not _returned_own_letter(returned, message, recipients, sent_copy):
        return False
    return not any(part.defects or part.get_filename() is not None
                   or part.get_content_disposition() == "attachment"
                   for part in message.walk())


def _sidecar_keys(path):
    keys = []
    for suffix in ("", "-wal", "-shm", "-journal"):
        try:
            value = Path(str(path) + suffix).lstat()
            keys.append((value.st_ino, value.st_size, value.st_mtime_ns, value.st_mode))
        except FileNotFoundError:
            keys.append(None)
    return keys


def _wal_pending(path):
    try:
        return Path(str(path) + "-wal").lstat().st_size > 0
    except FileNotFoundError:
        return False


@contextlib.contextmanager
def _snapshot_db(db_path, prefix):
    """Read-only SQLite access that never creates, changes or removes a file.

    ``mode=ro`` alone (as in ``store.ledger(readonly=True)``) creates ``-shm``
    and rebuilds it from a crashed writer's WAL, so it is never used here. A
    cleanly checkpointed database (no or empty WAL, no rollback journal) is
    read with ``immutable=1``, which touches no sidecar. A non-empty WAL means
    a live writer or an unrecovered crash; the read then fails closed with
    ``<prefix>_wal_not_checkpointed`` before opening anything. Recovery
    belongs to a writer holding the records-root lock (``--apply``), not to a
    dry run. The file and all sidecar identities must be unchanged afterwards,
    otherwise the read fails closed with ``<prefix>_changed_during_read``.
    """
    from .ledger import store
    path = store.checked_path(db_path)
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077 or info.st_uid != os.getuid():
        raise AdoptionError(prefix + "_not_owner_only")
    before = _sidecar_keys(path)
    if (before[1] is not None and before[1][1] > 0) or before[3] is not None:
        raise AdoptionError(prefix + "_wal_not_checkpointed")
    con = sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True, timeout=5)
    con.row_factory = sqlite3.Row
    try:
        con.execute("PRAGMA query_only=ON")
        yield con
    finally:
        con.close()
    if _sidecar_keys(path) != before:
        raise AdoptionError(prefix + "_changed_during_read")


@contextlib.contextmanager
def _snapshot_ledger(ledger_path):
    """Sidecar-free read of the canonical ledger, schema-checked."""
    from .ledger import store
    from .ledger.migrations import v001
    store.private_parent(store.checked_path(ledger_path))
    with _snapshot_db(ledger_path, "ledger") as con:
        row = con.execute("SELECT checksum FROM schema_migrations WHERE version=?",
                          (v001.VERSION,)).fetchone()
        if (con.execute("PRAGMA user_version").fetchone()[0] != v001.VERSION
                or row is None or row[0] != store.SCHEMA_HASH):
            raise AdoptionError("ledger_schema_mismatch")
        yield con


def _left_open(path):
    """True when a stopped writer left something beside this database that the next writer moves into it."""
    return _wal_pending(path) or os.path.lexists(str(path) + "-journal")


def _settle_ledger(ledger_path):
    """Writer-side WAL recovery, only under the records-root lock (apply).

    Opening and closing the ledger read-write makes SQLite recover committed
    WAL frames and checkpoint them; frames of an uncommitted transaction are
    discarded by SQLite itself. If the WAL is still non-empty afterwards some
    other connection is live outside the lock, and apply fails closed.
    """
    from .ledger import store
    if not _wal_pending(ledger_path):
        return False
    with store.ledger(ledger_path):
        pass
    if _wal_pending(ledger_path):
        raise AdoptionError("ledger_active_writer")
    return True


def _settle_intake(intake_path):
    """The same writer-side WAL recovery for the intake catalog (apply only)."""
    if not _wal_pending(intake_path) or not os.path.isfile(intake_path):
        return False
    con = sqlite3.connect(intake_path, timeout=5)
    try:
        con.execute("SELECT count(*) FROM sqlite_master").fetchone()
    finally:
        con.close()
    if _wal_pending(intake_path):
        raise AdoptionError("intake_active_writer")
    return True


def _preserved(con, blobs, item):
    """Every original of the message has a ``done`` preserve stage, but for its declared signature pictures."""
    open_ = set()
    for sha, _ in item["originals"]:
        row = con.execute("SELECT status FROM stage_state WHERE original_sha256=? AND stage='preserve'",
                          (sha,)).fetchone()
        if row is None or row["status"] != "done":
            open_.add(sha)
    return not open_ or open_ <= declared_pictures(con, blobs, item)


def save_refusal(item, mail_root, output, intake):
    """The code with which a save of this message would fail, or None: the receipt against every part, the quarantine
    list and the headers. Reads the export and the intake catalog, writes nothing."""
    try:
        raw, items = mail_delta.read_message(item["declaration"], item["items"], mail_root, output)
        mail_delta.refuse_quarantined(intake, mail_root, items)
        mail_row(item["identity"], item["declaration"], io.BytesIO(raw))
    except mail_delta.Rejected as error:
        return str(error)
    except (OSError, sqlite3.Error):
        return "mail_delta_io_or_ledger_error"
    except Exception:  # the word for what has none
        return "stage_or_input_rejected"
    return None


def classify_receipts(ledger_path, receipts, blobs, mail_root):
    """Read-only classification. Returns ({identity: (state, coded_gap)}, unfinalized runs).

    state is ``new``, ``complete``, ``incomplete`` or an ``identity_*`` code;
    ``coded_gap`` is the safe code for a receipt that a save would refuse, else
    None: first the MIME check of a plain receipt, then the declared originals,
    then ``save_refusal``. An unfinished message that a resume would refuse is
    counted as ``new`` with its code, but never with an accepted one.
    """
    states = {}
    if not (blobs.parent / "intake.sqlite").exists():
        raise AdoptionError("intake_missing")  # the quarantine list is in it
    with _snapshot_ledger(ledger_path) as con, _snapshot_db(blobs.parent / "intake.sqlite", "intake") as intake:
        groups = _occurrence_groups(con, {item["identity"] for item in receipts})
        for item in receipts:
            rows = mail_messages(con, item["identity"])
            gap = None
            if rows:
                code = check(con, blobs, item, rows, groups.get(item["identity"], []))
                if code or _preserved(con, blobs, item):
                    states[item["identity"]] = (code or "complete", None)
                    continue
            else:
                gap = mime_precheck(item, mail_root, blobs.parent, receipts)
                pictures = frozenset()
                if any(binding_conflict(con, blobs, sha, size) for sha, size in item["originals"][1:]):
                    with contextlib.suppress(OSError, ValueError):  # an unreadable export is refused below
                        raw = mail_delta.read_source(item["items"][0], mail_root, blobs.parent)
                        pictures = declared_pictures(con, blobs, item, raw)
                for sha, size in item["originals"]:
                    if sha not in pictures:
                        gap = gap or binding_conflict(con, blobs, sha, size)
                if item["identity"] in groups:  # another row has its place: the check of a save would refuse it
                    gap = gap or "canonical_occurrence_conflict"
            gap = gap or save_refusal(item, mail_root, blobs.parent, intake)
            unfinished = rows and (gap is None or gap in ACCEPTED_GAP_CODES)
            states[item["identity"]] = ("incomplete", None) if unfinished else ("new", gap)
        unfinalized = [(row["run_id"], row["summary"]) for row in con.execute(
            "SELECT run_id,summary FROM runs WHERE kind='records-runner' AND status='running' "
            "AND ended_at IS NULL AND substr(run_id,1,?)=?", (len(RUN_PREFIX), RUN_PREFIX))]
    return states, unfinalized


def _look(root, mail_root, receipts):
    """Give each of these receipts its state; returns the unfinalized runs."""
    states, unfinalized = classify_receipts(root / "ledger.sqlite", receipts, root / "intake" / "blobs",
                                            mail_root=mail_root)
    for item in receipts:
        item["state"], item["coded_gap"] = states[item["identity"]]
    return unfinalized


def _count(receipts, gaps, unfinalized):
    """(the counts of a report, the receipts that an apply would save) from the states of all receipts."""
    new = [r for r in receipts if r["state"] == "new"]
    coded = [r for r in new if r["coded_gap"]]
    eligible = [r for r in new if not r["coded_gap"]]
    incomplete = [r for r in receipts if r["state"] == "incomplete"]
    complete = [r for r in receipts if r["state"] == "complete"]
    conflicts = Counter(r["state"] for r in receipts if r["state"].startswith("identity_"))
    gap_codes = Counter(r["coded_gap"] for r in coded)
    pending = eligible + incomplete
    if len(receipts) != len(complete) + len(pending) + len(coded) + sum(conflicts.values()):
        raise AdoptionError("adoption_count_mismatch")  # a message without an outcome
    report = {"source": SOURCE,
              # Inventory: every valid receipt in the export, whatever its ledger state.
              "receipts": len(receipts),
              "attachments": sum(r["attachments"] for r in receipts),
              # Enrolled, bindings verified and every declared original preserved.
              "already_adopted": len(complete),
              # eligible_new + coded_gap_messages: not enrolled, or unfinished and refused.
              "new_messages": len(new),
              "new_attachments": sum(r["attachments"] for r in new),
              "eligible_new_messages": len(eligible),
              # Receipts the canonical backend would refuse under its current
              # contract, by stable code. Never passed to the backend, never dropped.
              "coded_gap_messages": len(coded),
              "coded_gap_attachments": sum(r["attachments"] for r in coded),
              "coded_gaps": dict(sorted(gap_codes.items())),
              # The subset of coded_gaps outside ACCEPTED_GAP_CODES: blocking.
              "unaccepted_coded_gaps": dict(sorted((code, n) for code, n in gap_codes.items()
                                                   if code not in ACCEPTED_GAP_CODES)),
              # Enrolled with matching bindings but unfinished preservation.
              "incomplete_messages": len(incomplete),
              # Adoptable work remaining: eligible new plus incomplete.
              "pending_messages": len(pending),
              "pending_attachments": sum(r["attachments"] for r in pending),
              # Enrolled identities whose receipt now declares different bytes or
              # evidence: refused, never written.
              "identity_conflicts": dict(sorted(conflicts.items())),
              "unfinalized_runs": len(unfinalized),
              "gaps": dict(sorted(gaps.items()))}
    return report, pending


def _after(report):
    return {key: report[key] for key in ("already_adopted", "new_messages", "incomplete_messages",
                                         "pending_messages", "coded_gap_messages", "coded_gaps",
                                         "unaccepted_coded_gaps", "identity_conflicts", "unfinalized_runs")}


def _identity(config_sha256):
    return {"run_id": RUN_PREFIX + uuid.uuid4().hex,
            "config_sha256": hashlib.sha256(json.dumps(
                {"command": "records adopt-mail", "source": SOURCE, "adoption_config_sha256": config_sha256},
                sort_keys=True).encode()).hexdigest(),
            "mode": "preparation",
            "runtime": code_fingerprint("local:" + sys.platform)}


def _back_up(root, name, note):
    """Back up ledger and intake catalog as ``backups/<name>``; the byte count, or a refusal before anything is written.

    The file ``note`` is there from the first step until the backup is whole, so it outlives a process that is killed.
    """
    from . import run_stages
    try:
        if note:
            os.close(os.open(note, os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600))  # never a file that is there
        size = run_stages.backup_adoption_dbs(root, name)
        if note:
            os.unlink(note)
        return size
    except (run_stages.BackupFailure, OSError, sqlite3.Error):
        raise AdoptionError("adoption_backup_failed") from None


def _recover_runs(backend, unfinalized):
    """Finalize dead prior mail-history runs as ``interrupted`` (root lock held).

    Only this command creates ``mail-history-`` runs and it holds the exclusive
    records-root lock for a run's whole life, so any such run still
    ``running`` once the lock is acquired belongs to a dead process. The
    identity is rebuilt from the run's own stored binding; the backend
    refuses any mismatch, which is reported as ``recovery_refused``.
    """
    recovered = Counter()
    for run_id, summary in unfinalized:
        try:
            binding = json.loads(summary)["runner_binding"]
            if binding.get("coverage_cutoff") is not None or binding.get("export_proof_sha256") is not None:
                raise ValueError("unexpected_export_proof")
            identity = {"run_id": run_id, "config_sha256": binding["config_sha256"],
                        "mode": binding["mode"],
                        "runtime": {"version": binding["engine_version"],
                                    "image_digest": binding["image_digest"],
                                    "code_sha256": binding["code_sha256"]}}
            recovered[backend.recover_run(identity)] += 1
        except (ValueError, KeyError, TypeError, sqlite3.Error):
            recovered["recovery_refused"] += 1
    return dict(sorted(recovered.items()))


def adopt(root, mail_root, *, config_path=None, apply=False, run_id=None, note=None, backend_factory=None):
    """Dry-run (default) or apply. Returns a count-only report.

    ``run_id`` names the backup of an apply; without one it has the id of the ledger run that the apply starts.
    """
    root = Path(os.path.abspath(root))
    mail_root = Path(os.path.abspath(mail_root))
    if root.resolve() != root or mail_root.resolve() != mail_root:
        raise AdoptionError("symlinked_path")
    if os.path.commonpath((root, mail_root)) == str(root):
        raise AdoptionError("export_inside_records_root")
    config, config_sha = load_config(config_path) if config_path is not None else (None, None)
    decision = gate(root, config)
    if not apply:
        receipts, gaps = discover(mail_root, root / "intake")
        report, _ = _count(receipts, gaps, _look(root, mail_root, receipts))
        report.update(mode="dry-run", gate=decision, adopted_messages=0, resumed_messages=0,
                      adopted_attachments=0, failures={})
        return report
    if not decision["open"]:
        raise AdoptionError("adoption_gate_closed:" + decision["state"])
    from .run import root_lock
    from .original_store import Store
    ledger_path, intake_path = root / "ledger.sqlite", root / "intake" / "intake.sqlite"
    factory = backend_factory or Store
    identity = _identity(config_sha)
    name = identity["run_id"] if run_id is None else run_id
    with root_lock(root):
        # Gate re-checked and the ledger classified only under the writer lock.
        locked_config, locked_sha = load_config(config_path)
        if locked_sha != config_sha or not gate(root, locked_config)["open"]:
            raise AdoptionError("adoption_gate_changed")
        # Settling what a stopped writer left writes into the files, so the backup comes first.
        backup_bytes = _back_up(root, name, note) if _left_open(ledger_path) or _left_open(intake_path) else 0
        settled = _settle_ledger(ledger_path)
        _settle_intake(intake_path)
        receipts, gaps = discover(mail_root, root / "intake")
        unfinalized = _look(root, mail_root, receipts)
        report, pending = _count(receipts, gaps, unfinalized)
        if (pending or unfinalized) and not backup_bytes:
            backup_bytes = _back_up(root, name, note)
        report.update(mode="apply", gate=decision, adopted_messages=0, resumed_messages=0,
                      adopted_attachments=0, failures={}, backup_bytes=backup_bytes)
        if settled:
            report["ledger_wal_recovered"] = True
        backend = None
        if unfinalized:
            backend = factory(mail_root, root / "intake", ledger_path)
            report["recovered_runs"] = _recover_runs(backend, unfinalized)
        if not pending:
            report["after"] = _after(_count(receipts, gaps, _look(root, mail_root, []))[0] if unfinalized else report)
            return report
        backend = backend or factory(mail_root, root / "intake", ledger_path)
        backend.start_run(identity)
        failures = Counter()
        adopted = resumed = attachments = 0
        try:
            for item in pending:
                try:
                    backend.save(item)
                except Exception as error:  # one bad receipt never stops the run; only a Rejected holds a word for a report
                    failures[str(error) if isinstance(error, mail_delta.Rejected) else "stage_or_input_rejected"] += 1
                    continue
                if item["state"] == "incomplete":
                    resumed += 1
                else:
                    adopted += 1
                    attachments += item["attachments"]
            summary = {"source": SOURCE, "receipts": report["receipts"], "pending": len(pending),
                       "new": report["new_messages"], "incomplete": report["incomplete_messages"],
                       "adopted": adopted, "resumed": resumed, "attachments": attachments,
                       "failures": sum(failures.values()),
                       "coded_gap_messages": report["coded_gap_messages"],
                       "coded_gaps": report["coded_gaps"]}
            backend.finish_run(identity, "completed_with_gaps" if failures or report["coded_gaps"]
                               else "slice_completed", summary)
        except BaseException:
            backend.finish_run(identity, "failed", {"source": SOURCE, "pending": len(pending),
                                                    "adopted": adopted, "resumed": resumed,
                                                    "coded_gap_messages": report["coded_gap_messages"],
                                                    "coded_gaps": report["coded_gaps"]})
            raise
        report.update(run_id=identity["run_id"], adopted_messages=adopted, resumed_messages=resumed,
                      adopted_attachments=attachments, failures=dict(sorted(failures.items())))
        # The messages of this apply are looked at again, still under the lock; the others were just now.
        _settle_ledger(ledger_path)
        _settle_intake(intake_path)
        report["after"] = _after(_count(receipts, gaps, _look(root, mail_root, pending))[0])
    return report


def blocking(report):
    """True when a report must not be read as clean success (CLI exit 3).

    Coded gaps in ACCEPTED_GAP_CODES are reported but do not block; any other
    coded gap does.
    """
    if (report.get("failures") or report.get("gaps") or report.get("identity_conflicts")
            or report.get("unaccepted_coded_gaps")):
        return True
    if report.get("mode") == "dry-run" and (report.get("incomplete_messages") or report.get("unfinalized_runs")):
        return True
    after = report.get("after")
    if after and (after["pending_messages"] or after["incomplete_messages"]
                  or after["identity_conflicts"] or after["unfinalized_runs"]
                  or after["unaccepted_coded_gaps"]):
        return True
    return bool(report.get("recovered_runs", {}).get("recovery_refused"))


def main():
    parser = argparse.ArgumentParser(description="Adopt mail-history export receipts into the canonical ledger (dry-run by default).")
    parser.add_argument("--root", required=True, help="existing private records processing root")
    parser.add_argument("--mail-history", required=True, help="frozen export root containing receipts/")
    parser.add_argument("--config", help="owner-only mail-history-adoption-v1/v2 config (required for --apply)")
    parser.add_argument("--apply", action="store_true", help="write to the canonical ledger, after a backup of it (default: dry-run)")
    parser.add_argument("--run-id", help="with --apply: name of the backup folder (default: the id of the ledger run)")
    parser.add_argument("--backup-note", help=argparse.SUPPRESS)  # for the stage: a new file that is there while a backup is made
    args = parser.parse_args()
    from .run import RunError
    try:
        report = adopt(args.root, args.mail_history, config_path=args.config, apply=args.apply, run_id=args.run_id, note=args.backup_note)
    except (AdoptionError, RunError) as error:  # RunError: another writer holds the root
        print(json.dumps({"source": SOURCE, "status": "refused", "code": str(error)}, sort_keys=True))
        return 2
    except (mail_delta.Rejected, ValueError, OSError, sqlite3.Error):
        print(json.dumps({"source": SOURCE, "status": "refused", "code": "adoption_input_rejected"}, sort_keys=True))
        return 2
    print(json.dumps(report, sort_keys=True, indent=1))
    return 3 if blocking(report) else 0


if __name__ == "__main__":
    sys.exit(main())
