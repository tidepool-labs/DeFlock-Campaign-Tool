"""Fresh read-only console copy per records run (DFGL-16).

``records console-export`` (container side) copies only the console's plain input files for one run and
streams them as a deterministic tar. ``records console-import`` (host side) verifies the stream against
EXPORT.json, installs it as ``DIR/exports/<UTC>-<run_id>/`` (dirs 0500, files 0400) and repoints the
relative symlink ``DIR/current``. Pruning requires a reviewed copy inventory. The approval, mail, packet and
public-update journals, blobs and credentials are never copied: the existing journal readers cannot read a
copy, and their writers must keep failing closed on it. Instead ``console-model/`` (DFGL-16R) holds plain JSON
views those readers computed on the live project inside the container.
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
import sys
import tarfile
import tempfile
import time
from contextlib import ExitStack
from datetime import datetime, timezone
from pathlib import Path

from .. import approval
from . import approval_queue, ask_ledger, console_holds, console_ocr, draft_templates, mail_drafts, mail_send, public_packets, public_updates
from .outcomes import unmatched
from . import copy_retention as retention

SCHEMA = "records-console-export-v1"
RUN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")  # same grammar as admin_panel.check_run_id
NAME = re.compile(r"[0-9]{8}T[0-9]{6}Z-" + RUN_ID.pattern)
HEX = re.compile(r"[0-9a-f]{64}")
MAX_BYTES = 2 * 1024 ** 3
# Plain console inputs besides run-outputs/<run_id>/** (each optional). The ledger is copied with the SQLite
# backup API into a standalone file; no journal, -wal or -shm file is ever listed here.
LEDGER = "processing-v1/ledger.sqlite"
FILES = (LEDGER, "agency-retention.csv", "agency-aliases.tsv", "agency-roster.tsv", "campaign.json")
MANIFEST = "EXPORT.json"


class ExportError(Exception):
    pass


def _need(ok, code):
    if not ok:
        raise ExportError(code)


def _sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _open_dir(parent_fd, name):
    """Open directory name below the pinned parent_fd without following a symlink; None when absent."""
    try:
        return os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd)
    except FileNotFoundError:
        return None
    except OSError:
        try:
            info = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        except OSError:
            raise ExportError("SOURCE_UNREADABLE")
        raise ExportError("SYMLINK_REFUSED" if stat.S_ISLNK(info.st_mode) else "NOT_REGULAR")


def _open_chain(root_fd, parts):
    """Walk parts from the pinned root_fd one no-follow openat at a time; return the pinned fd or None."""
    current = os.dup(root_fd)
    for part in parts:
        try:
            nxt = _open_dir(current, part)
        finally:
            os.close(current)
        if nxt is None:
            return None
        current = nxt
    return current


def _open_leaf(dir_fd, name):
    """Open one regular file relative to the pinned dir_fd; a symlink leaf is refused. Caller closes."""
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
    except OSError as error:
        raise ExportError("SYMLINK_REFUSED" if error.errno == errno.ELOOP else "SOURCE_UNREADABLE")
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise ExportError("NOT_REGULAR")
    return fd


def _write_fd(fd, dst):
    with os.fdopen(os.dup(fd), "rb") as handle:
        handle.seek(0)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        with open(dst, "wb") as out:
            shutil.copyfileobj(handle, out)


def _copy_file(dir_fd, name, dst):
    """Copy one regular file opened relative to the pinned dir_fd; a symlink leaf is refused."""
    fd = _open_leaf(dir_fd, name)
    try:
        _write_fd(fd, dst)
    finally:
        os.close(fd)


def _copy_tree(dir_fd, rel, dest):
    """Copy every regular file below the pinned dir_fd; any symlink or special file is refused."""
    with os.scandir(dir_fd) as scan:
        entries = sorted(scan, key=lambda entry: entry.name)
    for entry in entries:
        info = entry.stat(follow_symlinks=False)
        _need(not stat.S_ISLNK(info.st_mode), "SYMLINK_REFUSED")
        target = os.path.join(rel, entry.name)
        if stat.S_ISDIR(info.st_mode):
            child = _open_dir(dir_fd, entry.name)
            _need(child is not None, "SOURCE_UNREADABLE")
            try:
                _copy_tree(child, target, dest)
            finally:
                os.close(child)
        else:
            _copy_file(dir_fd, entry.name, os.path.join(dest, target))


def _open_reader(dir_fd, name):
    """Read-only SQLite connection on the ledger below the pinned dir_fd, inside an open read transaction."""
    reader = sqlite3.connect("file:/proc/self/fd/%d/%s?mode=ro" % (dir_fd, name), uri=True, timeout=30,
                             isolation_level=None)
    try:
        reader.execute("BEGIN")
        reader.execute("SELECT count(*) FROM sqlite_master").fetchall()
    except sqlite3.Error:
        reader.close()
        raise ExportError("LEDGER_INVALID")
    return reader


def _fd_numbers():
    """Open descriptor numbers of this process (the directory listing's own transient fd is left out)."""
    found = set()
    for entry in os.listdir("/proc/self/fd"):
        try:
            os.fstat(int(entry))
        except OSError:
            continue
        found.add(entry)
    return found


def _opened_since(before, identity):
    """True when a descriptor opened after the `before` set of fd numbers is the file with (st_dev, st_ino) identity."""
    for entry in _fd_numbers() - before:
        try:
            info = os.fstat(int(entry))
        except OSError:
            continue
        if (info.st_dev, info.st_ino) == identity:
            return True
    return False


def _between_main_and_wal_copy():
    """Test seam: runs after the main database file is copied and before its -wal/-shm are."""


def _backup_ledger(dir_fd, name, dst):
    """Back up the ledger as a SQLite-consistent snapshot without ever opening the source by a followable name.

    The leaf is pinned with O_NOFOLLOW. A read transaction is then held on the live database (its WAL cannot
    be reset by a checkpoint while it lives), and only inside that window are the main file and its -wal/-shm
    copied through the pinned directory. The read connection must hold the very inode that was pinned, so a leaf
    swapped to a symlink is refused. The backup API then runs on the copies.
    """
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    pinned = _open_leaf(dir_fd, name)
    reader = None
    try:
        info = os.fstat(pinned)
        before = _fd_numbers()
        reader = _open_reader(dir_fd, name)
        _need(_opened_since(before, (info.st_dev, info.st_ino)), "SYMLINK_REFUSED")
        with tempfile.TemporaryDirectory(dir=os.path.dirname(dst)) as scratch:
            work = os.path.join(scratch, name)
            _write_fd(pinned, work)
            _between_main_and_wal_copy()
            for suffix in ("-wal", "-shm"):
                try:
                    os.stat(name + suffix, dir_fd=dir_fd, follow_symlinks=False)
                except FileNotFoundError:
                    continue
                _copy_file(dir_fd, name + suffix, work + suffix)
            reader.close()
            reader = None
            _snapshot(work, dst)
    finally:
        if reader is not None:
            reader.close()
        os.close(pinned)


def _snapshot(work, dst):
    source = sqlite3.connect(work, timeout=30)
    target = sqlite3.connect(dst)
    try:
        source.backup(target)
        target.execute("PRAGMA journal_mode=DELETE")
        _need(target.execute("PRAGMA integrity_check").fetchone()[0] == "ok", "LEDGER_INVALID")
    finally:
        target.close()
        source.close()


def latest_run(project):
    root = os.open(os.path.abspath(project), os.O_RDONLY | os.O_DIRECTORY)
    try:
        base = _open_dir(root, "run-outputs")
    finally:
        os.close(root)
    _need(base is not None, "RUN_NOT_FOUND")
    try:
        with os.scandir(base) as scan:
            found = [(entry.stat(follow_symlinks=False).st_mtime, entry.name) for entry in scan
                     if entry.is_dir(follow_symlinks=False) and RUN_ID.fullmatch(entry.name)]
    finally:
        os.close(base)
    _need(found, "RUN_NOT_FOUND")
    return max(found)[1]


def _iso(now):
    return datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


OPEN_CHOICE_BUDGET = 3 * 1024 * 1024  # signing text for open choices (an item with no evidence) per export; beyond it, withheld


def _link_payloads(project, row, budget=None):
    """{request_id: exact signable payload} for each unambiguous candidate of a pending tie (a refused candidate is omitted).
    A tie with no candidate but open choices (``evidence.any_request``) gets the payloads of all its open choices, or none
    when they would exceed what is left of ``budget`` (a one-item list of bytes, shared by the export), so queue.json
    stays far below the console's read limit; such a tie then shows no signing text until a later export."""
    found = {}
    evidence = row["evidence"]
    candidates = evidence.get("candidates") or []
    open_choices = not candidates and evidence.get("supersedes") is None and evidence.get("any_request") or []
    for candidate in candidates or open_choices:
        try:
            choice = candidate["request_id"]
            found[choice] = approval_queue._payload(project, row, row["revision"], choice).decode("utf-8")
        except (approval_queue.ApprovalQueueError, KeyError, TypeError):
            continue
    if open_choices:
        size = sum(len(v.encode("utf-8")) for v in found.values())
        if budget is None or size > budget[0]:
            return {}
        budget[0] -= size
    return found


def _message_links(project):
    """Current link fingerprints and decision metadata, including lines that tie no request.
    None when the file cannot be read (the control is then withheld)."""
    try:
        return unmatched.link_fingerprints(project)
    except (OSError, ValueError):
        return None


def _link_evidence(project):
    """{decision id: link-evidence row} for the pending ties (C2; sender + date hints only, read-only). None when the
    evidence cannot be read: the review page then says it is unavailable, never 'no match'. Any failure of this advisory
    reader is contained here, so it can never make the queue model (decisions, payloads) unavailable."""
    from .outcomes import link_evidence
    try:
        return {row["decision_id"]: row for row in link_evidence.load(project)["messages"]}
    except Exception:
        return None


def _model_queue(project, now):
    folded, events = approval_queue._journal(project)  # one read: rows, payloads and histories agree
    rows, events = [approval_queue._public(folded[k]) for k in sorted(folded)], list(events)
    pending = [r for r in rows if r["status"] == "pending"]
    from . import mail_preview
    budget = [OPEN_CHOICE_BUDGET]
    model = {"rows": rows,
             "review_context": {r["id"]: mail_preview.review_context(project, r) for r in rows},
             "payloads": {r["id"]: approval_queue._payload(project, r, r["revision"]).decode("utf-8")
                          for r in pending if r["kind"] != draft_templates.MESSAGE_LINK},
             "link_payloads": {r["id"]: _link_payloads(project, r, budget)
                               for r in pending if r["kind"] == draft_templates.MESSAGE_LINK},
             "history": {r["id"]: approval_queue._history(folded[r["id"]], events) for r in rows}}
    links = _message_links(project)
    if links is not None:
        model["message_links"] = links
    return model


TIE_EVIDENCE = "tie-evidence.json"  # C2: advisory, its own file, so it can never grow or break queue.json
MAX_TIE_EVIDENCE = 8 * 1024 * 1024  # larger -> written as unavailable (the page asks for nothing it cannot show)


def _model_tie_evidence(project, now):
    """{"rows": {decision id: link-evidence row}} for the pending ties, or unavailable when the reader fails."""
    pending = [r for r in approval_queue.load_queue(project) if r["status"] == "pending"]
    if not any(r["kind"] == draft_templates.MESSAGE_LINK for r in pending):
        return {"rows": {}}
    evidence = _link_evidence(project)
    return {"state": "unavailable", "code": "link_evidence_unreadable"} if evidence is None else {"rows": evidence}


def _model_packets(project, now):
    status = public_packets.status(project, now, read_only=True)
    return {"pending": public_packets.pending(project, now, read_only=True), "status": status,
            "payloads": {r["id"]: public_packets.payload(project, r["id"], read_only=True).decode("utf-8")
                         for r in status["packets"] if r["status"] == "proposed"},
            "switch": public_packets.switch_state(project, read_only=True)}


def _model_public_updates(project, now):
    from . import console_oversight
    loaded = console_oversight._load_public(project)  # lock-free read-only fold; a failure is its own unavailable
    if loaded["state"] == "ok":
        loaded["switch"] = public_updates.switch_state(project, read_only=True)
    return loaded


def _model_mail_drafts(project, now):
    rows = mail_drafts.sent_from_mail(project, mail_drafts.placements(project))
    return {"rows": mail_drafts.gone_from_drafts(project, rows)}


def _model_sends(project, now):
    try:
        os.lstat(os.path.join(project, "approvals"))
    except FileNotFoundError:
        return {"rows": [], "journal": "absent"}  # a project without approvals/ has never logged a send
    except OSError:
        raise mail_send.MailSendError("send_io") from None
    return {"rows": mail_send.results(project, strict=True)}  # strict: never an empty or partial list on failure


def _model_ocr_pages(project, now):
    return console_ocr.model(project)  # OCR-REVIEW-ROUTE-1: pages awaiting a person, with their text; unavailable on its own


def _model_holds(project, now):
    return console_holds.model(project)  # DF2222-07: held documents, 12-hex prefixes and fixed codes only


def _model_followups(project, now, run_id=None):
    from . import console_followups  # FLK-REC-8: the selected run's text-free machine reading; no run id, no reading
    if run_id is None:
        return console_followups.unavailable()
    return console_followups.read(project, run_id)


FOLLOWUPS = "followup-reading.json"
CITED, CITED_SCHEMA = "cited-pages.json", "records-console-cited-pages-v1"  # DF2307-07: its own schema and compact serialization


def _model_cited(project, now, run_id=None, out_dir=None):
    from . import console_cited_pages  # cited pages of the selected run: citations from the staged copy, evidence read live
    if run_id is None:
        return {"state": "unavailable", "code": "no_run_id"}
    return console_cited_pages.read(project, run_id, out_dir)


def _mail_coverage(project, now):
    from . import mail_coverage
    return mail_coverage.model(project, now)


MODEL = {"queue.json": _model_queue, "packets.json": _model_packets, "public-updates.json": _model_public_updates,
         "mail-coverage.json": _mail_coverage,
         "mail-drafts.json": _model_mail_drafts, "sends.json": _model_sends, "ocr-pages.json": _model_ocr_pages,
         console_holds.NAME: _model_holds, FOLLOWUPS: _model_followups, CITED: _model_cited,
         TIE_EVIDENCE: _model_tie_evidence, ask_ledger.MODEL: ask_ledger.model}
PLAIN = {"campaign-summary.json"}  # the count projection (campaign_summary): its own schema, written last
MODEL_SCHEMA = "records-console-model-v1"
MODEL_DIR = "console-model"


def write_model(project, out_dir, now, models=None, *, run_id=None):
    """Write console-model/*.json for the live project, read by the existing readers (nothing is written to it).

    `models` is MODEL unless a caller writes one more file; a name in PLAIN is a self-describing document of its own schema."""
    project = os.path.abspath(project)
    pid = approval_queue._project_id(project)
    os.makedirs(os.path.join(out_dir, MODEL_DIR), mode=0o700, exist_ok=True)
    for name, make in (MODEL if models is None else models).items():
        head = {"schema": CITED_SCHEMA if name == CITED else MODEL_SCHEMA, "source_project_id": pid}
        try:
            if name in PLAIN:
                body = make(project, now)
            else:
                body = {**head, "state": "ok", **make(project, now, *{FOLLOWUPS: (run_id,), CITED: (run_id, out_dir)}.get(name, ()))}
            if body.get("state") != "ok" and name not in PLAIN:  # a source that reports its own unavailable state
                body = {**head, "state": "unavailable", "code": body.get("code") or "model_unreadable"}
        except (approval_queue.ApprovalQueueError, public_packets.PacketError, public_updates.PublicUpdatesError,
                mail_drafts.MailDraftError, mail_send.MailSendError) as error:
            body = {**head, "state": "unavailable", "code": error.code}
        except (OSError, ValueError, KeyError, TypeError):
            body = {**head, "state": "unavailable", "code": "model_unreadable"}
        if name == CITED:
            from . import console_cited_pages
            data = console_cited_pages.encode(body)
        else:
            data = (json.dumps(body, indent=1, sort_keys=True, allow_nan=False) + "\n").encode("utf-8")
        if name == TIE_EVIDENCE and len(data) > MAX_TIE_EVIDENCE:
            body = {**head, "state": "unavailable", "code": "tie_evidence_too_large"}
            data = (json.dumps(body, indent=1, sort_keys=True) + "\n").encode("utf-8")
        path = os.path.join(out_dir, MODEL_DIR, name)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "wb") as out:
            out.write(data)
    return {"schema": MODEL_SCHEMA, "source_project_id": pid, "generated_at": _iso(now)}


