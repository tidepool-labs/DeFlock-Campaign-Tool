"""Per-request pinned console export and the nonmutating readers over its console-model (DFGL-16A).

``SnapshotSource`` reads only the plain ``console-model/*.json`` files of one pinned export (DFGL-16R); it never locks, folds, verifies a signature,
recomputes a project id or creates anything. A model file that is missing, invalid, unavailable or bound to
another project raises the error class the live reader would, so every existing diagnostic path shows
"unavailable: <code>" and never an empty list or a zero.
"""
import fcntl
import hashlib
import os
import re
import stat
import sys
import threading
from contextlib import ExitStack
from dataclasses import dataclass, field, replace
from weakref import finalize

from . import approval_queue as aq, console_cited_pages, console_export as ce, console_holds, console_ocr, mail_drafts, mail_send, public_packets as pp, public_updates as pu

MAX_MODEL = 64 * 1024 * 1024
MAX_MANIFEST = 8 * 1024 * 1024
LINK = re.compile(r"exports/(" + ce.NAME.pattern + ")")
PROJECT_ID = re.compile(r"[0-9a-f]{16}")


class _ReaderLease:
    """Keep the shared directory lock for the lifetime of all references to a Pin."""

    def __init__(self, fd):
        finalize(self, os.close, os.dup(fd))


@dataclass(frozen=True)
class Pin:
    path: str
    run_id: str
    source_project_id: str
    name: str
    exported_at: str
    ask_digest: str | None = None
    _lease: _ReaderLease | None = field(default=None, repr=False, compare=False)

    def _replace(self, **changes):
        """Preserve the former namedtuple's copy interface and share the reader lease."""
        return replace(self, **changes)


class SnapshotError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


def _need(ok, code):
    if not ok:
        raise SnapshotError(code)


def _private_dir(info):
    return stat.S_ISDIR(info.st_mode) and info.st_uid == os.geteuid() and not info.st_mode & 0o077


def _read_file(dir_fd, name, cap):
    """Bytes of one regular file below the pinned dir_fd (never a symlink, never blocking); None when absent."""
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
    except FileNotFoundError:
        return None
    try:
        _need(stat.S_ISREG(os.fstat(fd).st_mode), "export_not_regular")
        raw = aq._read_capped(fd, cap)
    finally:
        os.close(fd)
    _need(len(raw) <= cap, "export_oversize")
    return raw


def _sha256(dir_fd, name):
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
    try:
        _need(stat.S_ISREG(os.fstat(fd).st_mode), "export_not_regular")
        digest = hashlib.sha256()
        for block in iter(lambda: os.read(fd, 1 << 20), b""):
            digest.update(block)
        return digest.hexdigest()
    finally:
        os.close(fd)


def sealed_release_register(root, run_id, cap):
    """Read only the installed manifest and its same-run release register (no ledger or model scan)."""
    try:
        with ExitStack() as held:
            def keep(fd):
                if fd is None:
                    raise SnapshotError("export_missing")
                held.callback(os.close, fd)
                return fd

            def member(parent, name, limit):
                fd = keep(ce._open_leaf(parent, name))
                info = os.fstat(fd)
                _need(info.st_nlink == 1 and info.st_uid == os.geteuid() and
                      stat.S_IMODE(info.st_mode) == 0o400 and info.st_size <= limit, "export_unsafe")
                raw = aq._read_capped(fd, limit)
                _need(len(raw) <= limit, "export_oversize")
                return raw

            def sealed_dir(fd):
                info = os.fstat(fd)
                _need(_private_dir(info) and stat.S_IMODE(info.st_mode) == 0o500, "export_unsafe")
                return fd

            _need(os.path.isabs(root), "export_root_unsafe")
            base = keep(aq._open_chain(root))
            _need(_private_dir(os.fstat(base)), "export_root_unsafe")
            target = os.readlink("current", dir_fd=base)
            match = LINK.fullmatch(target)
            _need(match and match[1][17:] == run_id, "export_run_mismatch")
            top = sealed_dir(keep(ce._open_chain(base, target.split("/"))))
            fcntl.flock(top, fcntl.LOCK_SH | fcntl.LOCK_NB)
            manifest = aq._strict_load(member(top, ce.MANIFEST, MAX_MANIFEST), "export_manifest_invalid")
            _need(manifest["schema"] == ce.SCHEMA and manifest["run_id"] == run_id and
                  PROJECT_ID.fullmatch(manifest["source_project_id"]), "export_manifest_invalid")
            dirs = ["run-outputs", run_id, "outcomes"]
            name = "release-links.json"
            digest = manifest["files"]["/".join([*dirs, name])]
            parent = top
            for part in dirs:
                parent = sealed_dir(keep(ce._open_dir(parent, part)))
            data = member(parent, name, cap)
            _need(hashlib.sha256(data).hexdigest() == digest and os.readlink("current", dir_fd=base) == target,
                  "export_changed")
            return data
    except (OSError, SnapshotError, ce.ExportError, aq.ApprovalQueueError, KeyError, TypeError, RecursionError):
        raise ValueError("register_unreadable") from None


