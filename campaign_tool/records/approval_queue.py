"""Private append-only review journal for drafted records replies. Nothing here sends anything.

Store: ``<project>/approvals/queue.jsonl`` (dir 0700, journal 0600, lock ``.lock``). Events are only
appended; the current row of each draft is the fold of its events. Approval is an SSH signature
(``campaign_tool.approval``) over ``approval_payload``; it marks the draft approved-to-send for a
human and authorizes no outbound action by itself. Refusals raise ApprovalQueueError(code) with a
content-free message.
"""
import argparse
import contextlib
import difflib
import errno
from itertools import islice
import fcntl
import hashlib
import json
import os
import re
import stat
import sys
import time
from datetime import datetime, timezone

from .. import approval, phone_approval
from . import campaign_config, draft_templates
from .outcomes import unmatched

SCHEMA = "records-approval-event-v1"
SCOPE = "records-draft-review-v1"
MAX_EVENT = 256 * 1024
MAX_BODY = draft_templates.MAX_BODY_BYTES
MAX_JOURNAL = 64 * 1024 * 1024
MAX_SOURCE = 64 * 1024 * 1024
LOCK_SECONDS = 5.0
PIPELINE_ACTOR = "records-pipeline"
PHONE_FIELD = "phone_envelope"  # an approve proof made by a phone tap (A6) keeps the exact envelope the phone signed
DELEGATION = "delegation"  # AGE-2432: an approve proof for a first message tie made on G's batch approval (no signature)
TIE_BATCH = "delegated_tie_batch"  # the journal action: one entry carries the whole approved batch
DELEGATION_REF = re.compile(r"[A-Z][A-Z0-9]*-[0-9]+#[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")  # G's approving comment
HEX64 = re.compile(r"[0-9a-f]{64}")
MAX_BATCH = 1000
# AGE-2432: the exact tie batches G approved, pinned by an independently reviewed change (never added at run time, never
# removed): G's approving message -> sha256 of the batch's canonical JSON (queue ids, message shas, revisions, choices),
# established from the proposal G approved against the console export before filing. Any other item, choice or revision
# is another digest: refused before anything is written.
APPROVED_TIE_BATCHES = {
    # G 12-09 08:50 "approval all" to reconcile-1208/TIES-1208.md (140 ties), export 20261209T171237Z; a batch digest,
    # not a credential
    "AGE-2095#a6f2839a-57c6-4d9a-986f-6dc0953d00f3": (
        "585370220df370bf"  # pragma: allowlist secret
        "54b1bec44ab20b3d"  # pragma: allowlist secret
        "aed803758ec772a9"  # pragma: allowlist secret
        "41f5479ca8813e08"  # pragma: allowlist secret
    ),
    # G 12-09 20:43 PST "Approve drop" to reconcile-1208/TIES-DROP-1209.md (49 ties of the records G downloaded and
    # dropped 12-09), export 20261210T044255Z; a batch digest, not a credential
    "AGE-2095#d206dce2-af48-48ab-9336-d901d4443bc8": (
        "7486eb6c3ee6be3a"  # pragma: allowlist secret
        "668f0f3da0b59dc2"  # pragma: allowlist secret
        "b3484b6bdf4123e8"  # pragma: allowlist secret
        "614d878a513c4848"  # pragma: allowlist secret
    ),
}
CORRESPONDENCE = "correspondence-draft"  # draft_import.KIND (draft_import imports this module)
# AGE-746: the exact correspondence drafts G approved in one chat message to be placed as UNSENT Drafts, pinned by an
# independently reviewed change (never added at run time, never removed): G's approving message -> the sha256 of each
# draft's approval payload, the very bytes his signature would sign (project, queue id, revision, agency, request,
# item, kind, body and evidence with the envelope). Any edit is another digest. Placement only: G sends from
# the Drafts folder himself.
APPROVED_DRAFTS = {
    # G 12-10 08:18 PST "1. Approve all. You can create drafts in the outboumd folder and ill send when ready" to the
    # six letters of AGE-2095#1ee26e03; these five at revision 0 (Pismo 987ba8f4 follows separately: G asked for a
    # second recipient and a mail check first). Payload digests, not credentials.
    "AGE-2095#315ae184-fe5b-4b06-a294-6fbfb749b5d1": frozenset((
        # State Parks 26-618 120a1214
        "b74454a8e54a9589" "4c56caf53217cbbd" "2071876303b4dbc5" "d67a3dd171d8ee38",  # pragma: allowlist secret
        # Sheriff 26-467 bc25bf0d
        "200385b955a20f0a" "554a9102249a8d70" "454e0fb2e6e16778" "8d7724b71c695368",  # pragma: allowlist secret
        # County Planning 26-467 69671301
        "fc73d1338bc8581d" "47bbf7ad0e0ccc83" "845de8dfafb3bf3d" "cce7579c6ec46396",  # pragma: allowlist secret
        # Sheriff 26-348 352909f4
        "2d51992266c02c26" "1d9ee60d72798ca5" "da26e23cb34cacd6" "ddfd5c571037bc16",  # pragma: allowlist secret
        # Cal Poly 80387fb0
        "129763c2e7ed1c35" "a551d8c522887a00" "ca3d55af8a585edc" "ccf0787438afab76",  # pragma: allowlist secret
    )),
    # G 12-10 09:2x "yes keep mail both those email then pleasew" (the Pismo letter of the same approval, To both
    # cityclerk@ and ekirkwood@): the both-recipient import ec85cbd6 at revision 0, text unchanged, replacing 987ba8f4.
    "AGE-2095#f3331f21-9093-4334-a0b0-ddb0f72cec1e": frozenset((
        "d9d502d8e3365cf2" "6fbec1c2b390a302" "e77d0d16f4d552f8" "6d9dfc1c2f901920",  # pragma: allowlist secret
    )),
    # G 12-11 12:55 PST card 33 "Parks yes": the State Parks 26-618 letter (120a1214) bounced 12-11 (550 5.1.10, the
    # Aug 12 sender's address no longer exists); the same reviewed text and subject, To only the DPR Legal Office PRA
    # address in the department's published PRA guidelines: import fd35f518 at revision 0.
    "AGE-746#c13deb44-e67c-4885-ae5d-6eef707181e5": frozenset((
        "3df49ee0a786e548" "086117480f5d5336" "bda699c0b9bbe5f3" "890d2477e7d7dce6",  # pragma: allowlist secret
    )),
}


# Committed and visible, but the directory sync after the commit failed (durability uncertain): not a no-write refusal
# and not ordinary success. Callers report it and stop dependent actions; a later read shows what survived.
UNSYNCED = "queue_unsynced"


class ApprovalQueueError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


def _need(condition, code):
    if not condition:
        raise ApprovalQueueError(code)


