"""Place approved records reply drafts in the campaign's outbound Drafts mailbox. This module never sends.

Only queue rows whose approval was re-verified (``status == "approved"``) are placed. Each becomes one message
appended with the ``\\Draft`` flag to the configured Drafts folder, threaded (In-Reply-To/References) to the agency
message it answers when the ledger links the received item to a stored message. The only IMAP calls are SELECT,
UID SEARCH by our own deterministic Message-ID, APPEND and LOGOUT: nothing is stored, flagged, moved, copied or
deleted, and there is no SMTP or HTTP call. Credentials stay in the mailbox config's password_file, read only by
``mail_poll`` at connect time. Journal: ``<project>/approvals/mail-drafts.jsonl`` (append-only, 0600).
``sent_from_mail`` compares local receipts with placements and the current verified queue. No mailbox access.
Refusals are stable, content-free codes.
"""
import argparse
import contextlib
import fcntl
import hashlib
import imaplib
import json
import os
import re
import sqlite3
import stat
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from email.utils import format_datetime, getaddresses

from . import approval_queue, ask_ledger, draft_residue, draft_templates, mail_poll
from .intake import folder as intake_folder
from .intake import imap_intake
from .ledger import store

SCHEMA = "records-mail-draft-v1"
JOURNAL, LOCK = "mail-drafts.jsonl", "mail-drafts.lock"
MAX_JOURNAL = 16 * 1024 * 1024
MAX_EML_HEADERS = 1024 * 1024
MAX_REFERENCES = 20
LOCK_SECONDS = 5.0
STATES = ("placed", "found_existing", "failed", "superseded")
DONE = ("placed", "found_existing", "superseded")
_CTRL = re.compile(r"[\r\n\x00]")
_MSGID = re.compile(r"<[^<>\s\x00-\x1f]{1,300}>")
_ADDR = re.compile(r"[^@\s<>\x00-\x1f\"]+@[^@\s<>\x00-\x1f\"]+")


class MailDraftError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


def _need(condition, code):
    if not condition:
        raise MailDraftError(code)


def _safe(value):
    _need(isinstance(value, str) and not _CTRL.search(value), "header_unsafe")
    return value


def _now():
    return datetime.now(timezone.utc)


def _stamp(moment):
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


# ---- config --------------------------------------------------------------------------------

def load_config(path):
    """mail_poll's owner-only config plus an explicit Drafts folder; the From address is the config user."""
    try:
        config = mail_poll.load_config(path)
        raw = imap_intake._read_owner_json(str(path), "config")
    except mail_poll.Refused as error:
        raise MailDraftError(error.args[0] if error.args else "config_unavailable") from None
    except imap_intake.IntakeError as error:
        raise MailDraftError(error.args[0] if error.args else "config_unavailable") from None
    _need("folder" in raw and config["folder"].strip().upper() != "INBOX", "folder_required")
    user = config["user"].strip()
    _need(user.count("@") == 1 and _ADDR.fullmatch(user) is not None, "from_address_unknown")
    return {**config, "from_addr": user}


# ---- pure message build --------------------------------------------------------------------

def message_id(queue_id, revision, from_addr):
    digest = hashlib.sha256(("%s|%s" % (queue_id, revision)).encode("utf-8")).hexdigest()[:32]
    return "<rec-%s@%s>" % (digest, from_addr.rsplit("@", 1)[1])


def fingerprint(message_bytes):
    """sha256 of the exact message bytes, normalized only for CRLF."""
    return hashlib.sha256(message_bytes.replace(b"\r\n", b"\n")).hexdigest()


def _subject(thread, row):
    if thread is None:
        return "Records request %s follow-up" % row["request_id"]
    subject = " ".join(_safe(thread.get("subject") or "").split())
    if not subject:
        return "Re: Records request %s" % row["request_id"]
    return subject if re.match(r"re\s*:", subject, re.I) else "Re: " + subject


def build_message(row, thread, from_addr, *, now=None):
    """RFC 822 bytes for one approved queue row. ``thread`` is ``find_thread``'s dict or None."""
    _safe(from_addr)
    _need(_ADDR.fullmatch(from_addr) is not None, "from_address_unknown")
    msg = EmailMessage(policy=policy.SMTP)
    msg["From"] = from_addr
    imported = row.get("kind") == "correspondence-draft"
    envelope = None
    if imported:
        from .draft_import import validate_envelope
        try:
            envelope = validate_envelope((row.get("evidence") or {}).get("envelope"))
        except approval_queue.ApprovalQueueError as error:
            raise MailDraftError(error.code) from None
        _check_correspondence_thread(envelope, thread)
    to = envelope["to"] if envelope is not None else ""
    if not imported and thread is not None:
        to = _safe(thread.get("reply_to") or "")
        _need(not to or _ADDR.fullmatch(to) is not None, "header_unsafe")
    if to:
        msg["To"] = to
    msg["Subject"] = _safe(envelope["subject"] if envelope is not None else _subject(thread, row))
    msg["Date"] = format_datetime(now or _now())
    msg["Message-ID"] = message_id(row["id"], row["revision"], from_addr)
    if thread is not None:
        parent = _safe(thread["message_id"])
        _need(_MSGID.fullmatch(parent) is not None, "header_unsafe")
        refs = [_safe(r) for r in thread.get("references", [])]
        _need(all(_MSGID.fullmatch(r) for r in refs), "header_unsafe")
        chain = list(dict.fromkeys(refs + [parent]))[-MAX_REFERENCES:]
        msg["In-Reply-To"] = parent
        msg["References"] = " ".join(chain)
    msg["X-Records-Queue-Id"] = _safe(row["id"])
    msg["X-Records-Revision"] = str(int(row["revision"]))
    msg.set_content(row["body"])
    return msg.as_bytes()