class Pinner:
    """Pins DIR/current to one real export per request. Verification is cached by directory identity and
    manifest bytes; a failing pin falls back to the last good one, and to none before any."""

    def __init__(self, root):
        self.root, self.good, self.verified, self.last_code = root, None, set(), None
        self.lock = threading.Lock()

    def pin(self):
        with self.lock:
            try:
                pin = self._pin()
            except (SnapshotError, ce.ExportError, aq.ApprovalQueueError, OSError, ValueError, KeyError,
                    TypeError, AttributeError) as error:
                code = getattr(error, "code", None) or (str(error) if isinstance(error, ce.ExportError) else "export_unreadable")
                if code != self.last_code:
                    print("export_pin_failed: " + code, file=sys.stderr, flush=True)
                self.last_code = code
                if self.good is None:
                    raise SnapshotError("export_unavailable") from None
                return self.good
            self.good, self.last_code = pin, None
            return pin

    def _pin(self):
        match = LINK.fullmatch(os.readlink(os.path.join(self.root, "current")))
        _need(match, "current_invalid")
        return self._named(match[1])

    def historical(self, name):
        """The Pin of one installed export chosen by name (never `current`). The same verification as a pin; it never
        updates the good pin or last code and never falls back, so a broken export raises."""
        _need(isinstance(name, str) and ce.NAME.fullmatch(name), "export_name_invalid")
        with self.lock:
            return self._named(name)

    def historical_sealed(self, name):
        """``(Pin, manifest bytes)`` of one installed export, both taken from the single manifest read that was verified
        (so a caller can cite the exact bytes, and the Pin's ``exported_at`` comes from those same bytes)."""
        _need(isinstance(name, str) and ce.NAME.fullmatch(name), "export_name_invalid")
        with self.lock:
            return self._named_sealed(name)

    def _named(self, name):
        return self._named_sealed(name)[0]

    def _named_sealed(self, name):
        root_fd, fd = aq._open_chain(self.root), None
        try:
            _need(_private_dir(os.fstat(root_fd)), "export_root_unsafe")
            fd = ce._open_chain(root_fd, ["exports", name])
            if fd is None:
                raise SnapshotError("export_missing")
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            info = os.fstat(fd)
            _need(os.path.samestat(info, os.stat(f"exports/{name}", dir_fd=root_fd, follow_symlinks=False)),
                  "export_moved")
            _need(_private_dir(info), "export_unsafe")
            raw = _read_file(fd, ce.MANIFEST, MAX_MANIFEST)
            if raw is None:
                raise SnapshotError("export_manifest_invalid")
            manifest = aq._strict_load(raw, "export_manifest_invalid")
            run_id, pid, files = manifest["run_id"], manifest["source_project_id"], manifest["files"]
            _need(manifest["schema"] == ce.SCHEMA and isinstance(run_id, str) and ce.RUN_ID.fullmatch(run_id)
                  and name[17:] == run_id and isinstance(pid, str) and PROJECT_ID.fullmatch(pid)
                  and isinstance(files, dict) and all(isinstance(v, str) and ce.HEX.fullmatch(v) for v in files.values()),
                  "export_manifest_invalid")
            key = (info.st_dev, info.st_ino, info.st_mtime_ns, hashlib.sha256(raw).digest())
            if key not in self.verified:
                self._verify(fd, files)
                self.verified.add(key)
            exported_at = manifest.get("exported_at")
            return Pin(os.path.join(self.root, "exports", name), run_id, pid, name,
                       exported_at if isinstance(exported_at, str) else "unknown time",
                       files.get(ce.MODEL_DIR + "/" + ce.ask_ledger.MODEL), _ReaderLease(fd)), raw
        finally:
            os.close(root_fd)
            if fd is not None:
                os.close(fd)

    @staticmethod
    def _verify(fd, files):
        found = {}
        for base, _, names, dir_fd in os.fwalk(".", dir_fd=fd, follow_symlinks=False):
            for name in names:
                found[os.path.normpath(os.path.join(base, name))] = _sha256(dir_fd, name)
        found.pop(ce.MANIFEST, None)
        _need(found == files, "export_hash_mismatch")