def _now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _canon(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def link_supersedes(row):
    """The fingerprint of the link line a ``message_link`` row replaces, taken from its (signed) evidence; None for any
    other row and for an ordinary tie. A malformed fingerprint refuses with ``invalid_draft``."""
    if not isinstance(row, dict) or row.get("kind") != draft_templates.MESSAGE_LINK or not isinstance(row.get("evidence"), dict):
        return None
    value = row["evidence"].get("supersedes")
    if value is None:
        return None
    _need(isinstance(value, str) and unmatched.HEX64.fullmatch(value), "invalid_draft")
    return value


def draft_id(item_id, kind, *, supersedes=None):
    """Identity of one decision. Only a message-tie replacement carries ``supersedes`` (the fingerprint of the link line
    it replaces); without it the identity is exactly ``[item_id, kind]`` as before."""
    return hashlib.sha256(_canon([item_id, kind] if supersedes is None else [item_id, kind, supersedes]).encode()).hexdigest()


def _snapshot_id(snap):
    """The identity a draft snapshot must have, its replacement discriminator coming only from its own evidence."""
    return draft_id(snap.get("item_id"), snap.get("kind"), supersedes=link_supersedes(snap))


def _strict_load(raw, code):
    def pairs(items):
        keys = [k for k, _ in items]
        if len(keys) != len(set(keys)):
            raise ValueError("duplicate key")
        return dict(items)

    def refuse(_):
        raise ValueError("nonfinite")
    try:
        return json.loads(raw.decode("utf-8"), object_pairs_hook=pairs, parse_constant=refuse)
    except (ValueError, UnicodeDecodeError, RecursionError) as error:
        raise ApprovalQueueError(code) from error


# ---- private filesystem access -------------------------------------------------------------

def _open_chain(path):
    """Open ``path`` as a directory fd, refusing a symlink at any component."""
    fd = os.open("/", os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in [p for p in os.path.abspath(path).split("/") if p]:
            nxt = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = nxt
        return fd
    except OSError as error:
        os.close(fd)
        raise ApprovalQueueError("queue_io") from error


def _private(info, directory):
    kind_ok = stat.S_ISDIR(info.st_mode) if directory else (stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
    return kind_ok and info.st_uid == os.geteuid() and not info.st_mode & 0o077


def _refusal(error, dir_fd, name, directory, write):
    """Fixed code for a failed open or create. A reader keeps queue_invalid. A writer tells a permission or read-only
    denial (queue_unwritable) and other I/O (queue_io) from a structurally unsafe entry (queue_invalid); an entry
    that exists and is observably unsafe (symlink, other owner, group/other bits) always wins over the denial."""
    if not write:
        return "queue_invalid"
    if error.errno in (errno.ELOOP, errno.ENOTDIR, errno.EISDIR, errno.ENXIO):
        return "queue_invalid"
    if error.errno not in (errno.EACCES, errno.EPERM, errno.EROFS):
        return "queue_io"
    try:
        info = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)  # diagnosis only; never reopened or trusted
    except OSError:
        return "queue_unwritable"
    return "queue_unwritable" if _private(info, directory) else "queue_invalid"


def _open_approvals(root_fd, create):
    try:
        if create:
            try:
                os.mkdir("approvals", 0o700, dir_fd=root_fd)
            except FileExistsError:
                pass
        fd = os.open("approvals", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=root_fd)
    except FileNotFoundError:
        return None
    except OSError as error:
        raise ApprovalQueueError(_refusal(error, root_fd, "approvals", True, create)) from error
    if not _private(os.fstat(fd), True):
        os.close(fd)
        raise ApprovalQueueError("queue_invalid")
    return fd


def _open_file(dir_fd, name, flags, create=False, write=False):
    """Open without ever blocking (a FIFO would otherwise stall the open), then validate the descriptor.
    ``write`` says the caller is a writer: the open flags alone cannot (the lock is opened O_RDWR by readers too)."""
    try:
        fd = os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK | (os.O_CREAT | os.O_EXCL if create else 0),
                     0o600, dir_fd=dir_fd)
    except FileNotFoundError:
        return None
    except OSError as error:  # includes ENXIO for a write-open of a FIFO that has no reader
        raise ApprovalQueueError(_refusal(error, dir_fd, name, False, write)) from error
    try:
        private = _private(os.fstat(fd), False)
    except OSError as error:
        os.close(fd)
        raise ApprovalQueueError("queue_invalid") from error
    if not private:
        os.close(fd)
        raise ApprovalQueueError("queue_invalid")
    return fd


def _read_capped(fd, cap):
    """Read until EOF, requesting at most the bytes still allowed; returns at most cap + 1 bytes."""
    chunks, consumed = [], 0
    while consumed <= cap:
        chunk = os.read(fd, min(1 << 20, cap + 1 - consumed))
        if not chunk:
            break
        chunks.append(chunk)
        consumed += len(chunk)
    return b"".join(chunks)


def _lock(dir_fd, exclusive):
    """Return a locked fd (None for a reader of an absent store)."""
    flags = os.O_RDWR
    fd = _open_file(dir_fd, ".lock", flags, write=exclusive)
    if fd is None:
        if not exclusive:
            return None
        try:
            fd = _open_file(dir_fd, ".lock", flags, create=True, write=True)
        except ApprovalQueueError as error:
            if not isinstance(error.__cause__, FileExistsError):
                raise  # a denial or other fault is the diagnosis, not a lost race
            fd = _open_file(dir_fd, ".lock", flags, write=True)  # lost a creation race
        _need(fd is not None, "queue_io")
    deadline = time.monotonic() + LOCK_SECONDS
    while True:
        try:
            fcntl.flock(fd, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB)
            return fd
        except BlockingIOError:
            if time.monotonic() > deadline:
                os.close(fd)
                raise ApprovalQueueError("queue_busy")
            time.sleep(0.02)
        except OSError as error:
            os.close(fd)
            raise ApprovalQueueError("queue_io") from error


def _batch_append_bytes(events):
    lines = [_canon(event).encode("utf-8") for event in events]
    _need(all(len(line) <= MAX_EVENT for line in lines), "invalid_draft")
    return b"".join(line + b"\n" for line in lines)


def _check_append_capacity(journal_size, data):
    _need(journal_size + len(data) <= MAX_JOURNAL, "queue_invalid")


def _append_atomic(dir_fd, name, data, cap):
    """Append ``data`` to the journal ``name`` in ``dir_fd`` (exclusive lock held) in one atomic step, never writing the
    journal in place: its bytes plus ``data`` go to a fresh private temp file, which is synced and renamed over it, then
    the directory is synced. A failed write, sync or rename, a failed cleanup or a crash at any point leaves the old
    journal or the new one whole, never a partial batch or torn line, with nothing to roll back; a leftover temp file
    is never read and the next append replaces it. Past ``cap``: queue_invalid, nothing written. Raises OSError only
    before the rename (nothing written). After the rename the batch is committed and visible; if the directory sync
    then fails it raises ``queue_unsynced``: committed, but a crash could still bring back the old journal, so the
    caller reports that outcome and takes no dependent action (never ordinary success, never a no-write refusal).
    Later sessions, in any process, act on it only after their own directory sync succeeds (``_confirm_durable``)."""
    tmp = "." + name + ".tmp"
    fd = _open_file(dir_fd, name, os.O_RDONLY, write=True)
    old = b""
    if fd is not None:
        try:
            old = _read_capped(fd, cap)
        finally:
            os.close(fd)
    _need(len(old) + len(data) <= cap, "queue_invalid")
    try:
        os.unlink(tmp, dir_fd=dir_fd)  # left by an interrupted append; never read
    except FileNotFoundError:
        pass
    fd = _open_file(dir_fd, tmp, os.O_WRONLY, create=True, write=True)
    if fd is None:
        raise ApprovalQueueError("queue_io")  # the directory vanished under the lock
    try:
        try:
            view = memoryview(old + data)
            while view:
                view = view[os.write(fd, view):]
            os.fsync(fd)
        finally:
            os.close(fd)
        os.rename(tmp, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
    except BaseException:
        try:
            os.unlink(tmp, dir_fd=dir_fd)
        except OSError:
            pass  # harmless: never read, replaced by the next append
        raise
    # The rename is the commit point: from here every reader sees the whole new batch, so nothing below may report a
    # no-write refusal. The directory sync hardens the commit against a crash. If it fails, the batch is committed but
    # not durable (a crash can bring back the whole old journal, never a partial batch): a distinct outcome.
    try:
        os.fsync(dir_fd)
    except OSError as error:
        raise ApprovalQueueError(UNSYNCED) from error


def _confirm_durable(dir_fd):
    """Durability barrier, run by every session on the approvals directory once its lock is held, before it reads.
    A batch an earlier append committed but could not sync (queue_unsynced) is visible yet may not survive a crash;
    a successful directory sync makes everything visible durable, so nothing (an approval, a placement, a send) acts
    on unconfirmed state, in this process or a later one. A failed sync is ``queue_io``: this session wrote nothing."""
    try:
        os.fsync(dir_fd)
    except OSError as error:
        raise ApprovalQueueError("queue_io") from error


class _Store:
    """Context manager: root dir + approvals dir + lock held; read() folds, append() adds events."""

    def __init__(self, root, write):
        self.root, self.write, self.fds = os.path.abspath(root), write, []
        self.dir_fd = self.lock_fd = None

    def __enter__(self):
        try:
            root_fd = _open_chain(self.root)
            self.fds.append(root_fd)
            self.dir_fd = _open_approvals(root_fd, self.write)
            if self.dir_fd is None:
                return self
            self.fds.append(self.dir_fd)
            self.lock_fd = _lock(self.dir_fd, self.write)
            if self.lock_fd is not None:
                self.fds.append(self.lock_fd)
            _confirm_durable(self.dir_fd)
            return self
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

    def raw(self):
        if self.dir_fd is None:
            return b""
        fd = _open_file(self.dir_fd, "queue.jsonl", os.O_RDONLY, write=self.write)
        if fd is None:
            return b""
        try:
            _need(os.fstat(fd).st_size <= MAX_JOURNAL, "queue_invalid")
            raw = _read_capped(fd, MAX_JOURNAL)  # bytes actually consumed bind, not only the size seen above
            _need(len(raw) <= MAX_JOURNAL, "queue_invalid")
            return raw
        except OSError as error:
            raise ApprovalQueueError("queue_io") from error
        finally:
            os.close(fd)

    def append(self, events):
        data = _batch_append_bytes(events)
        try:
            _append_atomic(self.dir_fd, "queue.jsonl", data, MAX_JOURNAL)  # the whole batch or nothing
        except OSError as error:
            raise ApprovalQueueError("queue_io") from error


# ---- event fold ----------------------------------------------------------------------------

def _project_id(root):
    return hashlib.sha256(os.path.realpath(root).encode()).hexdigest()[:16]


def message_link_choice_line(row, choice):
    """The ONE place the signed tie choice line is built: ``choice: <request_id> (agency <agency_id>)``.

    Taken from ``unmatched.choose`` (the chosen candidate of the row's own evidence); a choice that is not exactly one
    candidate, or whose resolved ids are not printable identifiers, refuses with ``message_link_choice``."""
    try:
        agency_id, request_id = unmatched.choose(row, choice)
    except ValueError as error:
        raise ApprovalQueueError("message_link_choice") from error
    _need(all(isinstance(v, str) and unmatched.ID.fullmatch(v) for v in (agency_id, request_id)), "message_link_choice")
    return f"choice: {request_id} (agency {agency_id})"


def _project_payload(project_id, row, revision, choice=None):
    """Use the same bytes for the live writer and a read-only check against an exported project id."""
    lines = [f"project: {project_id}", f"id: {row['id']}", f"agency: {row['agency_id']}",
             f"request: {row['request_id']}"]
    if row["kind"] == draft_templates.MESSAGE_LINK:
        lines.append(message_link_choice_line(row, choice))  # the signature names the one request it ties to
    else:
        _need(choice is None, "invalid_choice")
    lines += [f"item: {row['item_id']}", f"kind: {row['kind']}", "body:", row["body"], "evidence:", _canon(row["evidence"])]
    return approval.payload(SCOPE, row["id"], "\n".join(lines), round_=revision)


def _payload(root, row, revision, choice=None):
    return _project_payload(_project_id(root), row, revision, choice)


def _public(row):
    out = {k: row[k] for k in ("id", "item_id", "kind", "agency_id", "request_id", "body", "evidence",
                               "source_run_id", "status", "revision", "created_at", "updated_at", "actor")}
    if row["status"] == "approved":
        out["approved_by"] = row["approved_by"]
        out["approval_evidence"] = row["approval_evidence"]
        if row["kind"] == draft_templates.MESSAGE_LINK:
            out["approved_choice"] = row["approved_choice"]
    if row.get("approval_unverified"):
        out["approval_unverified"] = row["approval_unverified"]
    if row.get("reason") and row["status"] == "rejected":
        out["reason"] = row["reason"]
    return out


def _delegated_proof(root, row, ap):
    """The evidence of a first message tie filed on G's batch approval (AGE-2432, ``delegate_ties``), or None (never
    approved): a tie row that is not a replacement, an empty signature, a pinned approved batch (APPROVED_TIE_BATCHES),
    and a choice that is one of the row's own choices."""
    grant = ap.get(DELEGATION)
    if not (row["kind"] == draft_templates.MESSAGE_LINK and link_supersedes(row) is None and ap["signature"] == ""
            and PHONE_FIELD not in ap and isinstance(ap.get("choice"), str) and isinstance(grant, dict)
            and set(grant) == {"reference", "batch_sha256"} and isinstance(grant["reference"], str)
            and APPROVED_TIE_BATCHES.get(grant["reference"]) == grant["batch_sha256"]):
        return None
    try:
        message_link_choice_line(row, ap["choice"])
    except ApprovalQueueError:
        return None
    return {"revision": ap["signed_revision"], "project": ap["project"], "delegation": grant["reference"],
            "batch_sha256": grant["batch_sha256"]}


def _draft_digest(root, row):
    """sha256 of the approval payload of ``row`` at its current revision (what G's signature would sign), or None."""
    try:
        return hashlib.sha256(_payload(root, row, row["revision"])).hexdigest()
    except (ApprovalQueueError, approval.ApprovalError):
        return None


def _delegated_draft_proof(root, row, ap):
    """The evidence of a correspondence draft approved for Drafts placement on G's chat approval (AGE-746,
    ``delegate_drafts``), or None (never approved): an empty signature, no phone or choice, and a payload digest of this
    very row at the approved revision that is pinned for the named reference (APPROVED_DRAFTS)."""
    grant = ap.get(DELEGATION)
    if not (row["kind"] == CORRESPONDENCE and ap["signature"] == "" and PHONE_FIELD not in ap and "choice" not in ap
            and isinstance(grant, dict) and set(grant) == {"reference", "payload_sha256"}
            and isinstance(grant["reference"], str) and isinstance(grant["payload_sha256"], str)
            and grant["payload_sha256"] in APPROVED_DRAFTS.get(grant["reference"], ())
            and _draft_digest(root, row) == grant["payload_sha256"]):
        return None
    return {"signed_revision": ap["signed_revision"], "project": ap["project"], "delegation": grant["reference"],
            "payload_sha256": grant["payload_sha256"]}


def _click_claims_valid(claims):
    return (isinstance(claims, dict) and set(claims) == {"sub", "email", "iat", "token_sha256"}
            and all(isinstance(claims[k], str) and 0 < len(claims[k]) <= 256
                    and claims[k].isprintable() for k in ("sub", "email"))
            and type(claims["iat"]) is int and claims["iat"] >= 0
            and isinstance(claims["token_sha256"], str)
            and re.fullmatch(r"[0-9a-f]{64}", claims["token_sha256"]) is not None)


def _click_draft_proof(root, row, ap):
    """A click approves a letter for Drafts or, with the mark ``send``, for letter_send.py: one of the two, never both."""
    grant = ap.get("click")
    if not (row["kind"] == CORRESPONDENCE and ap["signature"] == "" and PHONE_FIELD not in ap
            and "choice" not in ap and DELEGATION not in ap and isinstance(grant, dict)
            and set(grant) - {"send"} == {"payload_sha256", "claims"} and grant.get("send", True) is True
            and _click_claims_valid(grant["claims"])
            and isinstance(grant["payload_sha256"], str)
            and re.fullmatch(r"[0-9a-f]{64}", grant["payload_sha256"]) is not None
            and grant["payload_sha256"] == _draft_digest(root, row)):
        return None
    conditional = row.get("drafts_click_revision") == row["revision"]
    if conditional and "send" in grant:
        return None
    return {"signed_revision": ap["signed_revision"], "project": ap["project"],
            "payload_sha256": grant["payload_sha256"], "click": grant["claims"], **({"send": True} if "send" in grant else {}),
            **({"drafts_click": True} if conditional else {})}


def _fold(root, raw, verify=True):
    rows = {}
    if not raw:
        return rows
    _need(raw.endswith(b"\n"), "queue_invalid")
    for line in raw.split(b"\n")[:-1]:
        _need(0 < len(line) <= MAX_EVENT, "queue_invalid")
        ev = _strict_load(line, "queue_invalid")
        _need(isinstance(ev, dict) and ev.get("schema") == SCHEMA and isinstance(ev.get("id"), str)
              and type(ev.get("revision")) is int and isinstance(ev.get("at"), str)
              and isinstance(ev.get("actor"), str), "queue_invalid")
        kind, ident, row = ev.get("event"), ev["id"], rows.get(ev["id"])
        if kind == "draft":
            snap = ev.get("snapshot")
            _need(row is None and ev["revision"] == 0 and isinstance(snap, dict), "queue_invalid")
            try:
                snapshot_id = _snapshot_id(snap)
            except ApprovalQueueError as error:
                raise ApprovalQueueError("queue_invalid") from error
            _need(snapshot_id == ident, "queue_invalid")
            row = {"id": ident, **snap, "status": "pending", "revision": 0, "created_at": ev["at"],
                   "updated_at": ev["at"], "actor": ev["actor"], "origin_evidence": snap.get("evidence")}
            rows[ident] = row
            continue
        _need(row is not None and ev["revision"] == row["revision"] + 1, "queue_invalid")
        if kind == "edited":
            _need(isinstance(ev.get("body"), str), "queue_invalid")
            row.update(body=ev["body"], status="pending", reason=None, actor=ev["actor"])
            row.pop("drafts_click_revision", None)
            if "drafts_click" in ev:
                _need(row["kind"] == CORRESPONDENCE and isinstance(ev["drafts_click"], str)
                      and HEX64.fullmatch(ev["drafts_click"]), "queue_invalid")
                # The ask gate binds its independent receipt to evidence. Including
                # this tap makes even a previously reviewed wording a new subject.
                row["evidence"] = {**row["evidence"], "drafts_click": ev["drafts_click"]}
                row["drafts_click_revision"] = ev["revision"]
            row.pop("approval_recorded", None)
            row.pop("approval_unverified", None)
            row.pop("approved_by", None)
            row.pop("approval_evidence", None)
            row.pop("approved_choice", None)
        elif kind == "reject":
            _need(isinstance(ev.get("reason"), str) and row["status"] == "pending", "queue_invalid")
            row.update(status="rejected", reason=ev["reason"], actor=ev["actor"])
        elif kind == "recandidate":  # F26: a later run found a different candidate set for a still-pending tie
            _need(row["kind"] == draft_templates.MESSAGE_LINK and row["status"] == "pending"
                  and not row.get("approval_recorded") and link_supersedes(row) is None
                  and ev["actor"] == PIPELINE_ACTOR and isinstance(ev.get("body"), str)
                  and isinstance(ev.get("candidates"), list) and isinstance(row.get("evidence"), dict)
                  and isinstance(ev.get("any_request", []), list), "queue_invalid")
            evidence = {k: v for k, v in row["evidence"].items() if k != "any_request"}
            evidence["candidates"] = ev["candidates"]
            if ev.get("any_request"):  # the open choices of an item with no evidence (unmatched.collect)
                evidence["any_request"] = ev["any_request"]
            row.update(body=ev["body"], evidence=evidence, actor=ev["actor"])
        elif kind == "approve":
            ap = ev.get("approval")
            _need(isinstance(ap, dict) and row["status"] == "pending" and ap.get("signed_revision") == row["revision"]
                  and ap.get("project") == _project_id(root) and isinstance(ap.get("signature"), str)
                  and isinstance(ap.get("principal"), str)
                  and isinstance(ap.get(PHONE_FIELD, ""), str), "queue_invalid")
            row["approval_recorded"] = True
            row["approval_unverified"] = "untrusted"
            valid = False
            tie = row["kind"] == draft_templates.MESSAGE_LINK
            bound = ap.get("choice")  # a tie approval is valid only for the choice it recorded; a legacy one has none
            proof = None
            if verify and "click" in ap:
                proof = _click_draft_proof(root, row, ap)
                valid = proof is not None
            elif verify and DELEGATION in ap:  # AGE-2432 ties / AGE-746 drafts: G's chat approval, no signature
                proof = _delegated_proof(root, row, ap) or _delegated_draft_proof(root, row, ap)
                valid = proof is not None
            elif verify and (isinstance(bound, str) if tie else "choice" not in ap):
                try:
                    payload = _payload(root, row, row["revision"], bound if tie else None)
                    if PHONE_FIELD in ap:  # a phone tap: its signed envelope must bind this id and these exact bytes
                        principal = phone_approval.check(ap[PHONE_FIELD], ap["signature"], ident, payload)
                    else:
                        principal = approval.verify(payload, ap["signature"])
                    valid = principal == ap["principal"]
                except approval.TrustUnavailable:
                    row["approval_unverified"] = "unavailable"
                except (approval.ApprovalError, ApprovalQueueError):
                    valid = False
            if valid:
                row.pop("approval_unverified", None)
            if valid:  # a forged or unverifiable approval never materializes as approved
                row.update(status="approved", actor=ap["principal"], approved_by=ap["principal"],
                           approval_evidence=proof or {"signed_revision": ap["signed_revision"], "project": ap["project"],
                                                       "signature_sha256": hashlib.sha256(ap["signature"].encode()).hexdigest()})
                if tie:
                    row["approved_choice"] = bound
        else:
            raise ApprovalQueueError("queue_invalid")
        row["revision"] = ev["revision"]
        row["updated_at"] = ev["at"]
    return rows


def _event(kind, ident, revision, actor, **extra):
    return {"schema": SCHEMA, "event": kind, "id": ident, "revision": revision, "at": _now(), "actor": actor, **extra}


def _label(actor):
    _need(isinstance(actor, str) and actor.strip() and len(actor) <= 80
          and not any(ord(c) < 32 or ord(c) == 127 for c in actor), "invalid_actor")
    return actor


# ---- public API ----------------------------------------------------------------------------

def load_queue(root):
    """Current rows in id order. Read-only: creates nothing."""
    with _Store(root, False) as store:
        rows = _fold(root, store.raw())
    return [_public(rows[k]) for k in sorted(rows)]


@contextlib.contextmanager
def held_queue(root):
    """Like ``load_queue`` but the shared queue lock stays held until the ``with`` block ends.

    Edits, approvals and cancellations take the exclusive lock, so none can complete while the caller acts on the
    rows it was given (it waits, then gets ``queue_busy`` after ``LOCK_SECONDS``). Read-only: creates nothing."""
    with _Store(root, False) as store:
        rows = _fold(root, store.raw())
        yield [_public(rows[k]) for k in sorted(rows)]


_ENDING_NAMES = {"\r\n": "CRLF", "\r": "CR"}


def _display_diff(original, current, label):
    """Lazy unified diff of two bodies that keeps line terminators visible; LF is the unmarked default.

    Lines are compared with their terminators, so a terminator-only edit is a real change. Output
    lines never contain terminator characters: a missing final terminator is followed by a
    ``\\ No newline at end of file`` line and a non-LF terminator by ``\\ Line ending: NAME``.
    """
    tokens = difflib.unified_diff(original.splitlines(keepends=True), current.splitlines(keepends=True),
                                  "original", label, lineterm="")
    for number, line in enumerate(tokens):
        if number < 2 or line[0] == "@":  # file headers and hunk headers never carry body text
            yield line
            continue
        text = line[1:]
        body = text.splitlines()[0] if text else ""
        ending = text[len(body):]
        yield line[0] + body
        if not ending:
            yield "\\ No newline at end of file"
        elif ending != "\n":
            yield "\\ Line ending: " + (_ENDING_NAMES.get(ending) or "U+%04X" % ord(ending))


def _journal(root):
    """(folded rows by id, its events, each read as it is asked for) of one read of the journal; creates nothing."""
    with _Store(root, False) as store:
        raw = store.raw()
        rows = _fold(root, raw)
    return rows, (_strict_load(line, "queue_invalid") for line in raw.splitlines())


def history(root, id):
    """Original and edited bodies, hashes and bounded diff from the journal; creates nothing."""
    rows, events = _journal(root)
    _need(isinstance(id, str) and id in rows, "unknown_id")
    return _history(rows[id], events)


def _history(row, events):
    original, edits, current = None, [], None
    for ev in events:
        if ev["id"] != row["id"] or ev["event"] not in ("draft", "edited", "recandidate"):
            continue
        body = ev["snapshot"].get("body") if ev["event"] == "draft" else ev["body"]
        _need(isinstance(body, str), "queue_invalid")
        try:
            data = body.encode("utf-8")
        except UnicodeEncodeError as error:
            raise ApprovalQueueError("queue_invalid") from error
        entry = {"body": body, "sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data),
                 "revision": ev["revision"], "at": ev["at"], "actor": ev["actor"]}
        if original is None:
            original = {k: entry[k] for k in ("body", "sha256", "bytes", "at", "actor")}
        else:
            edits.append(entry)
        current = {k: entry[k] for k in ("body", "sha256", "bytes", "revision")}
    diff = list(islice(_display_diff(original["body"], current["body"], f"revision {current['revision']}"), 401))
    return {"id": row["id"], "kind": row["kind"], "status": row["status"], "revision": row["revision"],
            "original": original, "current": current, "edits": edits,
            "changed": original["body"] != current["body"], "diff": diff[:400],
            "diff_truncated": len(diff) > 400}


def _row(root, store, ident):
    rows = _fold(root, store.raw())
    _need(isinstance(ident, str) and ident in rows, "unknown_id")
    return rows[ident]


def _check_draft(item_id, kind, agency_id, request_id, body, evidence, source_run_id):
    _need(kind in draft_templates.KINDS or kind == draft_templates.MESSAGE_LINK, "invalid_draft")
    _need(all(isinstance(v, str) and v for v in (item_id, agency_id, request_id, source_run_id)), "invalid_draft")
    _need(isinstance(body, str) and body.strip() and len(body.encode("utf-8")) <= MAX_BODY, "invalid_draft")
    _need(isinstance(evidence, dict), "invalid_draft")
    link_supersedes({"kind": kind, "evidence": evidence})
    try:
        _canon(evidence)
    except (TypeError, ValueError) as error:
        raise ApprovalQueueError("invalid_draft") from error


RUN_PROVENANCE = ("report_sha256", "row_index")  # comparison_ref keys that change every run


def _norm(evidence):
    """Compare stable evidence only; run provenance in comparison_ref is not evidence identity."""
    ev = json.loads(_canon(evidence))
    if ev.get("source") == "register":  # clock identity only; the run and row locators change every run
        ev.pop("run_id", None)
        ev.pop("register_sources", None)
    if isinstance(ev.get("findings"), list):
        for f in ev["findings"]:
            ref = f.get("comparison_ref") if isinstance(f, dict) else None
            if isinstance(ref, dict):
                f["comparison_ref"] = {k: v for k, v in ref.items() if k not in RUN_PROVENANCE}
        ev["findings"] = sorted(ev["findings"], key=_canon)
    if isinstance(ev.get("deadlines"), list):
        ev["deadlines"] = sorted(ev["deadlines"], key=_canon)
    return _canon(ev)


def _same_source(row, draft):
    """Existing draft matches only on normalized evidence AND the immutable original attribution."""
    return (_norm(row["origin_evidence"]) == _norm(draft["evidence"])
            and row["agency_id"] == draft["agency_id"] and row["request_id"] == draft["request_id"])


def _add(root, store, rows, draft):
    """Append-or-return one draft under the writer lock; returns (row, created)."""
    ident = _snapshot_id(draft)
    if ident in rows:
        _need(_same_source(rows[ident], draft), "source_conflict")
        return rows[ident], False
    store.append([_event("draft", ident, 0, PIPELINE_ACTOR, snapshot=draft)])
    rows.update(_fold(root, store.raw(), verify=False))
    return rows[ident], True


def add_draft(root, *, item_id, kind, agency_id, request_id, body, evidence, source_run_id, new_only=False):
    _check_draft(item_id, kind, agency_id, request_id, body, evidence, source_run_id)
    draft = {"item_id": item_id, "kind": kind, "agency_id": agency_id, "request_id": request_id, "body": body,
             "evidence": evidence, "source_run_id": source_run_id}
    with _Store(root, True) as store:
        rows = _fold(root, store.raw(), verify=False)
        if new_only and _snapshot_id(draft) in rows:
            return None  # there already, whatever its evidence
        row, _ = _add(root, store, rows, draft)
        rows = _fold(root, store.raw())
        return _public(rows[row["id"]])


def approval_payload(root, id, *, choice=None):
    with _Store(root, False) as store:
        row = _row(root, store, id)
    return _payload(root, row, row["revision"], choice)


def _require_ask_review(root, *rows):
    from . import ask_gate
    ask_gate.require_clear(root, rows)


def _guard_recorded(row):
    if row.get("approval_recorded") and row["status"] != "approved":
        raise ApprovalQueueError("approval_unavailable" if row.get("approval_unverified") == "unavailable"
                                 else "approval_unverified")


def _phone_nonces(raw):
    """Every nonce a recorded phone approval has used (one nonce approves once, whatever its later fate)."""
    used = set()
    for line in raw.split(b"\n")[:-1]:
        ap = _strict_load(line, "queue_invalid").get("approval")
        if isinstance(ap, dict) and isinstance(ap.get(PHONE_FIELD), str):
            try:
                used.add(phone_approval.parse_envelope(ap[PHONE_FIELD])["nonce"])
            except approval.ApprovalError:
                continue
    return used


def _approve_phone(root, store, row, tap, choice):
    """A tap from an enrolled phone (A6): fresh, unused nonce, bound to this id and the exact payload bytes."""
    try:
        nonce = phone_approval.tap_envelope(tap)["nonce"]
    except approval.ApprovalError as error:
        raise ApprovalQueueError("approval_required") from error
    _need(nonce not in _phone_nonces(store.raw()), "phone_replay")
    _guard_recorded(row)
    _need(row["status"] == "pending", "invalid_transition")
    try:
        principal, signature, envelope = phone_approval.verify_tap(tap, row["id"], _payload(root, row, row["revision"], choice))
    except phone_approval.PhoneExpired as error:
        raise ApprovalQueueError("phone_expired") from error
    except approval.TrustUnavailable as error:
        raise ApprovalQueueError("approval_unavailable") from error
    except approval.ApprovalError as error:
        raise ApprovalQueueError("approval_required") from error
    proof = {"signed_revision": row["revision"], "project": _project_id(root), "principal": principal,
             "signature": signature, PHONE_FIELD: envelope}
    if row["kind"] == draft_templates.MESSAGE_LINK:
        proof["choice"] = choice
    _require_ask_review(root, row)
    store.append([_event("approve", row["id"], row["revision"] + 1, principal, approval=proof)])
    return _public(_row(root, store, row["id"]))


def approve(root, id, actor, *, choice=None):
    """Approve with G's detached SSH signature (``{"kind": "ssh", "signature": ...}``, the typed path) or with a phone
    tap (``{"kind": "phone", "tap": {...}}``, see campaign_tool.phone_approval). Both verify against the same trust file."""
    phone = isinstance(actor, dict) and actor.get("kind") == "phone" and isinstance(actor.get("tap"), dict)
    if not phone and not (isinstance(actor, dict) and actor.get("kind") == "ssh" and isinstance(actor.get("signature"), str)):
        raise ApprovalQueueError("approval_required")
    with _Store(root, True) as store:
        row = _row(root, store, id)
        tie = row["kind"] == draft_templates.MESSAGE_LINK
        _need(tie or choice is None, "invalid_choice")
        if phone:
            return _approve_phone(root, store, row, actor["tap"], choice)
        if row["status"] == "approved" and row["approval_evidence"].get("signature_sha256") == \
                hashlib.sha256(actor["signature"].encode()).hexdigest():
            # a replay only counts for the very choice the stored (verified) approval is bound to
            _need(not tie or (isinstance(choice, str) and row.get("approved_choice") == choice), "approval_required")
            return _public(row)
        _guard_recorded(row)
        _need(row["status"] == "pending", "invalid_transition")
        try:
            principal = approval.verify(_payload(root, row, row["revision"], choice), actor["signature"])
        except approval.TrustUnavailable as error:
            raise ApprovalQueueError("approval_unavailable") from error
        except approval.ApprovalError as error:
            raise ApprovalQueueError("approval_required") from error
        proof = {"signed_revision": row["revision"], "project": _project_id(root), "principal": principal,
                 "signature": actor["signature"]}
        if tie:
            proof["choice"] = choice
        _require_ask_review(root, row)
        store.append([_event("approve", id, row["revision"] + 1, principal, approval=proof)])
        return _public(_row(root, store, id))


def reject(root, id, actor, reason):
    label = _label(actor)
    _need(isinstance(reason, str) and reason.strip() and len(reason) <= 2000, "invalid_draft")
    with _Store(root, True) as store:
        row = _row(root, store, id)
        if row["status"] == "rejected" and row.get("reason") == reason:
            return _public(row)
        _guard_recorded(row)
        _need(row["status"] == "pending", "invalid_transition")
        store.append([_event("reject", id, row["revision"] + 1, label, reason=reason)])
        return _public(_row(root, store, id))


def edit(root, id, actor, new_body, *, expected_revision=None):
    """Append one edit. ``expected_revision`` (the revision the editor displayed) is checked under the
    writer lock; a mismatch raises ``stale_revision`` and appends nothing. Omitted keeps the unconditional edit."""
    label = _label(actor)
    _need(isinstance(new_body, str) and new_body.strip() and len(new_body.encode("utf-8")) <= MAX_BODY, "invalid_draft")
    _need(expected_revision is None or (type(expected_revision) is int and expected_revision >= 0), "invalid_draft")
    with _Store(root, True) as store:
        row = _row(root, store, id)
        _need(expected_revision is None or row["revision"] == expected_revision, "stale_revision")
        store.append([_event("edited", id, row["revision"] + 1, label, body=new_body)])
        return _public(_row(root, store, id))


def edit_and_click_approve(root, id, actor, new_body, claims, *, expected_revision, send=False):
    """Approve the reviewed text only. Changed wording needs a saved, independently reviewed revision."""
    label = _label(actor)
    _need(isinstance(new_body, str) and new_body.strip() and len(new_body.encode("utf-8")) <= MAX_BODY, "invalid_draft")
    _need(type(expected_revision) is int and expected_revision >= 0, "invalid_draft")
    _need(_click_claims_valid(claims), "approval_required")
    with _Store(root, True) as store:
        row = _row(root, store, id)
        old = row.get("approval_evidence") or {}
        if (row["status"] == "approved" and row["revision"] == expected_revision + 2
                and row["body"] == new_body and old.get("signed_revision") == expected_revision + 1
                and old.get("click") == claims and old.get("send", False) is send and row.get("approved_by") == label):
            return _public(row)
        _need(row["revision"] == expected_revision, "stale_revision")
        _guard_recorded(row)
        _need(row["status"] == "pending" and row["kind"] == CORRESPONDENCE, "invalid_transition")
        _need(row["body"] == new_body, "approve_unsaved_text")
        _require_ask_review(root, row)
        edited = {**row, "body": new_body, "revision": row["revision"] + 1}
        proof = {"signed_revision": edited["revision"], "project": _project_id(root), "principal": label,
                 "signature": "", "click": {"payload_sha256": _draft_digest(root, edited), "claims": claims, **({"send": True} if send else {})}}
        _need(proof["click"]["payload_sha256"] is not None, "approval_required")
        store.append([_event("edited", id, edited["revision"], label, body=new_body),
                      _event("approve", id, edited["revision"] + 1, label, approval=proof)])
        return _public(_row(root, store, id))


def drafts_edit_digest(row, body):
    """Bind the Drafts tap to the explicit envelope shown by the editor and its submitted text."""
    from .draft_import import validate_envelope

    envelope = validate_envelope(row["evidence"].get("envelope"))
    return hashlib.sha256(_canon([envelope["to"], envelope["subject"], body]).encode()).hexdigest()


def require_drafts_edit_review(root, row, *, placement_revision=None):
    """Check the signed edit on current evidence, also honoring an explicitly replaced placement revision."""
    from . import ask_gate, ask_ledger

    try:
        data = ask_gate.evaluated(root, [row])
        result = ask_gate.result(data, row)
        placement_clear = (placement_revision is None
                           or ask_gate.eligible(data, {**row, "revision": placement_revision}))
    except ask_ledger.ERRORS:
        raise ApprovalQueueError("ask_review_required") from None
    _need(result.get("reviewer"), "ask_review_required")  # missing, stale, or not independent: wait
    _need(result["verdict"] == "SEND" and placement_clear, "edited_drafts_review_failed")


def edit_then_approve_drafts(root, ident, actor, body, claims, *, expected_revision, letter_sha256, tap_id):
    """Apply a journaled Drafts-only tap; defer it until the newly saved revision clears its own review."""
    label = _label(actor)
    _need(isinstance(body, str) and body.strip() and len(body.encode()) <= MAX_BODY, "invalid_draft")
    _need(type(expected_revision) is int and expected_revision >= 0, "invalid_draft")
    _need(isinstance(tap_id, str) and HEX64.fullmatch(tap_id) and _click_claims_valid(claims), "approval_required")
    with _Store(root, True) as store:
        row = _row(root, store, ident)
        _need(row["kind"] == CORRESPONDENCE, "invalid_transition")
        _need(drafts_edit_digest(row, body) == letter_sha256, "stale_revision")
        edited_revision = expected_revision + 1
        same_tap = row["evidence"].get("drafts_click") == tap_id and row["body"] == body
        old = row.get("approval_evidence") or {}
        if (same_tap and row["revision"] == edited_revision + 1 and row["status"] == "approved"
                and old.get("click") == claims and old.get("drafts_click") and row.get("approved_by") == label):
            return _public(row)  # interrupted after the approval but before the journal receipt
        _need(row["revision"] == expected_revision or (row["revision"] == edited_revision and same_tap), "stale_revision")
        _guard_recorded(row)
        _need(row["status"] == "pending", "invalid_transition")
        if row["revision"] == expected_revision:
            _need(row["body"] != body, "approve_unsaved_text")
            store.append([_event("edited", ident, edited_revision, label, body=body, drafts_click=tap_id)])
            raise ApprovalQueueError("ask_review_required")
        require_drafts_edit_review(root, row)
        digest = _draft_digest(root, row)
        _need(digest is not None, "approval_required")
        proof = {"signed_revision": edited_revision, "project": _project_id(root), "principal": label, "signature": "",
                 "click": {"payload_sha256": digest, "claims": claims}}
        store.append([_event("approve", ident, edited_revision + 1, label, approval=proof)])
        return _public(_row(root, store, ident))


def tie_batch(value, digest):
    """-> {reference, items} of ONE journaled tie batch (AGE-2432): canonical JSON whose sha256 is ``digest``, naming G's
    approving message and every item exactly (queue id, message sha, revision, chosen request); else delegation_invalid."""
    _need(isinstance(value, str) and isinstance(digest, str)
          and hashlib.sha256(value.encode("utf-8")).hexdigest() == digest, "delegation_invalid")
    batch = _strict_load(value.encode("utf-8"), "delegation_invalid")
    _need(isinstance(batch, dict) and set(batch) == {"reference", "items"} and _canon(batch) == value
          and isinstance(batch["reference"], str) and DELEGATION_REF.fullmatch(batch["reference"])
          and isinstance(batch["items"], list) and 0 < len(batch["items"]) <= MAX_BATCH, "delegation_invalid")
    for item in batch["items"]:
        _need(isinstance(item, dict) and set(item) == {"id", "item_id", "revision", "choice"}
              and all(isinstance(item[k], str) and HEX64.fullmatch(item[k]) for k in ("id", "item_id"))
              and type(item["revision"]) is int and item["revision"] >= 0 and isinstance(item["choice"], str),
              "delegation_invalid")
    _need(len({item["id"] for item in batch["items"]}) == len(batch["items"]), "delegation_invalid")
    return batch


def delegate_ties(root, digest, value, actor):
    """File the first message ties of ONE batch G approved in one message, without a per-item signature (AGE-2432, G 12-09:
    "filing matches doesn't need my signature"). A tie only links a received message to one of our requests; nothing is sent.

    All or nothing: every item must still be a pending, never-approved first tie (not a replacement) at its batch revision,
    for the same message, the batch's choice must be one of the row's own choices and no other request may be linked to
    the message; otherwise nothing is written. The batch must be exactly the one pinned for its reference in
    APPROVED_TIE_BATCHES (``delegation_unapproved``): one reference names one batch, so no other item, choice or revision
    is filed, not even on the first attempt. Per item the link is appended first, then an ``approve`` event whose proof
    names the reference and the batch digest (an older reader sees an unverified approval, never an unreadable queue).
    An exact replay files nothing. Drafts, letters, packets, lines and sends keep G's signature. Returns the number of
    ties filed now."""
    label = _label(actor)
    batch = tie_batch(value, digest)
    reference = batch["reference"]
    _need(APPROVED_TIE_BATCHES.get(reference) == digest, "delegation_unapproved")
    with _Store(root, True) as store:
        rows = _fold(root, store.raw())
        links, planned, todo = unmatched.current_link_rows(root)[0], {}, []
        for item in batch["items"]:
            row = rows.get(item["id"])
            _need(row is not None and row["kind"] == draft_templates.MESSAGE_LINK and link_supersedes(row) is None,
                  "invalid_transition")
            _need(row["item_id"] == item["item_id"], "stale_revision")
            try:
                target = unmatched.choose(row, item["choice"])
            except ValueError as error:
                raise ApprovalQueueError("message_link_choice") from error
            _need(planned.setdefault(row["item_id"], target) == target, "message_link_conflict")
            if row["status"] == "approved" and (row.get("approval_evidence") or {}).get("batch_sha256") == digest:
                continue  # filed by this batch already
            _need(row["revision"] == item["revision"], "stale_revision")
            _guard_recorded(row)
            _need(row["status"] == "pending", "invalid_transition")
            current = links.get(row["item_id"])
            _need(current is None or (current["agency_id"], current["request_id"]) == target, "message_link_conflict")
            todo.append((row, item, target))
        for row, item, target in todo:
            unmatched.append_link(root, row["item_id"], target[0], target[1], label)  # first: a refused link approves nothing
            proof = {"signed_revision": row["revision"], "project": _project_id(root), "principal": label, "signature": "",
                     "choice": item["choice"], DELEGATION: {"reference": reference, "batch_sha256": digest}}
            store.append([_event("approve", row["id"], row["revision"] + 1, label, approval=proof)])
        return len(todo)


def delegate_drafts(root, reference, actor):
    """Approve, for placement as UNSENT Drafts only, the correspondence drafts G approved in one chat message (AGE-746,
    G 12-10: "Approve all. You can create drafts in the outbound folder and I'll send when ready").

    All or nothing: each payload digest pinned for ``reference`` in APPROVED_DRAFTS must belong to exactly one
    correspondence draft at its current revision that is either still pending and never approved, or already approved by
    this reference; otherwise (an edit, a rejection, a missing or duplicate row) nothing is written. Each approval is an
    ``approve`` event with an empty signature and a proof naming the reference and the payload digest, which the fold
    re-derives from the row (an older reader sees an unverified approval). Nothing is sent: G sends from the Drafts
    folder himself. An exact replay approves nothing. Returns the number approved now; a failed directory sync after
    the batch is committed raises ``queue_unsynced`` (approved and visible, not yet durable: place nothing yet)."""
    label = _label(actor)
    pinned = APPROVED_DRAFTS.get(reference) if isinstance(reference, str) else None
    _need(pinned is not None, "delegation_unapproved")
    with _Store(root, True) as store:
        rows = _fold(root, store.raw())
        seen, todo = {}, []
        for row in rows.values():
            if row["kind"] != CORRESPONDENCE:
                continue
            proof = row.get("approval_evidence") or {}
            done = row["status"] == "approved" and proof.get("delegation") == reference
            digest = proof.get("payload_sha256") if done else _draft_digest(root, row)
            if digest not in pinned:
                continue
            _need(digest not in seen, "delegation_invalid")
            seen[digest] = row
            if done:
                continue  # approved by this reference already (its revision has moved on by one)
            _guard_recorded(row)
            _need(row["status"] == "pending", "invalid_transition")
            todo.append((row, digest))
        _need(set(seen) == set(pinned), "stale_revision")
        _require_ask_review(root, *(row for row, _ in todo))
        events = [_event("approve", row["id"], row["revision"] + 1, label,
                         approval={"signed_revision": row["revision"], "project": _project_id(root), "principal": label,
                                   "signature": "", DELEGATION: {"reference": reference, "payload_sha256": digest}})
                  for row, digest in todo]
        if events:
            store.append(events)  # one capacity check and one write for the whole batch: a refusal writes nothing
        return len(todo)


def _read_input(path, cap):
    """Bounded nonblocking read of one regular input file (source, body or signature): cap + 1 bytes at most."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as error:
        raise ApprovalQueueError("source_invalid") from error
    try:
        info = os.fstat(fd)
        _need(stat.S_ISREG(info.st_mode) and info.st_size <= cap, "source_invalid")
        raw = _read_capped(fd, cap)
    except OSError as error:
        raise ApprovalQueueError("source_invalid") from error
    finally:
        os.close(fd)
    _need(len(raw) <= cap, "source_invalid")
    return raw


def _read_source(path):
    return _read_input(path, MAX_SOURCE)


def queue_message_links(root, run_id, drafts, released_only=frozenset()):
    """One pending ``message_link`` decision per untied message (DFGL-04). Metadata only; an existing row
    (pending, approved or rejected) is never reopened. F26: a still-PENDING ordinary tie whose freshly derived
    candidate set differs from its stored one gets a ``recandidate`` event (revision+1, pipeline actor, new body +
    candidates) so a later ledger seed makes it selectable; approved, rejected and re-tie rows are left alone.
    ``released_only``: item ids the current ledger holds only as a verified public release to another requester; a
    draft for one is dropped (no new row, no recandidate), so a stale run cannot add it. Existing rows are untouched.
    -> {created, existing, recandidated}."""
    wanted = {}
    for d in drafts:
        if d["item_id"] in released_only:
            continue
        draft = {"item_id": d["item_id"], "kind": draft_templates.MESSAGE_LINK, "agency_id": d["agency_id"],
                 "request_id": d["request_id"], "body": d["body"], "evidence": d["evidence"], "source_run_id": run_id}
        _check_draft(**draft)
        wanted[_snapshot_id(draft)] = draft
    with _Store(root, True) as store:
        rows = _fold(root, store.raw(), verify=False)
        new = [_event("draft", ident, 0, PIPELINE_ACTOR, snapshot=draft)
               for ident, draft in wanted.items() if ident not in rows]
        refreshed = []
        for ident, draft in wanted.items():
            row = rows.get(ident)
            # The fast fold does not verify signatures: a recorded approval may look pending.
            if (row is None or row["status"] != "pending" or row.get("approval_recorded")
                    or link_supersedes(row) is not None):
                continue
            fresh = draft["evidence"].get("candidates") or []
            fresh_open = draft["evidence"].get("any_request") or []
            stored = row.get("evidence") or {}
            if (_canon(fresh), _canon(fresh_open)) == (_canon(stored.get("candidates") or []),
                                                       _canon(stored.get("any_request") or [])):
                continue
            extra = {"any_request": fresh_open} if fresh_open else {}
            refreshed.append(_event("recandidate", ident, row["revision"] + 1, PIPELINE_ACTOR, body=draft["body"],
                                    candidates=fresh, source_run_id=run_id, **extra))
        if new or refreshed:
            store.append(new + refreshed)
    return {"created": len(new), "existing": len(wanted) - len(new), "recandidated": len(refreshed)}


def queue_message_relink(root, run_id, draft):
    """Queue the one replacement decision of a message tie (``draft`` as built by ``unmatched.queue_relink``: its evidence
    names the fingerprint it replaces). An existing row (pending, approved or rejected) is returned, never reopened.
    -> (decision id, created)."""
    full = {"item_id": draft["item_id"], "kind": draft_templates.MESSAGE_LINK, "agency_id": draft["agency_id"],
            "request_id": draft["request_id"], "body": draft["body"], "evidence": draft["evidence"], "source_run_id": run_id}
    _check_draft(**full)
    _need(link_supersedes(full) is not None, "invalid_draft")
    ident = _snapshot_id(full)
    with _Store(root, True) as store:
        if ident in _fold(root, store.raw(), verify=False):
            return ident, False
        store.append([_event("draft", ident, 0, PIPELINE_ACTOR, snapshot=full)])
    return ident, True


def plan_received_items(doc, run_id, rows, *, signoff=draft_templates.SIGNOFF, brief=None):
    """Return (new snapshots by ID, existing count, skipped count) without I/O. ``signoff`` signs every new letter."""
    _need(isinstance(doc, dict) and doc.get("schema") == "records-received-item-v1"
          and isinstance(run_id, str) and bool(run_id) and doc.get("run_id") == run_id
          and isinstance(doc.get("items"), list), "source_invalid")
    from . import ask_gate
    wanted, seen, skipped = {}, {}, 0
    for item in doc["items"]:
        try:
            draft_templates.validate_item(item)
            rendered = (None if (item.get("filing", {}).get("kind") == "sent"
                                 or (brief is not None and ask_gate.gaps(brief, item.get("agency_id"))))
                        else draft_templates.render(item, signoff=signoff))
        except draft_templates.DraftSourceError as error:
            raise ApprovalQueueError("source_invalid") from error
        identity = _canon(item)
        if item["item_id"] in seen:
            _need(seen[item["item_id"]] == identity, "source_conflict")  # identical duplicates collapse
            continue
        seen[item["item_id"]] = identity
        if rendered is None or not ask_gate.automatic(brief, item["agency_id"], rendered[1]):
            skipped += 1
            continue
        kind, body, evidence = rendered
        draft = {"item_id": item["item_id"], "kind": kind, "agency_id": item["agency_id"],
                 "request_id": item["request_id"], "body": body, "evidence": evidence, "source_run_id": run_id}
        _check_draft(**draft)
        wanted[draft_id(item["item_id"], kind)] = draft
    new, existing = _match_received_items(wanted, rows)
    return new, existing, skipped


def _match_received_items(wanted, rows):
    if not rows:
        return wanted, 0
    # A retry can produce a different draft kind for the same letter. Compare the original
    # identities in the locked journal, even if the earlier input is no longer eligible.
    from . import ask_gate, referral_replies
    claims = {d["item_id"]: (ident, referral_replies.marked(d)) for ident, d in wanted.items()}
    for ident, row in rows.items():
        claim = claims.get(row.get("item_id"))
        if claim and claim[0] != ident and row.get("kind") in ask_gate.MAIL:
            _need(not (claim[1] or referral_replies.marked(row)), "source_conflict")
    new, existing = {}, 0
    for ident, draft in wanted.items():
        if ident in rows:
            _need(_same_source(rows[ident], draft), "source_conflict")
            existing += 1
        else:
            new[ident] = draft
    return new, existing


def _read_received_doc(path):
    return _strict_load(_read_source(path), "source_invalid")


def _received_summary(root, doc, run_id, *, write):
    # Validate the entire source before opening a writer store: an invalid source
    # must not even create the approvals directory. Compare against rows under the lock.
    try:
        signoff = campaign_config.load(root).signoff
    except ValueError as error:
        raise ApprovalQueueError(campaign_config.CONFIG_ERROR) from error
    from . import ask_gate
    wanted, _, skipped = plan_received_items(doc, run_id, {}, signoff=signoff, brief=ask_gate.drafting_data(root))
    from . import referral_replies
    replies = referral_replies.plan(root, doc, run_id)
    # One incoming letter cannot trigger both a template and a separate referral response.
    sources = {r["item_id"] for r in wanted.values()}
    _need(not wanted.keys() & replies.keys() and not any(r["item_id"] in sources for r in replies.values()),
          "source_conflict")
    wanted.update(replies)
    skipped -= len(replies)
    with _Store(root, write) as store:
        # No approvals directory is an empty snapshot. If the directory exists
        # without a lock, a first writer may be about to append. Don't read it
        # unlocked or create anything to take a read-only snapshot.
        if not write and store.dir_fd is not None:
            _need(store.lock_fd is not None, "queue_busy")
        raw = store.raw()
        rows = _fold(root, raw, verify=False)
        new, existing = _match_received_items(wanted, rows)
        if new:
            events = [_event("draft", ident, 0, PIPELINE_ACTOR, snapshot=draft) for ident, draft in new.items()]
            if write:
                store.append(events)
            else:
                _check_append_capacity(len(raw), _batch_append_bytes(events))
        return len(new), existing, skipped


def queue_received_items(root, run_id, received_path):
    """Draft from exactly this run's received-items file. Metadata-only summary."""
    created, existing, skipped = _received_summary(root, _read_received_doc(received_path), run_id, write=True)
    return {"created": created, "existing": existing, "skipped": skipped}


def drafts_main():
    parser = argparse.ArgumentParser(prog="records drafts", description="Read-only draft planning. Queues nothing.")
    sub = parser.add_subparsers(dest="action", required=True)
    plan = sub.add_parser("plan", help="report how many received items would produce new drafts")
    plan.add_argument("--project", required=True)
    plan.add_argument("--received", required=True)
    args = parser.parse_args()
    try:
        doc = _read_received_doc(args.received)
        run_id = doc.get("run_id") if isinstance(doc, dict) else None
        new, existing, skipped = _received_summary(args.project, doc, run_id, write=False)
    except ApprovalQueueError as error:
        print(error.code, file=sys.stderr)
        return 1
    print(json.dumps({"new": new, "existing": existing, "skipped": skipped}))
    return 0


# ---- command line --------------------------------------------------------------------------

def _file(path):
    raw = _read_input(path, MAX_BODY)
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as error:
        raise ApprovalQueueError("source_invalid") from error


def main():
    parser = argparse.ArgumentParser(prog="records approvals", description="Review queue for drafted replies. Sends nothing.")
    sub = parser.add_subparsers(dest="action", required=True)
    for name in ("list", "payload", "approve", "reject", "edit", "history"):
        p = sub.add_parser(name)
        p.add_argument("--project", required=True)
        if name == "list":
            p.add_argument("--status", choices=("pending", "approved", "rejected"))
            continue
        if name == "history":
            p.add_argument("--id", required=True)
        else:
            p.add_argument("id")
        if name in ("payload", "approve"):
            p.add_argument("--choice", help="message_link rows only: the candidate request id the signature ties to")
        if name == "approve":
            p.add_argument("--signature", required=True, help="file holding the detached SSH signature text")
        if name in ("reject", "edit"):
            p.add_argument("--actor", required=True)
        if name == "reject":
            p.add_argument("--reason", required=True)
        if name == "edit":
            p.add_argument("--body-file", required=True)
    p = sub.add_parser("delegate-drafts", help="approve, for Drafts placement only, the correspondence drafts pinned "
                                               "for one G chat approval (APPROVED_DRAFTS); sends nothing")
    p.add_argument("--project", required=True)
    p.add_argument("--reference", required=True, help="G's approving message, ISSUE-n#comment-uuid")
    p.add_argument("--actor", required=True)
    args = parser.parse_args()
    try:
        if args.action == "delegate-drafts":
            print(json.dumps({"approved": delegate_drafts(args.project, args.reference, args.actor)}))
        elif args.action == "list":
            rows = load_queue(args.project)
            print(json.dumps([r for r in rows if not args.status or r["status"] == args.status], indent=1,
                             ensure_ascii=False))
        elif args.action == "history":
            print(json.dumps(history(args.project, args.id), indent=1, ensure_ascii=False))
        elif args.action == "payload":
            sys.stdout.buffer.write(approval_payload(args.project, args.id, choice=args.choice))
            sys.stdout.buffer.flush()
        elif args.action == "approve":
            print(json.dumps(approve(args.project, args.id, {"kind": "ssh", "signature": _file(args.signature)},
                                     choice=args.choice), indent=1, ensure_ascii=False))
        elif args.action == "reject":
            print(json.dumps(reject(args.project, args.id, args.actor, args.reason), indent=1, ensure_ascii=False))
        else:
            print(json.dumps(edit(args.project, args.id, args.actor, _file(args.body_file)), indent=1, ensure_ascii=False))
    except ApprovalQueueError as error:
        print(error.code, file=sys.stderr)
        return 1
    return 0