def letter_digest(row, thread):
    """What a tap on "send" is bound to: all that the agency would get but the sender, the date and the revision."""
    return fingerprint(build_message({**row, "revision": 0}, thread, "letter@example.invalid",
                                     now=datetime(2000, 1, 1, tzinfo=timezone.utc)))


# ---- read-only thread lookup ---------------------------------------------------------------

def _eml_for(con, subject):
    """The one stored message this original is (or was attached to), through the ledger's occurrence chain."""
    emls, seen = set(), set()
    pending = [r["id"] for r in con.execute("SELECT id FROM occurrences WHERE original_sha256=?", (subject,))]
    while pending and len(seen) < 64:
        oid = pending.pop()
        if oid in seen:
            continue
        seen.add(oid)
        occ = con.execute("SELECT kind,original_sha256,parent_occurrence_id FROM occurrences WHERE id=?",
                          (oid,)).fetchone()
        if occ is None:
            continue
        if occ["kind"] == "mail":
            emls.add(occ["original_sha256"])
        elif occ["parent_occurrence_id"]:
            pending.append(occ["parent_occurrence_id"])
    # A pending occurrence already checked does not make the walk incomplete.
    if len(emls) != 1 or any(oid not in seen for oid in pending):
        return None
    eml = next(iter(emls))
    if con.execute("SELECT 1 FROM mail_messages WHERE eml_sha256=? LIMIT 1", (eml,)).fetchone() is None:
        return None
    return eml


def _thread_for(project, row):
    if row["kind"] == "correspondence-draft":
        _, thread, reason = correspondence_envelope(project, row)
        return thread, reason
    if row["kind"] != "followup-playbook":
        return find_thread(project, row["item_id"])
    evidence = row.get("evidence") or {}
    vehicle, ident = evidence.get("vehicle"), evidence.get("thread_item_id")
    if vehicle == "new_request" and ident is None:
        return None, "new_request"
    _need(vehicle == "reply_in_thread" and isinstance(ident, str)
          and re.fullmatch(r"[0-9a-fA-F]{64}", ident), "thread_provenance_invalid")
    thread, reason = find_thread(project, ident)
    _need(thread is not None and reason is None, "thread_provenance_unresolved")
    return thread, reason


def _address(value):
    for _, addr in getaddresses([str(value or "")]):
        if _ADDR.fullmatch(addr or "") and not _CTRL.search(addr):
            return addr
    return ""


def _check_correspondence_thread(envelope, thread):
    if envelope["thread_item_id"] is None:
        _need(thread is None, "thread_provenance_contradiction")
    else:
        if thread is None:
            raise MailDraftError("thread_provenance_unresolved")
        _need(thread.get("reply_to") == envelope["to"]
              and _subject(thread, {"request_id": ""}) == envelope["subject"], "thread_provenance_contradiction")
        basis = envelope["recipient_basis"]
        if basis["source_type"] == "source-header":
            _need(basis["locator"] == thread.get("recipient_header"), "thread_provenance_contradiction")


def correspondence_envelope(project, row):
    """Read-only resolution shared by import, preview and placement; never infer headers from the body."""
    from .draft_import import validate_envelope
    try:
        envelope = validate_envelope((row.get("evidence") or {}).get("envelope"))
    except approval_queue.ApprovalQueueError as error:
        raise MailDraftError(error.code) from None
    ident = envelope["thread_item_id"]
    thread, reason = find_thread(project, ident, strict=True) if ident else (None, "explicit_recipient")
    _check_correspondence_thread(envelope, thread)
    return envelope, thread, reason