COPIED = ("placed", "found_existing")  # the copy lies in Drafts


class Delivery:
    """Was this letter sent, and is it in Drafts? The pages' one reader of both mail histories. A history that cannot be read
    raises when it is asked: it never means "not sent". The letters of a list share ``seen``, so each is gone through once."""

    def __init__(self, source, row, seen=None):
        self._source, self._row, self._seen = source, row, {} if seen is None else seen

    def _rows(self, history):
        if history not in self._seen:
            letters = {}
            for entry in getattr(self._source, history)():
                letters.setdefault(str(entry["queue_id"]), []).append(entry)
                letters.setdefault(None, set()).update({"revision"} - set(entry))  # what some letter's row lacks
            self._seen[history] = letters  # only when all of it was read
        return self._seen[history].get(self._row["id"], [])

    @property
    def sent(self):  # "here", "mail" (from G's own mail program) or None, over all revisions
        if any(r["state"] == "sent" for r in self._rows("send_results")):
            return "here"
        return "mail" if any(r.get("sent_from_mail") for r in self._rows("mail_drafts")) else None

    @property
    def doubt(self):  # "send" or "copy": an attempt with an unknown end, over all revisions; None once it was sent from here
        sends = self._rows("send_results")
        if any(r["state"] == "sent" for r in sends):
            return None
        if any(r["state"] not in ("failed", "refused") for r in sends):
            return "send"
        return "copy" if any(r.get("state") not in (*mail_drafts.STATES, "refused") for r in self._rows("mail_drafts")) else None

    @property
    def any_copy(self):
        """A copy of any version may still lie in Drafts. A newer copy marks an older one superseded but cannot remove
        it from the mailbox, so each is judged by itself."""
        return any(r["state"] in (*COPIED, "superseded") and not r.get("left_drafts") and not r.get("sent_from_mail")
                   and r.get("folder") != "Sent" for r in self._rows("mail_drafts"))

    @property
    def result(self):  # the last row about sending this very revision
        return next((r for r in reversed(self._rows("send_results")) if r.get("revision") == self._row["revision"]), {})

    @property
    def copy(self):  # the last row about this very revision's copy; one without a revision or a state raises
        rows = [(r["state"], r) for r in self._rows("mail_drafts") if r["revision"] == self._row["revision"]]
        return rows[-1][1] if rows else {}

    @property
    def sure_copy(self):  # ``copy``, unless the row of any letter lacks its revision: then this history is broken, and it raises
        self._rows("mail_drafts")
        if self._seen["mail_drafts"].get(None):
            raise KeyError("revision")
        return self.copy


def deliveries(source, rows):
    """One Delivery per row; raises unless both histories can be read and say nothing odd about these letters."""
    seen, _ = {}, (source.send_results(), source.mail_drafts())
    found = [Delivery(source, row, seen) for row in rows]
    for mail in found:
        # A refusal logged before the letter was read has no revision. It cannot establish delivery, nor resolve an attempt.
        sends = [r for r in mail._rows("send_results") if "revision" in r or r.get("state") != "refused"]
        if any(type(r.get("revision")) is not int or not isinstance(r.get("state"), str) for r in sends + mail._rows("mail_drafts")):
            raise ValueError("delivery_context_invalid")
    return found