def _applied(project):
    """The decisions-apply receipts (DFGL-16C) as manifest keys: applied entry ids, and every entry's outcome code (a refusal
    is shown by the panel as ``not applied: <code>``). Read-only on the live project."""
    from . import console_apply
    try:
        done = console_apply.receipts(project)
    except approval_queue.ApprovalQueueError:
        raise ExportError("RECEIPTS_INVALID") from None
    return {"applied_journal_ids": [i for i, o in done.items() if o == "APPLIED"],
            "apply_outcomes": {i: {"outcome": o} if o == "APPLIED" else {"outcome": o, "refusal": o}
                               for i, o in done.items()}}


def build(project, run_id, dest):
    """Write the export tree for run_id into dest (an empty directory) and return the manifest."""
    _need(isinstance(run_id, str) and RUN_ID.fullmatch(run_id) and run_id not in (".", ".."), "RUN_ID_INVALID")
    project = os.path.abspath(project)
    root = os.open(project, os.O_RDONLY | os.O_DIRECTORY)
    try:
        run_fd = _open_chain(root, ["run-outputs", run_id])
        _need(run_fd is not None, "RUN_NOT_FOUND")
        try:
            _copy_tree(run_fd, os.path.join("run-outputs", run_id), dest)
        finally:
            os.close(run_fd)
        now = time.time()  # one instant for the model, the count summary and the manifest
        model = write_model(project, dest, now, run_id=run_id)
        for rel in FILES:
            parts = rel.split("/")
            parent = _open_chain(root, parts[:-1])
            if parent is None:
                continue
            try:
                try:
                    os.stat(parts[-1], dir_fd=parent, follow_symlinks=False)
                except FileNotFoundError:
                    continue
                (_backup_ledger if rel == LEDGER else _copy_file)(parent, parts[-1], os.path.join(dest, rel))
            finally:
                os.close(parent)
    finally:
        os.close(root)
    from . import campaign_summary  # local: console_home/console_snapshot import this module
    summary = campaign_summary.project(dest, run_id, approval_queue._project_id(project), "building", now)
    write_model(project, dest, now, {"campaign-summary.json": lambda _project, _now: summary})
    files = {}
    for base, _, names in os.walk(dest):
        for name in names:
            path = os.path.join(base, name)
            files[os.path.relpath(path, dest)] = _sha256_file(path)
    _need(sum(os.path.getsize(os.path.join(dest, rel)) for rel in files) <= MAX_BYTES, "EXPORT_TOO_LARGE")
    manifest = {"approval_anchor": approval.anchor_state(), "schema": SCHEMA, "run_id": run_id, "source_project_id": approval_queue._project_id(project),
                "exported_at": _iso(now),
                "files": dict(sorted(files.items())), "model": model, **_applied(project)}
    Path(dest, MANIFEST).write_text(json.dumps(manifest, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    return manifest


def write_tar(root, handle):
    with tarfile.open(fileobj=handle, mode="w|", format=tarfile.GNU_FORMAT) as tar:
        names = sorted(os.path.relpath(os.path.join(b, n), root) for b, _, ns in os.walk(root) for n in ns)
        for rel in names:
            info = tarfile.TarInfo(rel)
            info.size = os.path.getsize(os.path.join(root, rel))
            info.mode = 0o600
            info.mtime = 0
            info.uname = info.gname = ""
            with open(os.path.join(root, rel), "rb") as source:
                tar.addfile(info, source)


def export_main(argv=None):
    parser = argparse.ArgumentParser(prog="records console-export", description=__doc__)
    parser.add_argument("--project", required=True)
    pick = parser.add_mutually_exclusive_group(required=True)
    pick.add_argument("--run-id")
    pick.add_argument("--latest", action="store_true")
    out = parser.add_mutually_exclusive_group(required=True)
    out.add_argument("--out")
    out.add_argument("--stdout", action="store_true")
    args = parser.parse_args(argv)
    try:
        run_id = latest_run(args.project) if args.latest else args.run_id
        if args.stdout:
            with tempfile.TemporaryDirectory(prefix="console-export-") as tmp:
                build(args.project, run_id, tmp)
                write_tar(tmp, sys.stdout.buffer)
            sys.stdout.buffer.flush()
        else:
            os.makedirs(args.out, mode=0o700)  # must not exist yet
            build(args.project, run_id, args.out)
    except (ExportError, OSError, sqlite3.Error) as error:
        print(f"console-export: refused ({error if isinstance(error, ExportError) else type(error).__name__})",
              file=sys.stderr)
        return 1
    return 0


# ---- host side ------------------------------------------------------------------------------------

def _check_dir(out):
    _need(isinstance(out, str) and os.path.isabs(out), "EXPORT_DIR_INVALID")
    try:
        info = os.lstat(out)
        ok = (stat.S_ISDIR(info.st_mode) and os.path.realpath(out) == out and info.st_uid == os.geteuid()
              and stat.S_IMODE(info.st_mode) == 0o700)
    except OSError:
        ok = False
    _need(ok, "EXPORT_DIR_INVALID")


def _unpack(handle, staging):
    """Stream the tar into staging: plain files only, relative sorted-safe names, no duplicate."""
    seen, total = {}, 0
    with tarfile.open(fileobj=handle, mode="r|") as tar:
        for member in tar:
            parts = member.name.split("/")
            _need(member.isreg() and not member.name.startswith("/") and ".." not in parts
                  and "" not in parts and "." not in parts and member.name not in seen, "EXPORT_TAR_INVALID")
            total += member.size
            _need(total <= MAX_BYTES, "EXPORT_TOO_LARGE")
            path = os.path.join(staging, member.name)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            digest = hashlib.sha256()
            with open(path, "wb") as target, tar.extractfile(member) as source:
                for block in iter(lambda: source.read(1 << 20), b""):
                    digest.update(block)
                    target.write(block)
            seen[member.name] = digest.hexdigest()
    return seen


def _verify(staging, seen):
    _need(MANIFEST in seen, "EXPORT_MANIFEST_MISSING")
    try:
        manifest = json.loads(Path(staging, MANIFEST).read_text(encoding="utf-8"))
        files = manifest["files"]
        run_id, project_id = manifest["run_id"], manifest["source_project_id"]
        ok = (manifest["schema"] == SCHEMA and isinstance(files, dict) and isinstance(run_id, str)
              and RUN_ID.fullmatch(run_id) and isinstance(project_id, str) and re.fullmatch("[0-9a-f]{16}", project_id)
              and all(isinstance(v, str) and HEX.fullmatch(v) for v in files.values()))
    except (OSError, ValueError, KeyError, TypeError):
        ok = False
    _need(ok, "EXPORT_MANIFEST_INVALID")
    _need(files == {k: v for k, v in seen.items() if k != MANIFEST}, "EXPORT_HASH_MISMATCH")
    return run_id


def _seal(top):
    for base, dirs, names in os.walk(top, topdown=False):
        for name in names:
            os.chmod(os.path.join(base, name), 0o400)
        if base != top:  # the top directory is sealed after the rename (renaming a directory needs write on it)
            os.chmod(base, 0o500)


def install(out, handle):
    _check_dir(out)
    with retention.directory(None, out) as root:
        fcntl.flock(root, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return _install(out, handle)


def _install(out, handle):
    _check_dir(out)
    exports = os.path.join(out, "exports")
    os.makedirs(exports, mode=0o700, exist_ok=True)
    _need(os.path.realpath(exports) == exports and not os.path.islink(exports), "EXPORT_DIR_INVALID")
    staging = tempfile.mkdtemp(prefix=".staging-", dir=out)
    try:
        run_id = _verify(staging, _unpack(handle, staging))
        name = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ-") + run_id
        _need(NAME.fullmatch(name) and not os.path.lexists(os.path.join(exports, name)), "EXPORT_EXISTS")
        _seal(staging)
        final = os.path.join(exports, name)
        os.rename(staging, final)
        os.chmod(final, 0o500)
        link = os.path.join(out, ".current.tmp")
        if os.path.lexists(link):
            os.unlink(link)
        os.symlink(f"exports/{name}", link)  # relative target
        os.replace(link, os.path.join(out, "current"))
    except BaseException:
        if os.path.isdir(staging):
            shutil.rmtree(staging, ignore_errors=True)
        raise
    return name


def retention_preview(out, retained):
    return _retention(out, retained)


def retain_exports(out, current, policy_path):
    retained, copies = retention.policy(policy_path, NAME)
    return _retention(out, retained, (current, copies))


def _retention(out, retained, apply=None):
    _check_dir(out)
    retained = set(retained)
    _need(all(NAME.fullmatch(name) for name in retained), "RETENTION_KEEP_LIST_INVALID")
    with ExitStack() as stack:
        def directory(parent, name):
            fd = _open_dir(parent, name)
            if fd is None:
                raise ExportError("RETENTION_DIRECTORY_MISSING")
            stack.callback(os.close, fd)
            return fd

        root = directory(None, out)
        if apply is not None:
            fcntl.flock(root, fcntl.LOCK_EX | fcntl.LOCK_NB)
        exports = directory(root, "exports")
        if apply is not None:
            retention.recover(exports, NAME)
        target = os.readlink("current", dir_fd=root)
        prefix, _, current = target.partition("/")
        _need(prefix == "exports" and NAME.fullmatch(current), "RETENTION_CURRENT_INVALID")
        _need(apply is None or current == apply[0], "RETENTION_CURRENT_MOVED")

        def sealed(info):
            return (stat.S_ISDIR(info.st_mode) and info.st_uid == os.geteuid()
                    and stat.S_IMODE(info.st_mode) == 0o500)

        entries = {}
        for name in os.listdir(exports):
            if NAME.fullmatch(name):
                info = os.stat(name, dir_fd=exports, follow_symlinks=False)
                if sealed(info):
                    entries[name] = info
        _need(current in entries, "RETENTION_CURRENT_INVALID")
        keep = set(sorted(entries, reverse=True)[:30]) | retained | {current}
        possible, busy, removed = [], [], []

        def unchanged():
            _need(os.readlink("current", dir_fd=root) == target, "RETENTION_CURRENT_MOVED")
            _need(all(os.path.samestat(os.fstat(fd), os.stat(name, dir_fd=parent, follow_symlinks=False))
                      for fd, name, parent in ((root, out, None), (exports, "exports", root))),
                  "RETENTION_DIRECTORY_MOVED")

        readers = retention.process_readers(Path(out) / 'exports') if apply else set()
        for name in sorted(entries.keys() - keep):
            if apply is not None and name not in apply[1]:
                continue
            if name in readers:
                busy.append(name)
                continue
            fd = _open_dir(exports, name)
            if fd is None:
                raise ExportError("RETENTION_EXPORT_MOVED")
            try:
                info = os.fstat(fd)
                _need(sealed(info) and os.path.samestat(entries[name], info), "RETENTION_EXPORT_MOVED")
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    busy.append(name)
                    continue
                manifest = os.stat(MANIFEST, dir_fd=fd, follow_symlinks=False)
                _need(stat.S_ISREG(manifest.st_mode) and manifest.st_uid == os.geteuid()
                      and stat.S_IMODE(manifest.st_mode) == 0o400, "RETENTION_MANIFEST_INVALID")
                possible.append(name)
                if apply is not None:
                    mount_id = retention.mount(exports)
                    with os.fdopen(os.open(MANIFEST, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                                           dir_fd=fd), 'rb') as handle:
                        info = os.fstat(handle.fileno())
                        _need(retention.identity(info) == retention.identity(manifest)
                              and retention.mount(handle.fileno()) == mount_id and info.st_size <= 1024 * 1024,
                              "RETENTION_MANIFEST_INVALID")
                        names = json.load(handle)['files']
                    _need(isinstance(names, dict), "RETENTION_MANIFEST_INVALID")
                    rows = retention.tree(fd, mount_id, expected={MANIFEST, *names})
                    seen = {path: digest for path, (_, digest) in rows.items() if digest is not None}
                    _need(_verify(Path(f'/proc/self/fd/{fd}'), seen) == name[17:]
                          and retention.fingerprint(rows) == apply[1][name], "RETENTION_COPY_UNPROVEN")
                    _need(retention.identity(os.fstat(fd)) == retention.identity(entries[name]),
                          "RETENTION_EXPORT_MOVED")
                    unchanged()
                    if retention.retire(exports, name, fd, rows, mount_id):
                        removed.append(name)
                    else:
                        busy.append(name)
            finally:
                os.close(fd)
        unchanged()
        if apply is not None:
            return dict(state="RETENTION_APPLIED" if removed else "RETENTION_NO_ELIGIBLE_COPIES",
                        removed=removed, busy=busy)
        return dict(state="PREVIEW_ONLY", current=current, kept=sorted(keep & entries.keys()),
                    busy=busy, possible=possible)


def import_main(argv=None):
    parser = argparse.ArgumentParser(prog="records console-import", description=__doc__)
    parser.add_argument("--out", required=True)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--from-tar", metavar="FILE|-")
    mode.add_argument("--retention-preview", metavar="KEEP_LIST",
                      help="list possible old exports; KEEP_LIST names explicitly referenced exports, one per line")
    mode.add_argument("--retention-after-import", nargs=2, metavar=("CURRENT", "POLICY"))
    args = parser.parse_args(argv)
    try:
        if args.retention_after_import is not None:
            print(json.dumps(retain_exports(args.out, *args.retention_after_import), sort_keys=True))
            return 0
        if args.retention_preview is not None:
            with open(args.retention_preview, encoding="utf-8") as keep:
                result = retention_preview(args.out, keep.read().splitlines())
            print(json.dumps(result, sort_keys=True))
            return 0
        if args.from_tar == "-":
            name = install(args.out, sys.stdin.buffer)
        else:
            with open(args.from_tar, "rb") as handle:
                name = install(args.out, handle)
    except (ExportError, OSError, tarfile.TarError, EOFError, ValueError, KeyError, TypeError) as error:
        code = error if isinstance(error, (ExportError, retention.RetentionError)) else type(error).__name__
        print(f"console-import: refused ({code})",
              file=sys.stderr)
        return 1
    print(f"console-import: installed exports/{name}")
    return 0