def find_thread(project, item_id, *, strict=False):
    """(thread, None) or (None, reason). Headers only, bounded; a thread is never guessed from subject text."""
    from .outcomes import received_items
    ledger = os.path.join(os.path.abspath(project), "processing-v1", "ledger.sqlite")
    try:
        if not os.path.exists(ledger):
            return None, "thread_not_found"
        with store.ledger(ledger, readonly=True) as con:
            subject = next((r[0] for r in con.execute("SELECT sha256 FROM originals ORDER BY sha256")
                            if received_items.item_id(r[0]) == item_id), None)
            eml = _eml_for(con, subject) if subject else None
            if eml is None:
                return None, "thread_not_found"
            path = store.effective_original(con, eml)["storage_path"]
        if not path:
            return None, "eml_missing"
        with intake_folder.secure_open(path) as stream:
            raw = stream.read(MAX_EML_HEADERS)
    except (sqlite3.Error, ValueError, KeyError, TypeError):
        return None, "thread_not_found"
    except OSError:
        return None, "eml_missing"
    headers = BytesParser(policy=policy.default).parsebytes(raw, headersonly=True)
    if strict:
        # Old kinds retain their original permissive lookup. Imported drafts may not
        # silently pick one of multiple recipients, duplicate headers or parent ids.
        if not (b"\r\n\r\n" in raw or b"\n\n" in raw) or headers.defects:
            return None, "thread_provenance_invalid"
        for key in ("Message-ID", "Subject", "From", "Reply-To", "References"):
            values = headers.get_all(key, [])
            if len(values) > 1 or any(getattr(v, "defects", ()) for v in values):
                return None, "thread_provenance_invalid"
        value = headers.get("Reply-To") or headers.get("From")
        addresses = getaddresses([str(value or "")])
        if len(addresses) != 1 or not _ADDR.fullmatch(addresses[0][1]):
            return None, "thread_provenance_invalid"
        mid = str(headers.get("Message-ID") or "").strip()
        if not _MSGID.fullmatch(mid) or not str(headers.get("Subject") or "").strip():
            return None, "thread_provenance_invalid"
    mids = _MSGID.findall(str(headers.get("Message-ID") or ""))
    if len(mids) != 1:
        return None, "message_id_missing"
    thread = {"message_id": mids[0], "references": _MSGID.findall(str(headers.get("References") or "")),
            "subject": " ".join(str(headers.get("Subject") or "").split()),
            "reply_to": _address(headers.get("Reply-To")) or _address(headers.get("From"))}
    if strict:
        thread["recipient_header"] = "Reply-To" if headers.get("Reply-To") else "From"
    return thread, None


# ---- private journal -----------------------------------------------------------------------

def _mapped(error):
    code = {"queue_busy": "journal_busy", "queue_io": "journal_io",
            approval_queue.UNSYNCED: "journal_unsynced"}.get(error.code, "journal_invalid")
    return MailDraftError(code)


class _Journal:
    """Root dir + approvals dir + lock held; rows() folds, append() adds rows."""

    def __init__(self, root, write):
        self.root, self.write, self.fds = os.path.abspath(root), write, []
        self.dir_fd = None

    def __enter__(self):
        try:
            root_fd = approval_queue._open_chain(self.root)
            self.fds.append(root_fd)
            self.dir_fd = approval_queue._open_approvals(root_fd, self.write)
            if self.dir_fd is not None:
                self.fds.append(self.dir_fd)
                lock = self._lock()
                if lock is not None:
                    self.fds.append(lock)
                approval_queue._confirm_durable(self.dir_fd)  # never place on a queue or journal not yet on disk
            return self
        except approval_queue.ApprovalQueueError as error:
            self.__exit__()
            raise _mapped(error) from None
        except BaseException:
            self.__exit__()
            raise

    def __exit__(self, *exc):
        for fd in reversed(self.fds):
            try:
                os.close(fd)
            except OSError:
                pass
        self.fds = []
        return False

    def _lock(self):
        flags = os.O_RDWR
        fd = approval_queue._open_file(self.dir_fd, LOCK, flags)
        if fd is None:
            if not self.write:
                return None
            try:
                fd = approval_queue._open_file(self.dir_fd, LOCK, flags, create=True)
            except approval_queue.ApprovalQueueError:
                fd = approval_queue._open_file(self.dir_fd, LOCK, flags)  # lost a creation race
            _need(fd is not None, "journal_io")
        deadline = time.monotonic() + LOCK_SECONDS
        while True:
            try:
                fcntl.flock(fd, (fcntl.LOCK_EX if self.write else fcntl.LOCK_SH) | fcntl.LOCK_NB)
                return fd
            except BlockingIOError:
                if time.monotonic() > deadline:
                    os.close(fd)
                    raise MailDraftError("journal_busy") from None
                time.sleep(0.02)
            except OSError:
                os.close(fd)
                raise MailDraftError("journal_io") from None

    def rows(self):
        """Every journal row in order; a truncated tail or any malformed row refuses."""
        if self.dir_fd is None:
            return []
        try:
            fd = approval_queue._open_file(self.dir_fd, JOURNAL, os.O_RDONLY)
        except approval_queue.ApprovalQueueError as error:
            raise _mapped(error) from None
        if fd is None:
            return []
        try:
            _need(os.fstat(fd).st_size <= MAX_JOURNAL, "journal_invalid")
            chunks = []
            while True:
                chunk = os.read(fd, 1 << 20)
                if not chunk:
                    break
                chunks.append(chunk)
        except OSError:
            raise MailDraftError("journal_io") from None
        finally:
            os.close(fd)
        raw = b"".join(chunks)
        if not raw:
            return []
        _need(raw.endswith(b"\n"), "journal_invalid")
        out = []
        for line in raw.split(b"\n")[:-1]:
            try:
                row = approval_queue._strict_load(line, "journal_invalid")
            except approval_queue.ApprovalQueueError:
                raise MailDraftError("journal_invalid") from None
            _need(isinstance(row, dict) and row.get("schema") == SCHEMA and isinstance(row.get("queue_id"), str)
                  and type(row.get("revision")) is int and row.get("state") in STATES
                  and isinstance(row.get("at"), str), "journal_invalid")
            out.append(row)
        return out

    def append(self, rows):
        data = b"".join((approval_queue._canon(r) + "\n").encode("utf-8") for r in rows)
        try:
            approval_queue._append_atomic(self.dir_fd, JOURNAL, data, MAX_JOURNAL)  # whole or nothing, as the queue
        except approval_queue.ApprovalQueueError as error:
            raise _mapped(error) from None
        except OSError:
            raise MailDraftError("journal_io") from None