class SnapshotSource:
    """What the pages ask, read from <pin.path>/console-model/*.json; one instance serves one request."""
    snapshot = True
    sending = None  # the word of the switch file, where decisions are taken (letter_send.mode)

    def __init__(self, pin, expected=None):
        """``expected``: optional manifest ``files`` map; when given, every model file read must hash to its entry
        (the bytes parsed are the bytes checked) or the load is refused as ``export_hash_mismatch``."""
        self.pin, self._docs, self.expected = pin, {}, expected

    def _load(self, name, schema=ce.MODEL_SCHEMA):
        """The parsed ok model file, or the code it is unavailable with."""
        root = model = None
        try:
            root = aq._open_chain(self.pin.path)
            model = ce._open_chain(root, [ce.MODEL_DIR])
            raw = None if model is None else _read_file(model, name, MAX_MODEL)
            if raw is None:
                return "console_model_missing"
            # A cached pin verifies the tree only once. Always check the decision input
            # against the same manifest that supplied the pin, even on later requests.
            if name == ce.ask_ledger.MODEL and hashlib.sha256(raw).hexdigest() != self.pin.ask_digest:
                return "export_hash_mismatch"
            if self.expected is not None and self.expected.get(ce.MODEL_DIR + "/" + name) != hashlib.sha256(raw).hexdigest():
                return "export_hash_mismatch"
            doc = aq._strict_load(raw, "console_model_invalid")
        except (aq.ApprovalQueueError, ce.ExportError, SnapshotError, OSError):
            return "console_model_invalid"
        finally:
            for fd in (root, model):
                if fd is not None:
                    os.close(fd)
        if type(doc) is not dict or doc.get("schema") != schema or doc.get("state") not in ("ok", "unavailable"):
            return "console_model_invalid"
        if doc.get("source_project_id") != self.pin.source_project_id:
            return "console_model_mismatch"
        if doc["state"] == "unavailable":
            return doc["code"] if isinstance(doc.get("code"), str) and doc["code"] else "console_model_invalid"
        return doc

    def _doc(self, name, error, key=None, kind=None):
        if name not in self._docs:
            self._docs[name] = self._load(name)
        doc = self._docs[name]
        if isinstance(doc, str):
            raise error(doc)
        value = doc if key is None else doc.get(key)
        if key is not None and type(value) is not kind:
            raise error("console_model_invalid")
        return value

    def queue_rows(self):
        return self._doc("queue.json", aq.ApprovalQueueError, "rows", list)

    def outcome(self, name, schema, cap):
        """Read a private same-run outcome only from this verified manifest. No live fallback."""
        _need(name in ("received-items.json", "timeline.json") and self.expected is not None, "export_rows_invalid")
        parts = ["run-outputs", self.pin.run_id, "outcomes"]
        with ExitStack() as held:
            root = aq._open_chain(self.pin.path)
            held.callback(os.close, root)
            folder = ce._open_chain(root, parts)
            _need(folder is not None, "export_missing")
            held.callback(os.close, folder)
            raw = _read_file(folder, name, cap)
        key = "/".join([*parts, name])
        _need(raw is not None and hashlib.sha256(raw).hexdigest() == self.expected.get(key), "export_hash_mismatch")
        doc = aq._strict_load(raw, "export_rows_invalid")
        _need(type(doc) is dict and doc.get("schema") == schema and doc.get("run_id") == self.pin.run_id,
              "export_rows_invalid")
        return doc

    def ask_history(self):
        from . import ask_ledger
        try:
            doc = self._doc(ask_ledger.MODEL, aq.ApprovalQueueError)
            return {**doc, "healthy": False} if getattr(self, "ask_fallback", False) else doc
        except aq.ApprovalQueueError:
            return None  # Older exports never consult a live or neighboring project.

    def _queue_item(self, key, ident):
        found = self._doc("queue.json", aq.ApprovalQueueError, key, dict)
        if ident not in found:
            raise aq.ApprovalQueueError("unknown_id")
        return found[ident]

    def queue_payload(self, ident, choice=None):
        if choice is not None:  # a tie: the exact payload exported for this one candidate, never recomputed from the copy
            mapping = self._doc("queue.json", aq.ApprovalQueueError).get("link_payloads")
            if type(mapping) is not dict:
                raise aq.ApprovalQueueError("link_payloads_missing")  # an older export: refresh it before approving a tie
            per = mapping.get(ident)
            if type(per) is not dict or choice not in per:
                raise aq.ApprovalQueueError("message_link_choice")
            text = per[choice]
        else:
            text = self._queue_item("payloads", ident)
        if type(text) is not str:
            raise aq.ApprovalQueueError("console_model_invalid")
        return text.encode("utf-8")

    def queue_history(self, ident):
        return self._queue_item("history", ident)

    def review_context(self, ident):
        from . import mail_preview
        doc = self._doc("queue.json", aq.ApprovalQueueError)
        mapping = doc.get("review_context")
        row = next((r for r in self.queue_rows() if r["id"] == ident), None)
        if row is None:
            raise aq.ApprovalQueueError("unknown_id")
        context = mapping.get(ident) if isinstance(mapping, dict) else None
        if not isinstance(context, dict):
            return None  # old export: absence is not a recipient or a count of zero
        if (context.get("source_project_id"), context.get("queue_id"), context.get("revision"),
                context.get("evidence_sha256")) != (self.pin.source_project_id, ident, row["revision"],
                                                    mail_preview.evidence_sha256(row)):
            return None  # stale/mismatched context must ask for a refresh, never resolve live
        return context

    def message_links(self):
        """The exported current ties. An export without the field (older) is refused so the control asks for a refresh; an
        empty mapping is a real empty set."""
        links = self._doc("queue.json", aq.ApprovalQueueError).get("message_links")
        if type(links) is not dict:
            raise aq.ApprovalQueueError("message_links_missing")
        return links

    def link_evidence(self, ident):
        """The exported evidence row of one pending tie (C2), or None (an older export without it, or not exported):
        the page then asks for a refresh, never shows 'no match'."""
        if ce.TIE_EVIDENCE not in self._docs:
            self._docs[ce.TIE_EVIDENCE] = self._load(ce.TIE_EVIDENCE)
        doc = self._docs[ce.TIE_EVIDENCE]  # its own file: missing, oversize or unavailable never touches queue.json
        mapping = doc.get("rows") if type(doc) is dict else None
        found = mapping.get(ident) if type(mapping) is dict else None
        return found if type(found) is dict else None

    # The exported packet rows were computed at export time; their ages are the ages then.
    def packets_pending(self, now=None):
        return self._doc("packets.json", pp.PacketError, "pending", list)

    def packets_status(self, now=None):
        return self._doc("packets.json", pp.PacketError, "status", dict)

    def packet_payload(self, ident):
        text = self._doc("packets.json", pp.PacketError, "payloads", dict).get(ident)
        if type(text) is not str:
            raise pp.PacketError("packet_unknown")
        return text.encode("utf-8")

    def packets_switch(self):
        return self._doc("packets.json", pp.PacketError, "switch", str)

    def public_updates(self):
        name, error = "public-updates.json", pu.PublicUpdatesError
        try:
            doc = {"state": "ok", "lines": self._doc(name, error, "lines", list),
                   "switch": self._doc(name, error, "switch", str), "alerts": self._doc(name, error, "alerts", list)}
        except error as failure:
            return {"state": "unavailable", "code": failure.code}
        try:  # an export taken before CON-LINE-APPROVE-1 has none: its lines show no approval form
            doc["line_payloads"] = self._doc(name, error, "line_payloads", dict)
        except error:
            doc["line_payloads"] = {}
        return doc

    def public_updates_switch(self):
        return self._doc("public-updates.json", pu.PublicUpdatesError, "switch", str)

    def mail_drafts(self):
        return self._doc("mail-drafts.json", mail_drafts.MailDraftError, "rows", list)

    def send_results(self):
        return self._doc("sends.json", mail_send.MailSendError, "rows", list)

    def ocr_pages(self):
        name, error = "ocr-pages.json", console_ocr.OcrPagesError
        return {"rows": self._doc(name, error, "rows", list), "counts": self._doc(name, error, "counts", dict),
                "truncated": self._doc(name, error, "truncated", bool)}

    def holds(self):
        """The pinned holds.json when verified and valid, else ``{'state': 'unavailable'}``: never a live read or a zero."""
        try:
            return console_holds.validate(self._doc(console_holds.NAME, console_holds.HoldsError))
        except console_holds.HoldsError:
            return {"state": "unavailable"}

    def followup_reading(self, run_id):
        """Only the pinned followup-reading.json: ok, {'state': 'not_in_export'} (an older export) or unavailable."""
        from . import console_followups
        if run_id != self.pin.run_id:
            return console_followups.unavailable()
        if "followup-reading.json" not in self._docs:
            self._docs["followup-reading.json"] = self._load("followup-reading.json")
        doc = self._docs["followup-reading.json"]
        if doc == "console_model_missing":
            return {"state": "not_in_export"}
        if isinstance(doc, str):
            return console_followups.unavailable(run_id)
        return doc if console_followups.validate(doc, run_id) is not None else console_followups.unavailable(run_id)

    def cited_pages(self, run_id):
        """Only the pinned cited-pages.json: the checked ok model or {'state': 'unavailable', 'code'} (an older export:
        console_model_missing); never a live read."""
        if run_id != self.pin.run_id:
            return console_cited_pages.unavailable("console_model_mismatch")
        if console_cited_pages.NAME not in self._docs:
            self._docs[console_cited_pages.NAME] = self._load(console_cited_pages.NAME, console_cited_pages.SCHEMA)
        doc = self._docs[console_cited_pages.NAME]
        if isinstance(doc, str):
            return console_cited_pages.unavailable(doc)
        return console_cited_pages.validate(doc, run_id) or console_cited_pages.unavailable("console_model_invalid")