def _latest(rows):
    out = {}
    for row in rows:
        out[(row["queue_id"], row["revision"])] = row
    return out


def placements(project):
    """Read-only fold: the latest journal row per (queue_id, revision). Creates nothing."""
    with _Journal(project, False) as journal:
        latest = _latest(journal.rows())
    return [latest[k] for k in sorted(latest)]


# ---- sent from the organizer's own mail program (read-only) --------------------------------

MAIL_HISTORY = "mail-history"
MAX_RECEIPT = 1024 * 1024
PACIFIC = "America/Los_Angeles"


def _receipts(project):
    """Every readable mail-history receipt; a link, special, oversized or malformed one is skipped."""
    root = os.path.join(project, MAIL_HISTORY, "receipts")
    try:
        names = sorted(n for n in os.listdir(root) if n.endswith(".json"))
    except OSError:
        return []
    out = []
    for name in names:
        path = os.path.join(root, name)
        try:
            info = os.lstat(path)
            if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_RECEIPT:
                continue
            with open(path, "rb") as handle:
                data = json.loads(handle.read())
        except (OSError, ValueError, RecursionError):
            continue
        if isinstance(data, dict) and isinstance(data.get("headers"), dict) and isinstance(data.get("folder"), str):
            out.append(data)
    return out


def _header(receipt, name):
    for key, value in receipt["headers"].items():
        if isinstance(key, str) and key.lower() == name:
            return " ".join(v for v in (value if isinstance(value, list) else [value]) if isinstance(v, str))
    return ""


def _recipients_and_subject(receipt):
    """(To, Cc and Bcc address sets, subject) as the mailbox stored them; None without a To address or subject.
    Each header is compared on its own, so an added, dropped or moved Cc/Bcc address is a different message."""
    def addresses(name):
        return frozenset(a.casefold() for _, a in getaddresses([_header(receipt, name)]) if _ADDR.fullmatch(a))
    to, cc, bcc = addresses("to"), addresses("cc"), addresses("bcc")
    subject = " ".join(_header(receipt, "subject").split()).casefold()
    return (to, cc, bcc, subject) if to and subject else None


def _filed(receipt):
    try:
        return datetime.strptime(receipt.get("internaldate"), "%d-%b-%Y %H:%M:%S %z").astimezone(timezone.utc)
    except (TypeError, ValueError):
        return None


def _between_polls(placement, draft, placed_at, sent):
    """The app can remove the draft and rewrite Message-ID before our next poll.

    Recover the missing Drafts header evidence only if we can reproduce the exact bytes
    originally appended. A found-existing row does not attest to an observed APPEND.
    """
    if (not draft or draft.get("kind") != approval_queue.CORRESPONDENCE or draft.get("status") != "approved"
            or draft.get("approval_unverified") or draft.get("edit_pending") or placement["state"] != "placed"
            or placement.get("threaded") is not False):
        return None
    from .draft_import import validate_envelope
    try:
        stamp = datetime.strptime(draft["updated_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        env = validate_envelope(draft["evidence"]["envelope"])
        if stamp > placed_at or env["thread_item_id"] is not None:
            return None
        expected = _recipients_and_subject({"headers": {"To": env["to"], "Subject": env["subject"]}})
        choices = [r for r, at in sent if at >= placed_at and r["folder"] == "Sent"
                   and _recipients_and_subject(r) == expected]
        if not expected or len(choices) != 1:
            return None
        receipt, = choices
        if _header(receipt, "cc") or _header(receipt, "bcc"):
            return None
        (_, sender), = getaddresses([_header(receipt, "from")])
        if not _ADDR.fullmatch(sender) or message_id(draft["id"], draft["revision"], sender) != placement["message_id"]:
            return None
        raw = build_message(draft, None, sender, now=stamp)
        if fingerprint(raw) == placement.get("fingerprint"):
            return receipt
    except (MailDraftError, approval_queue.ApprovalQueueError, KeyError, TypeError, ValueError, AttributeError):
        return None
    return None


def _current_approvals(project, queue):
    """Only reconstruction needs the queue. A broken queue must not hide the placement history."""
    try:
        if queue is None:
            queue = approval_queue.load_queue(project)
        return {(r["id"], r["revision"]): r for r in queue}
    except (approval_queue.ApprovalQueueError, OSError, ValueError, KeyError, TypeError):
        return {}


def sent_from_mail(project, rows, *, queue=None):
    """``rows`` (from ``placements``) with ``sent_from_mail`` {folder, uid, at} on each placed draft that the
    organizer sent from a mail program, read from the synced mail history. Reads only; writes and sends nothing.

    The draft we placed is found in its own folder by Message-ID, or reproduced from its approval and placement
    when it was sent before the first Drafts poll. A Sent-folder copy filed after the placement
    matches it when it keeps that Message-ID, or has exactly the same To, Cc, Bcc and subject (mail programs give a
    sent message a new Message-ID). A Sent copy that keeps a draft's Message-ID belongs to that draft only. A Sent
    copy that matches more than one draft not already matched to an earlier Sent copy marks none of them. Missing or
    unreadable history leaves the rows unchanged."""
    receipts = _receipts(project)
    sent = [(r, _filed(r)) for r in receipts if r["folder"].lower().startswith("sent")]
    sent = [(r, at) for r, at in sent if at is not None]
    if not sent:
        return rows
    ours = {}
    for r in receipts:
        if not r["folder"].lower().startswith("sent"):
            for mid in _MSGID.findall(_header(r, "message-id")):
                ours.setdefault((r["folder"], mid), set()).add(_recipients_and_subject(r))
    current = None
    # Never let the recovery rule compete with a retained placement Message-ID.
    placed_ids = {r["message_id"] for r in rows if isinstance(r.get("message_id"), str)}
    retained = {mid for r, _ in sent for mid in _MSGID.findall(_header(r, "message-id")) if mid in placed_ids}
    rewritten = [(r, at) for r, at in sent if _MSGID.fullmatch(_header(r, "message-id"))
                 and _header(r, "message-id") not in placed_ids]
    claims = {}
    for index, row in enumerate(rows):
        mid = row.get("message_id")
        if row.get("state") not in ("placed", "found_existing") or not isinstance(mid, str):
            continue
        try:
            placed_at = datetime.strptime(row["at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        except (KeyError, TypeError, ValueError):
            continue
        folder = row.get("folder")
        observed = ours.get((folder, mid)) if isinstance(folder, str) and folder else set()
        keys = (observed or set()) - {None}
        recovered = None
        if observed is None and mid not in retained and rewritten:
            if current is None:
                current = _current_approvals(project, queue)
            draft = current.get((row["queue_id"], row["revision"]))
            recovered = _between_polls(row, draft, placed_at, rewritten)
        for receipt, at in sent:
            by_id = mid in _MSGID.findall(_header(receipt, "message-id"))
            if at >= placed_at and (by_id
                                    or receipt is recovered
                                    or (len(keys) == 1 and _recipients_and_subject(receipt) in keys)):
                claims.setdefault((receipt["folder"], str(receipt.get("uid"))), []).append(
                    (index, receipt, at, by_id))
    # A draft is sent once. Sent copies are read oldest first, and a draft already matched to an earlier copy
    # does not compete for a later one: a follow-up letter with the same To and subject as a letter already
    # sent is not left ambiguous with it (AGE-893, 12-19: three sent follow-ups stayed "Approved").
    # A copy that keeps a draft's own Message-ID is that draft's, never another draft's.
    found = {}
    for matches in sorted(claims.values(), key=lambda m: (m[0][2], m[0][1]["folder"], str(m[0][1].get("uid")))):
        open_ = [m for m in ([m for m in matches if m[3]] or matches) if m[0] not in found]
        if len(open_) == 1:
            index, receipt, at, _ = open_[0]
            found[index] = (receipt, at)
    return [dict(row, sent_from_mail={"folder": found[i][0]["folder"], "uid": found[i][0].get("uid"),
                                      "at": _stamp(found[i][1])}) if i in found else row
            for i, row in enumerate(rows)]


def gone_from_drafts(project, rows):
    """``rows`` with ``left_drafts`` True on each unsent copy, a superseded one too, that the mail history saw in its
    Drafts folder and the last complete sync no longer lists there (moved to Trash or removed). A listed draft that is
    not one of our own copies and has the same recipients and subject keeps the row: a mail program can save an edited
    copy under a new Message-ID. Reads only. An unreadable, unfinished or failed sync, a listed draft without its
    receipt, or a sync that moved while the history was read changes nothing."""
    status = Path(project) / MAIL_HISTORY / "SYNC-STATUS.json"
    try:
        raw = ask_ledger.read(status, private=False)
        sync = approval_queue._strict_load(raw, "mail_sync")
        if sync["success"] is not True or sync["in_progress"] is not False or sync["failures"] != []:
            return rows
        listed = ask_ledger._receipts(sync, [])  # {(folder, uidvalidity, uid): sha256}, counted per folder
        folders = {f["folder"] for f in sync["folders"]}
        history = _receipts(project)
        if ask_ledger.read(status, private=False) != raw:
            return rows
    except ask_ledger.ERRORS:
        return rows
    saw, filed = {}, {}
    for receipt in history:
        if not {"uid", "uidvalidity"} <= receipt.keys():
            continue
        filed[ask_ledger._key(receipt)] = receipt
        for mid in _MSGID.findall(_header(receipt, "message-id")):
            saw.setdefault((receipt["folder"], mid), set()).add(_recipients_and_subject(receipt))
    ours = {r["message_id"] for r in rows if isinstance(r.get("message_id"), str)}

    def left(row):
        folder, mid = row.get("folder"), row.get("message_id")
        if (row.get("state") not in DONE or row.get("sent_from_mail") or folder not in folders
                or not isinstance(mid, str) or (folder, mid) not in saw):
            return False
        now = [filed.get(key) for key in listed if key[0] == folder]
        if any(r is None for r in now):
            return False
        same = saw[(folder, mid)] - {None}
        for receipt in now:
            ids = set(_MSGID.findall(_header(receipt, "message-id")))
            if mid in ids or (not ids & ours and _recipients_and_subject(receipt) in same):
                return False
        return True

    return [dict(row, left_drafts=True) if left(row) else row for row in rows]


def sent_note(row):
    """Plain words for a draft sent from the mail program, or None."""
    sent = row.get("sent_from_mail") if isinstance(row, dict) else None
    if not isinstance(sent, dict):
        return None
    try:
        when = datetime.strptime(sent["at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except (KeyError, TypeError, ValueError):
        return None
    local = when.astimezone(ZoneInfo(PACIFIC))
    return "Sent from your mail on %s %d, %d at %d:%02d %s." % (
        local.strftime("%b"), local.day, local.year, local.hour % 12 or 12, local.minute, local.strftime("%p"))


# ---- placement -----------------------------------------------------------------------------

def _row(row, state, at, **extra):
    base = {"schema": SCHEMA, "queue_id": row["id"] if "id" in row else row["queue_id"], "revision": row["revision"],
            "state": state, "at": _stamp(at)}
    base.update(extra)
    return base


def _imap_ok(result, code):
    _need(isinstance(result, tuple) and result and result[0] == "OK", code)
    return result[1] if len(result) > 1 else None


def _stable_date(row, now):
    """The Date header comes from the row's own last-event time, so a retry after a lost journal write
    rebuilds byte-identical message bytes (the fingerprint then matches the message already in the mailbox)."""
    try:
        return datetime.strptime(row["updated_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except (KeyError, TypeError, ValueError):
        return now


def _conditional(row):
    return (row.get("approval_evidence") or {}).get("drafts_click") is True


def _place_one(client, config, row, thread, reason, now, *, project):
    mid = message_id(row["id"], row["revision"], config["from_addr"])
    raw = build_message(row, thread, config["from_addr"], now=_stable_date(row, now))
    found = _imap_ok(client.uid("SEARCH", None, "HEADER", "Message-ID", imap_intake._quote(mid)), "imap_search_failed")
    exists = bool(found and found[0] and found[0].split())
    if _conditional(row):
        # A recorded exact placement was skipped before connecting. A bare Message-ID
        # hit after an interrupted append cannot certify its contents. Do not append again.
        _need(not exists, "drafts_copy_unconfirmed")
        signed = row["approval_evidence"]["signed_revision"]
        _need(signed + 1 == row["revision"], "exact_revision_not_current")
        try:
            approval_queue.require_drafts_edit_review(project, {**row, "status": "pending", "revision": signed},
                                                     placement_revision=row["revision"])
        except approval_queue.ApprovalQueueError:
            raise MailDraftError("drafts_checks_not_clear") from None
    if not exists:
        _imap_ok(client.append(imap_intake._quote(config["folder"]), "(\\Draft)", now, raw), "imap_append_failed")
    return _row(row, "found_existing" if exists else "placed", now, message_id=mid, folder=config["folder"],
                fingerprint=fingerprint(raw), threaded=thread is not None,
                thread_reason=None if thread is not None else reason)


_HEX64 = re.compile(r"[0-9a-f]{64}")
_REVISION = re.compile(r"[0-9]{1,9}")  # ASCII digits only; no sign, space or other numeral


def _revision_argv(argv):
    """``argv`` with its single ``--revision`` rewritten as ``--revision=VALUE``, or None if the request is malformed.

    Done before argparse, which would exit 2 with a usage line (and echo the rejected text). Every occurrence counts,
    including argparse's unambiguous abbreviations (``--rev``): a missing value, a repeated option or a value that
    is not 1-9 ASCII digits is malformed, so a second occurrence can never overwrite a first one unnoticed. The
    value is glued on so a leading-dash value is never read as an option."""
    out, seen, i = [], 0, 0
    while i < len(argv):
        token = argv[i]
        if token == "--":
            return out + argv[i:]
        name, eq, value = token.partition("=")
        if len(name) >= 3 and name.startswith("--") and "--revision".startswith(name):
            seen += 1
            if not eq:
                if i + 1 >= len(argv):
                    return None
                i += 1
                value = argv[i]
            if seen > 1 or _REVISION.fullmatch(value) is None:
                return None
            out.append("--revision=" + value)
        else:
            out.append(token)
        i += 1
    return out


def _exact_row(queue, only_id, only_revision):
    """The one row an exact (queue ID, revision) request names, or a refusal before anything is opened for writing.

    The revision is the one the reviewer saw (for example in ``reply_placement_preview``). An edit, a re-approval
    or a cancellation after that review moves the row to another revision, so the request is refused instead of
    placing text nobody reviewed for placement."""
    _need(isinstance(only_id, str) and _HEX64.fullmatch(only_id) is not None
          and type(only_revision) is int and only_revision >= 0, "exact_request_invalid")
    row = next((r for r in queue if r["id"] == only_id), None)
    if row is None:
        raise MailDraftError("exact_id_unknown")
    _need(row["kind"] not in draft_templates.NON_MAIL_KINDS, "exact_not_mail")
    _need(row["revision"] == only_revision, "exact_revision_not_current")
    _need(row["status"] == "approved", "exact_not_approved")
    return row


def _parent_message_id(project, row):
    """The agency Message-ID this row would be threaded under, or None (no thread, or it cannot be resolved)."""
    try:
        thread = _thread_for(project, row)[0]
    except MailDraftError:
        return None
    return None if thread is None else thread["message_id"]


def _refuse_shared_target(project, queue, row):
    """Refuse an exact request whose agency message is also answered by another approved, not yet placed mail row.

    ``reply_placement_preview`` reports the same condition as ``target_shared``, but a second approval can land
    after a successful preview. The caller holds the shared queue lock, so the rows checked here are the rows that
    exist until the placement ends. Like the preview, rows are compared by the resolved agency Message-ID (replies
    to different attachments of one message count) and placed rows are not competitors. A row whose thread cannot
    be resolved answers no message here; its own placement still journals that failure."""
    parent = _parent_message_id(project, row)
    if parent is None:
        return
    latest = {(p["queue_id"], p["revision"]): p for p in placements(project)}
    for other in queue:
        if (other["id"] != row["id"] and other["status"] == "approved"
                and other["kind"] not in draft_templates.NON_MAIL_KINDS
                and latest.get((other["id"], other["revision"]), {}).get("state") not in DONE
                and _parent_message_id(project, other) == parent):
            raise MailDraftError("exact_target_shared")


def place(project, config, *, factory=mail_poll.default_connect, now=None, only_id=None, only_revision=None,
          dry_run=False):
    """Place every approved, not yet placed row (or only ``only_id``). Content-free summary; never sends.

    With ``only_revision`` the request is exact: ``only_id`` must be a full queue ID whose current revision is
    ``only_revision`` and approved, otherwise ``MailDraftError`` is raised and nothing is written or connected.
    An exact request is also refused (``exact_target_shared``) while another approved, not yet placed mail row
    answers the same agency message. Without ``only_revision`` the behaviour is unchanged (``only_id`` alone places
    whichever revision is approved now)."""
    now = now or _now()
    with contextlib.ExitStack() as hold:
        if only_revision is None:
            queue = approval_queue.load_queue(project)
            guarded = {(r["id"], r["revision"]) for r in queue if _conditional(r)
                       and (only_id is None or only_id == r["id"])}
            if guarded and guarded.difference((r["queue_id"], r["revision"]) for r in placements(project)
                                              if r["state"] in DONE):
                # Bulk may decline an item that changed after the first read, never
                # silently substitute a newer revision or approve more rows.
                current = {r["id"]: r for r in hold.enter_context(approval_queue.held_queue(project))}
                queue = [r for r in queue if not _conditional(r) or current.get(r["id"]) == r]
        else:
            # The shared queue lock stays held until placement ends, so an edit, a new approval or a cancellation
            # cannot complete between this validation and the Drafts append: it waits, then gets queue_busy.
            held = hold.enter_context(approval_queue.held_queue(project))
            row = _exact_row(held, only_id, only_revision)
            _refuse_shared_target(project, held, row)
            queue = [row]
        return _place_rows(project, config, queue, factory, now, only_id, dry_run)


def _place_rows(project, config, queue, factory, now, only_id, dry_run):
    rows = [r for r in queue if r["status"] == "approved" and r["kind"] not in draft_templates.NON_MAIL_KINDS
            and not r["approval_evidence"].get("send")  # letter_send.py has this one: a copy in Drafts invites a second send
            and (only_id is None or r["id"] == only_id)]
    summary = {"placed": 0, "existing": 0, "failed": 0, "skipped": 0}
    with _Journal(project, not dry_run) as journal:
        latest = _latest(journal.rows())
        todo = [r for r in rows if latest.get((r["id"], r["revision"]), {}).get("state") not in DONE]
        summary["skipped"] = len(rows) - len(todo)
        if dry_run:
            summary["would_place"] = len(todo)
            return summary
        clean = []
        for row in todo:
            if draft_residue.codes(row["body"]):
                journal.append([_row(row, "failed", now, code="body_has_draft_residue")])
                summary["failed"] += 1
            else:
                clean.append(row)
        todo = clean
        if not todo:
            return summary
        client = None
        try:
            try:
                client = mail_poll.connect(config, factory)
                _imap_ok(client.select(imap_intake._quote(config["folder"])), "imap_select_failed")
            except mail_poll.Refused as error:
                return _fail_all(journal, todo, summary, error.args[0], now)
            except MailDraftError as error:
                return _fail_all(journal, todo, summary, error.code, now)
            except (imaplib.IMAP4.error, OSError, EOFError):
                return _fail_all(journal, todo, summary, "imap_failed", now)
            for row in todo:
                try:
                    thread, reason = _thread_for(project, row)
                    result = _place_one(client, config, row, thread, reason, now, project=project)
                except MailDraftError as error:
                    journal.append([_row(row, "failed", now, code=error.code)])
                    summary["failed"] += 1
                    continue
                except (imaplib.IMAP4.error, OSError, EOFError):
                    journal.append([_row(row, "failed", now, code="imap_failed")])
                    summary["failed"] += 1
                    continue
                extra = [_row(old, "superseded", now, message_id=old.get("message_id"), folder=old.get("folder"),
                              fingerprint=old.get("fingerprint"), threaded=old.get("threaded"),
                              superseded_by=row["revision"])
                         for (qid, rev), old in sorted(_latest(journal.rows()).items())
                         if qid == row["id"] and rev < row["revision"] and old["state"] in ("placed", "found_existing")]
                journal.append([result] + extra)
                summary["existing" if result["state"] == "found_existing" else "placed"] += 1
        finally:
            if client is not None:
                try:
                    client.logout()
                except (imaplib.IMAP4.error, OSError, EOFError):
                    pass
    return summary


def _fail_all(journal, todo, summary, code, now):
    journal.append([_row(r, "failed", now, code=str(code)[:80]) for r in todo])
    summary["failed"] += len(todo)
    return summary


# ---- command line --------------------------------------------------------------------------

def main(argv=None):
    parser = argparse.ArgumentParser(prog="records mail-drafts",
                                     description="Place approved reply drafts in the Drafts mailbox. Sends nothing.")
    sub = parser.add_subparsers(dest="action", required=True)
    place_p = sub.add_parser("place")
    place_p.add_argument("--project", required=True)
    place_p.add_argument("--config", required=True, help="owner-only mailbox config with an explicit Drafts folder")
    place_p.add_argument("--dry-run", action="store_true", help="connect nowhere and write nothing")
    place_p.add_argument("--queue-id", help="place only this exact 64-hex queue ID (requires --revision)")
    place_p.add_argument("--revision", help="the exact reviewed revision of --queue-id; refused if the "
                                                      "row has since been edited, approved again or cancelled")
    list_p = sub.add_parser("list")
    list_p.add_argument("--project", required=True)
    argv = list(sys.argv[1:] if argv is None else argv)
    argv = _revision_argv(argv)
    if argv is None:  # before argparse can print usage or echo the text; content-free like every other refusal
        print("exact_request_invalid", file=sys.stderr)
        return 1
    args = parser.parse_args(argv)
    try:
        if args.action == "list":
            for r in placements(args.project):
                print(json.dumps({k: r.get(k) for k in ("queue_id", "revision", "state", "folder", "threaded",
                                                        "thread_reason", "message_id", "fingerprint", "code",
                                                        "superseded_by", "at")}, sort_keys=True))
            return 0
        _need((args.queue_id is None) == (args.revision is None), "exact_request_invalid")
        config = load_config(args.config)
        print(json.dumps(place(args.project, config, dry_run=args.dry_run, only_id=args.queue_id,
                               only_revision=None if args.revision is None else int(args.revision)), sort_keys=True))
    except (MailDraftError, approval_queue.ApprovalQueueError) as error:
        print(error.code, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
