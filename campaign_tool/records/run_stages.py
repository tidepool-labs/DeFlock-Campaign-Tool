"""Container-side stage adapters for the records run (T11i, Phase 1).

``python3 -m campaign_tool.records.run_stages STAGE --project DIR ...`` runs one
real work stage inside the Flock container (or an isolated TEST sandbox
container) and prints exactly one ``records-stage-result-v1`` JSON line last on
stdout. The host-side orchestrator (``run_orchestrator``) folds that line into
the run report.

``DIR`` is a records project: ``mail-history/``, ``processing-v1/`` and
``portal-queue-v1/``. Stages:

* ``sync``: inventory of the mail-history export. With ``--sync-script`` the
  existing Flock mail sync runs first, bounded; without it (TEST) the frozen
  export is only counted. No network is opened by this module.
* ``delta``: ``records adopt-mail`` dry run: what adoption would change.
* ``adoption``: ``records adopt-mail --apply`` with the owner-only config.
  Coded gaps (G option c) are counted, never dropped; identity conflicts and
  unaccepted gaps fail the stage (the adopter is fail-closed per identity).
  Before any apply that could write, the canonical ledger and intake catalog
  are backed up (SQLite backup API) into ``processing-v1/backups/<run_id>/``
  with a hash manifest, rotated to the newest 9 runs. A backup failure fails
  the stage as ``ADOPT_BACKUP_FAILED`` and the apply is never attempted. Only
  positive proof that apply can write nothing (the gate closed, or nothing
  pending / unfinalized / incomplete) skips the backup as
  ``ADOPT_BACKUP_SKIPPED``; an indeterminate dry-run takes the backup
  (fail closed). The backup is taken under the records-root writer lock.
  With ``--mark-seen-config`` (operator stage plan only, default off) saved
  inbox mail is then marked read (``mail_seen``) and the message numbers are
  listed in the result; a failure there is an info code and never changes this
  stage's status.
* ``portal``: builds mail-delta notices from preserved messages in memory,
  runs T8 allowlist-gated intake into ``portal-queue-v1`` and then a fetch
  *dry run* by default. Only explicit plan.portal.fetch.apply enables the
  existing fetch engine through the plan-to-CLI bridge. The allowlist is
  only read. Items the fetch left ``blocked`` (e.g. an
  HTTP 404) are counted on every run (warn ``PORTAL_HTTP_404`` /
  ``PORTAL_FETCH_BLOCKED``) until they are resolved.
* ``extract``: Phase 1 (G 2026-10-19) native text only (``native_extract``).
  Every original whose ledger extract stage is pending goes through the
  engine's existing extraction, enrollment and installed extraction check
  under the processing root lock. Each run has a document cap and its own
  deadline. Each document gets one outcome code (``EXTRACTED``,
  ``AWAITING_OCR``, ``CORRUPT_DOCUMENT``, ...). The stage result carries those
  codes as counts in ``outcomes``. Scanned/no-text documents are counted as
  ``AWAITING_OCR``, never dropped. The parsers come from the interpreter the
  stage runs under: the stage plan's ``CONTAINER_PYTHON`` is the campaign-tool
  parser venv (``/opt/campaign-tool/venv``). Without pypdf/openpyxl, PDF and
  XLSX documents are coded ``PARSER_MISSING`` and not attempted. The document
  cap counts parse attempts only; images, unsupported forms and missing-parser
  documents are counted on every run without using it. XLSX is accepted only
  with ``--workbook-policy`` naming the pinned read-only native workbook
  component (``workbook_policy.load_native_workbook_policy``); without it,
  workbooks are held as ``WORKBOOK_POLICY_REQUIRED``. The flag comes from the
  operator stage plan only, and the TEST plan does not set it (owner policy
  authorization is a deployment gate, docs/NATIVE-WORKBOOK-COMPOSITION.md).
  ``--catalog-new-adoptions`` (operator stage plan only, default off) then
  advances only the deterministic catalog stage for in-scope documents this
  run's adoption added, bound to ``--run-id`` (``catalog_new``); the extract
  result line is unchanged and its counts go to ``runs/catalog-new-<run>.json``.
* ``digest_gates``: ledger stage-state roll-up for the gated stages; anything
  past privacy needs the owner, so it is review-required, never accepted.
* ``outputs``: writes a counts-only snapshot under ``DIR/run-outputs/``.
  Nothing is published or sent.

``digest_gates`` and ``outputs`` read the ledger (and portal
queue) with ``immutable=1``, like ``adopt-mail``'s dry run, so counting never
creates ``-wal``/``-shm`` sidecars. A non-empty WAL or rollback journal (an
active or crashed writer) is reported as ``*_LEDGER_BUSY`` and not read. The
writers (``adoption``, ``extract``) hold the records-root lock, and their last
connection close checkpoints the WAL. ``extract`` itself writes the ledger: a
database that another connection holds locked or busy (an attended writer such as
the holds release) is reported as ``EXTRACT_LEDGER_BUSY`` (warn, rc 0, no outcome
list written, the next run retries). Any other ledger error stays
``EXTRACT_LEDGER_UNREADABLE`` (fail).

Every stage runs under its own container-side deadline (``--timeout``): killing
a ``docker exec`` client does not stop work inside the container, so the
adapter enforces its own limit and kills its children's process group.

The result line carries only enums, counts and fixed codes: no paths, URLs,
addresses or record text. A machine-valid result is review-required, not
semantic acceptance of the run.
"""
import argparse
import contextlib
from datetime import datetime, timezone
from email import policy as email_policy
from email.parser import BytesParser
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import sqlite3
import stat
import subprocess
import sys
import threading
import time
import traceback

from . import run_report

STAGES = ("sync", "delta", "adoption", "portal", "extract", "digest_gates", "outputs")
GATED = ("catalog", "detect", "review", "compare", "privacy")
MAX_EML_BYTES = 64 * 1024 * 1024
MAX_NOTICE_BODY = 2 * 1024 * 1024
BACKUP_KEEP = 9
BACKUP_DIR_NAME = "backups"
BACKUP_MANIFEST = "manifest.json"
# AUD-DF1: TEST plans pass --require-sandbox; same marker as scripts/t12_fault_inject.py.
SANDBOX_MARKER = ".t12-sandbox-v1"
# (backup file name, source path relative to the processing root)
BACKUP_SOURCES = (("ledger.sqlite", "ledger.sqlite"),
                  ("intake.sqlite", os.path.join("intake", "intake.sqlite")))


class StageTimeout(Exception):
    pass


def result(status, counts, error_code=None, **extra):
    out = {"stage_result_version": 1, "status": status,
           "counts": {key: int(counts.get(key, 0)) for key in ("input", "output", "failed", "skipped")},
           "error_code": error_code}
    for key in ("new_data", "review_required", "needs_g", "outcomes", "arrival_summary", "internal",
                "draft_queue_counts", "mail_seen"):
        if extra.get(key):
            out[key] = extra[key]
    return out


def internal_error(error):
    """Exception class and innermost campaign_tool function only: no message, argument, path or line."""
    root, where = Path(__file__).resolve().parent.parent, None
    for frame, _ in traceback.walk_tb(error.__traceback__):
        try:
            rel = Path(frame.f_code.co_filename).resolve().relative_to(root)
        except ValueError:
            continue
        where = ".".join(("campaign_tool", *rel.with_suffix("").parts, frame.f_code.co_name))
    return {"type": re.sub(r"\W", "_", type(error).__name__)[:64],
            "where": re.sub(r"[^\w.<>]", "_", where or "unknown")[:160]}


DRAFT_QUEUE_PRODUCERS = ("received_items", "message_links", "followup_clock", "followup_engine", "next_steps")


def known_count(summary, key):
    """A producer's newly created count when it is a strict non-negative int, else None (unknown, never 0)."""
    value = summary.get(key) if isinstance(summary, dict) else None
    return value if type(value) is int and value >= 0 else None


def needs(*items):
    """``needs(("CODE", "action", n), ...)`` keeping only positive counts."""
    return [{"code": code, "severity": severity, "count": int(count)}
            for code, severity, count in items if count and count > 0]


MAX_CHILD_STDOUT = 16 * 1024 * 1024


def _kill_group(pgid):
    try:
        os.killpg(pgid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


def run_child(argv, timeout):
    """Run a child in its own session; on timeout kill the whole group.

    stdout is captured for parsing only (never logged); stderr is discarded.
    The deadline is on the child's own exit, not on stdout EOF: a descendant
    left running with the inherited stdout would otherwise hold the stage open
    until the deadline. After the child exits (or times out) its whole process
    group is killed, which also closes any inherited copy of the pipe.
    """
    proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            stdin=subprocess.DEVNULL, start_new_session=True)
    chunks, size = [], 0

    def pump():
        nonlocal size
        while True:
            data = proc.stdout.read1(65536)
            if not data:
                return
            if size < MAX_CHILD_STDOUT:
                chunks.append(data[:MAX_CHILD_STDOUT - size])
                size += len(chunks[-1])

    reader = threading.Thread(target=pump, daemon=True)
    reader.start()
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        _kill_group(proc.pid)
        proc.wait()
        raise StageTimeout() from None
    finally:
        _kill_group(proc.pid)  # no descendant outlives the stage
        reader.join(5)
        if not reader.is_alive():
            proc.stdout.close()
    return proc.returncode, b"".join(chunks)


def last_json(raw):
    try:
        text = raw.decode("utf-8")
    except UnicodeError:
        return None
    try:
        value = json.loads(text)
        return value if isinstance(value, dict) else None
    except ValueError:
        pass
    for line in reversed([line for line in text.splitlines() if line.strip()]):
        try:
            value = json.loads(line)
        except ValueError:
            continue
        return value if isinstance(value, dict) else None
    return None


def paths(project):
    project = Path(project)
    return project / "mail-history", project / "processing-v1", project / "portal-queue-v1"


class LedgerBusy(Exception):
    """A non-empty WAL or a rollback journal: a writer is active or crashed."""


def _sidecars(path):
    keys = []
    for suffix in ("", "-wal", "-shm", "-journal"):
        try:
            info = os.lstat(str(path) + suffix)
            keys.append((info.st_ino, info.st_size, info.st_mtime_ns))
        except FileNotFoundError:
            keys.append(None)
    return keys


@contextlib.contextmanager
def snapshot_ro(path):
    """Count-only read that never creates, changes or removes a file.

    Same contract as ``mail_adoption._snapshot_db``: ``mode=ro`` alone creates
    ``-shm`` (and replays a crashed writer's WAL), so a cleanly checkpointed
    database is read with ``immutable=1``, touching no sidecar. A non-empty WAL
    or a rollback journal raises ``LedgerBusy`` before anything is opened, and
    a sidecar or file identity that changes during the read raises it after.
    The adoption stage (a writer under the records-root lock) settles the WAL
    before these stages run. A missing file is an error, never created.
    """
    path = Path(path)
    before = _sidecars(path)
    if before[0] is None:
        raise sqlite3.OperationalError("database_missing")
    if (before[1] is not None and before[1][1] > 0) or before[3] is not None:
        raise LedgerBusy()
    con = sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True, timeout=5)
    try:
        con.execute("PRAGMA query_only=ON")
        yield con
    finally:
        con.close()
    if _sidecars(path) != before:
        raise LedgerBusy()


def ledger_ro(processing):
    return snapshot_ro(processing / "ledger.sqlite")


def ledger_locked(error):
    """True when a sqlite3 error says another connection holds the database (locked or busy)."""
    text = str(error).lower()
    return "locked" in text or "busy" in text


def busy(code):
    return result("warn", {"skipped": 1}, code, needs_g=needs(("LEDGER_WAL_PENDING", "info", 1))), 0


# --- sync -------------------------------------------------------------------

def stage_sync(args):
    mail, _, _ = paths(args.project)
    synced = None
    if args.sync_script:
        code, _ = run_child([sys.executable, "-B", args.sync_script], args.child_timeout)
        if code != 0:
            return result("fail", {"failed": 1}, "SYNC_FAILED"), 1
        synced = True
    receipts = mail / "receipts"
    if not receipts.is_dir():
        return result("fail", {"failed": 1}, "SYNC_EXPORT_MISSING"), 1
    count = sum(1 for path in receipts.iterdir() if path.suffix == ".json")
    status_ok = True
    try:
        json.loads((mail / "SYNC-STATUS.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        status_ok = False
    if not status_ok:
        return result("warn", {"input": count, "output": count}, "SYNC_STATUS_UNREADABLE"), 0
    if synced is None:
        # Offline TEST copy: nothing was fetched; the frozen export is counted only.
        return result("ok", {"input": count, "output": count},
                      needs_g=needs(("SYNC_OFFLINE_SNAPSHOT", "info", 1))), 0
    return result("ok", {"input": count, "output": count}), 0


# --- delta / adoption -------------------------------------------------------

def adopt_mail(args, apply, *, config=False):
    mail, processing, _ = paths(args.project)
    argv = [sys.executable, "-B", "-m", "campaign_tool.records", "adopt-mail",
            "--root", str(processing), "--mail-history", str(mail)]
    if config or apply:
        argv += ["--config", args.config]
    if apply:
        argv += ["--apply"]
    code, out = run_child(argv, args.child_timeout)
    return code, last_json(out)


def _adoption_needs(report):
    conflicts = sum((report.get("identity_conflicts") or {}).values())
    unaccepted = sum((report.get("unaccepted_coded_gaps") or {}).values())
    # Receipts the adopter could not load (e.g. a duplicate receipt identity) block the run;
    # count them so the block has a visible reason.
    receipt_gaps = sum(value for value in (report.get("gaps") or {}).values() if isinstance(value, int))
    return conflicts, unaccepted, needs(
        ("ADOPTION_CODED_GAPS", "info", report.get("coded_gap_messages", 0)),
        ("ADOPTION_IDENTITY_CONFLICT", "blocking", conflicts),
        ("ADOPTION_UNACCEPTED_GAP", "blocking", unaccepted),
        ("ADOPTION_RECEIPT_GAPS", "blocking", receipt_gaps))


def _gap_partition(res, report):
    """Attach the coded-gap partition (DF1117L-05) to a classified delta/adoption result."""
    from .mail_adoption import ACCEPTED_GAP_CODES
    rows = run_report.gap_partition(report, ACCEPTED_GAP_CODES)
    if rows is not None:
        res["outcomes"] = rows
    return res


def stage_delta(args):
    code, report = adopt_mail(args, apply=False)
    if report is None or report.get("status") == "refused" or "receipts" not in report:
        return result("fail", {"failed": 1}, "DELTA_REFUSED"), 1
    conflicts, unaccepted, items = _adoption_needs(report)
    counts = {"input": report["receipts"], "output": report.get("eligible_new_messages", 0),
              "skipped": report.get("already_adopted", 0) + report.get("coded_gap_messages", 0),
              "failed": conflicts + unaccepted}
    if code not in (0, 3):
        return _gap_partition(result("fail", counts, "DELTA_FAILED", needs_g=items), report), 1
    status, error = ("warn", "DELTA_BLOCKING_CONFLICTS") if code == 3 else ("ok", None)
    return _gap_partition(result(status, counts, error, needs_g=items), report), 0


# --- adoption backup --------------------------------------------------------

class BackupFailure(Exception):
    """A pre-adoption backup could not be completed or verified."""


def _backup_database(source, target):
    """Copy one live SQLite database with the backup API, then verify the copy.

    The source is opened read-write (so a WAL left by a crashed writer is
    recovered into the copy), copied with ``Connection.backup`` (never a file
    copy of a live database), and the copy is integrity-checked. Returns
    ``(sha256_hex, byte_count)``. Raises ``BackupFailure`` on a missing or
    non-regular source, on any copy/read error (a corrupt source, a full disk,
    an I/O failure), or on an integrity check other than ``ok``.
    """
    source, target = Path(source), Path(target)
    try:
        info = source.lstat()
    except FileNotFoundError:
        raise BackupFailure("source_missing") from None
    except OSError as error:
        raise BackupFailure("source_unreadable") from error
    if not stat.S_ISREG(info.st_mode):
        raise BackupFailure("source_not_regular")
    try:
        src = sqlite3.connect(str(source), timeout=5)
        try:
            dst = sqlite3.connect(str(target))
            try:
                src.backup(dst)
            finally:
                dst.close()
        finally:
            src.close()
        check = sqlite3.connect("file:%s?mode=ro" % target, uri=True)
        try:
            row = check.execute("PRAGMA integrity_check").fetchone()
        finally:
            check.close()
        if row is None or row[0] != "ok":
            raise BackupFailure("integrity_check_failed")
        digest, size = hashlib.sha256(), 0
        with target.open("rb") as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(block)
                size += len(block)
        return digest.hexdigest(), size
    except BackupFailure:
        raise
    except (sqlite3.Error, OSError) as error:
        raise BackupFailure("backup_copy_failed") from error


def _remove_backup_dir(path, backups_dir):
    """Unlink the regular files and symlinks directly in ``path``, then rmdir.

    Never recurses, never follows a symlink (neither on ``path`` itself nor on
    any entry inside it), and never removes a non-directory. ``path`` must sit
    directly under ``backups_dir``; any other path is refused untouched. This
    is the only removal path, so rotation can never delete outside ``backups/``.
    """
    path = Path(path)
    if path.parent != Path(backups_dir) or path.name in (".", ".."):
        return
    try:
        info = os.lstat(path)
    except (FileNotFoundError, OSError):
        return
    if not stat.S_ISDIR(info.st_mode):
        return
    try:
        with os.scandir(path) as entries:
            for entry in entries:
                try:
                    info = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                if stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode):
                    os.unlink(entry.path)
    except OSError:
        return
    try:
        os.rmdir(path)
    except OSError:
        pass


def _rotate_backups(backups_dir, keep=BACKUP_KEEP):
    """Keep only the newest ``keep`` run-backup directories directly under
    ``backups_dir``; remove the rest one directory at a time.

    Refuses to act unless ``backups_dir`` is a real directory (``lstat``, so a
    symlink is not followed), so rotation can never follow a link outside the
    backup root. A missing or non-directory ``backups_dir`` is left untouched.
    """
    try:
        info = os.lstat(backups_dir)
    except (FileNotFoundError, OSError):
        return
    if not stat.S_ISDIR(info.st_mode):
        return
    candidates = []
    for entry in os.scandir(backups_dir):
        try:
            info = entry.stat(follow_symlinks=False)
        except OSError:
            continue
        if stat.S_ISDIR(info.st_mode):
            candidates.append((info.st_mtime_ns, info.st_ino, entry.path))
    candidates.sort(key=lambda item: item[:2], reverse=True)
    for _, _, path in candidates[keep:]:
        _remove_backup_dir(path, backups_dir)


def _prepare_backups_dir(backups_dir):
    """Return the backups directory, creating it (0700) only when it is absent.

    The directory is resolved with ``lstat``, so an existing symlink (or any
    non-directory) is refused with ``BackupFailure`` rather than followed --
    neither the backup writes nor rotation may act through a link outside the
    records root. Creation is a single (non-parents) ``mkdir`` on the already
    resolved processing root, so an unchecked intermediate path is never walked.
    """
    try:
        info = os.lstat(backups_dir)
    except FileNotFoundError:
        try:
            os.mkdir(backups_dir, mode=0o700)
        except OSError as error:
            raise BackupFailure("backups_dir_create_failed") from error
        return Path(backups_dir)
    except OSError as error:
        raise BackupFailure("backups_dir_unreadable") from error
    if not stat.S_ISDIR(info.st_mode):
        raise BackupFailure("backups_dir_not_directory")
    return Path(backups_dir)


_RUN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")


def _safe_run_dir_name(run_id):
    """Accept only a strict run-id token; never ``.``, ``..``, empty or dot-leading.

    The token becomes a single directory name directly under ``backups/``, so
    anything else is rejected (never silently sanitised into a different name)
    with ``BackupFailure`` rather than risk resolving outside the backup root.
    """
    if not isinstance(run_id, str) or not _RUN_ID_RE.match(run_id):
        raise BackupFailure("invalid_run_id")
    return run_id


def backup_adoption_dbs(processing, run_id):
    """Back up the canonical ledger and intake catalog before an adoption apply.

    Copies ``ledger.sqlite`` and ``intake/intake.sqlite`` into
    ``<processing>/backups/<run_id>/`` (directory 0700, files 0600) and writes
    a manifest ``{run_id, utc, files:[{name, sha256, bytes}]}``. Rotates the
    backup directory to the newest ``BACKUP_KEEP`` runs. Returns the total
    backup byte count. Raises ``BackupFailure`` for an invalid run-id, a
    missing/corrupt source, a copy or I/O failure, or a failed integrity check.
    """
    name = _safe_run_dir_name(run_id)
    backups_dir = _prepare_backups_dir(Path(processing) / BACKUP_DIR_NAME)
    run_dir = backups_dir / name
    # Defense in depth: the run directory must sit directly under backups/.
    if run_dir.parent != backups_dir or run_dir.name in (".", ".."):
        raise BackupFailure("invalid_run_id")
    old = os.umask(0o077)
    try:
        try:
            if run_dir.exists():
                _remove_backup_dir(run_dir, backups_dir)
            run_dir.mkdir(mode=0o700)
            os.chmod(run_dir, 0o700)
            files, total = [], 0
            for source_name, relative in BACKUP_SOURCES:
                target = run_dir / source_name
                digest, size = _backup_database(Path(processing) / relative, target)
                os.chmod(target, 0o600)
                files.append({"name": source_name, "sha256": digest, "bytes": size})
                total += size
            manifest = {"run_id": run_id,
                        "utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                        "files": files}
            manifest_path = run_dir / BACKUP_MANIFEST
            manifest_path.write_text(json.dumps(manifest, sort_keys=True) + "\n", encoding="utf-8")
            os.chmod(manifest_path, 0o600)
        except BackupFailure:
            raise
        except (OSError, sqlite3.Error) as error:
            raise BackupFailure("backup_io_failed") from error
    except BaseException:
        _remove_backup_dir(run_dir, backups_dir)
        raise
    finally:
        os.umask(old)
    _rotate_backups(backups_dir)
    return total


def _backup_under_lock(processing, run_id):
    """Take the pre-adoption backup while holding the records-root writer lock.

    ``_backup_database`` opens the canonical ledger read-write so a crashed
    writer's WAL is recovered into the copy; that recovery belongs only to a
    writer holding the root lock. Apply re-acquires the lock in its child
    process after release, so holding it here is safe. A contended lock is a
    ``BackupFailure`` so the apply is not attempted without a backup.
    """
    from .run import RunError, root_lock
    try:
        with root_lock(processing):
            return backup_adoption_dbs(processing, run_id)
    except RunError as error:
        if error.args == ("root_locked",):
            raise BackupFailure("root_locked") from None
        raise
    except OSError as error:
        raise BackupFailure("root_lock_unavailable") from error


def _adoption_needs_backup(dry_report):
    """True unless the dry-run positively proves the apply will write nothing.

    A valid parsed dry-run report (has ``receipts``) with the gate explicitly
    closed, or with the gate open but zero pending / unfinalized / incomplete
    work, is positive proof that apply can write nothing, so the backup may be
    skipped. Anything else -- a timeout, an unparseable or refused child output,
    a missing report -- is indeterminate and must take the backup (fail closed).
    """
    if not (isinstance(dry_report, dict) and "receipts" in dry_report):
        return True
    gate = dry_report.get("gate")
    if not isinstance(gate, dict):
        return True
    if gate.get("open") is False:
        return False
    if gate.get("open") is not True:
        return True
    # Gate open: apply writes unless nothing is pending, incomplete or unfinalized.
    return bool(dry_report.get("pending_messages")
                or dry_report.get("unfinalized_runs")
                or dry_report.get("incomplete_messages"))


MARK_SEEN_SECONDS = 60


def mark_seen(args):
    """``(info items, mail_seen block or None)`` from marking saved inbox mail read. Never raises: the flag is a
    courtesy, not part of the run."""
    if not args.mark_seen_config:
        return [], None
    from . import mail_seen
    code, block, list_id = 1, None, os.urandom(4).hex()
    try:
        # End well before the stage alarm, so a slow mailbox cannot turn a good adoption into a timeout.
        budget = min(MARK_SEEN_SECONDS, int(signal.getitimer(signal.ITIMER_REAL)[0]) - 15)
        if budget >= 5:
            code, _ = run_child([sys.executable, "-B", "-m", "campaign_tool.records", "mail-seen", "mark", "--apply",
                                 "--after-backfill", "--project", str(args.project), "--config", args.mark_seen_config,
                                 "--run-id", args.run_id, "--list-id", list_id], budget)
    except Exception:  # noqa: BLE001 - includes the child's own StageTimeout; the next run tries again
        pass
    try:  # from the list this run named, so a command that failed or was killed half way is listed too
        block = mail_seen.run_summary(args.project, args.run_id, list_id)
        if block:
            run_report.check_mail_seen(block)
    except Exception:  # noqa: BLE001
        code, block = 1, None
    return needs(("MAIL_MARKED_READ", "info", len(block["flagged"]) if block else 0),
                 ("MAIL_SEEN_FAILED", "info", int(code != 0))), block


def stage_adoption(args):
    if not args.config:
        return result("skipped", {}, "ADOPTION_NOT_CONFIGURED",
                      needs_g=needs(("ADOPTION_NOT_CONFIGURED", "action", 1))), 0
    _, processing, _ = paths(args.project)
    # A read-only dry-run with the owner config tells us whether apply could
    # write anything. Only skip the backup on positive proof that apply can
    # write nothing (gate closed, or nothing pending / unfinalized); any
    # indeterminate dry-run takes the backup so a ledger write is never unbacked.
    backup_bytes, skipped = 0, None
    _, dry_report = adopt_mail(args, apply=False, config=True)
    if _adoption_needs_backup(dry_report):
        try:
            backup_bytes = _backup_under_lock(processing, args.run_id)
        except (BackupFailure, OSError, sqlite3.Error):
            return result("fail", {"failed": 1}, "ADOPT_BACKUP_FAILED"), 1
    else:
        skipped = "ADOPT_BACKUP_SKIPPED"
    code, report = adopt_mail(args, apply=True)
    skip_items = needs((skipped, "info", 1)) if skipped else []
    if report is None or report.get("status") == "refused" or "receipts" not in report:
        return result("fail", {"failed": 1}, "ADOPTION_REFUSED", needs_g=skip_items), 1
    conflicts, unaccepted, items = _adoption_needs(report)
    adopted = int(report.get("adopted_messages", 0)) + int(report.get("resumed_messages", 0))
    failures = sum((report.get("failures") or {}).values())
    counts = {"input": report["receipts"], "output": adopted,
              "skipped": report.get("already_adopted", 0) + report.get("coded_gap_messages", 0),
              "failed": conflicts + unaccepted + failures}
    new_data = {}
    if adopted:
        new_data["documents"] = adopted
    if backup_bytes:
        new_data["backup_bytes"] = backup_bytes
    seen_items, seen = mark_seen(args)
    items += skip_items + seen_items
    new_data = new_data or None
    if code == 3:
        return _gap_partition(result("fail", counts, "ADOPTION_BLOCKED", new_data=new_data, needs_g=items, mail_seen=seen),
                              report), 1
    if code != 0:
        return _gap_partition(result("fail", counts, "ADOPTION_FAILED", new_data=new_data, needs_g=items, mail_seen=seen),
                              report), 1
    status, error = ("warn", "ADOPTION_CODED_GAPS") if report.get("coded_gap_messages") else ("ok", None)
    return _gap_partition(result(status, counts, error, new_data=new_data, needs_g=items, mail_seen=seen), report), 0


# --- portal -----------------------------------------------------------------

def _resolve(mail, literal):
    if not isinstance(literal, str) or not literal or "\x00" in literal:
        return None
    path = Path(literal) if literal.startswith("/") else mail / literal
    path = Path(os.path.abspath(path))
    if os.path.commonpath((str(mail), str(path))) != str(mail):
        return None
    return path


def notice_bodies(raw):
    message = BytesParser(policy=email_policy.default).parsebytes(raw)
    parts = []
    for part in message.walk():
        if part.get_content_maintype() == "multipart" or part.get_filename():
            continue
        if part.get_content_type() in ("text/html", "text/plain"):
            try:
                parts.append(part.get_content())
            except (LookupError, ValueError):
                continue
    return "\n".join(text for text in parts if isinstance(text, str))


def iter_notices(mail):
    """Yield ``(notice, error)`` from each preserved message; ``notice`` is kept in memory only."""
    for receipt_path in sorted((mail / "receipts").glob("*.json")):
        try:
            receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
            original = receipt.get("original_eml") or {}
            path = _resolve(mail, original.get("path"))
            expected = original.get("sha256")
            if path is None or not isinstance(expected, str):
                yield None, "notice_source_unresolved"
                continue
            with path.open("rb") as stream:
                raw = stream.read(MAX_EML_BYTES + 1)
            if len(raw) > MAX_EML_BYTES or hashlib.sha256(raw).hexdigest() != expected:
                yield None, "notice_source_mismatch"
                continue
            body = notice_bodies(raw)
        except (OSError, ValueError, UnicodeError, AttributeError):
            yield None, "notice_source_unreadable"
            continue
        if len(body.encode("utf-8")) > MAX_NOTICE_BODY:
            yield None, "notice_oversize"
            continue
        yield {"body": body, "request_id": "mail:" + expected[:32], "source_sha256": expected}, None


def fetch_blocked(queue, items):
    """``(blocked, http_404)``: queue items the fetch step left ``blocked``, and how many of
    those ended on an HTTP 404 (last attempt's evidence). Read only; no URL is read."""
    blocked = http_404 = 0
    for item in items:
        if item.get("state") != "blocked":
            continue
        blocked += 1
        row = queue.db.execute("SELECT evidence_json FROM portal_attempts WHERE item=? "
                               "ORDER BY id DESC LIMIT 1", (item["id"],)).fetchone()
        try:
            evidence = json.loads(row[0]) if row else []
        except (TypeError, ValueError):
            evidence = []
        if isinstance(evidence, list) and any(isinstance(entry, dict) and entry.get("http_status") == 404
                                              for entry in evidence):
            http_404 += 1
    return blocked, http_404


def stage_portal(args):
    from .portal.engine import fetch_queue
    from .portal.intake import intake_notices
    from .portal.policy import PortalError, load_approval
    from .portal.store import Queue

    mail, _, portal = paths(args.project)
    notices, errors = [], 0
    for notice, error in iter_notices(mail):
        if error:
            errors += 1
        elif notice and "/documents/" in notice["body"]:
            notices.append(notice)
    if getattr(args,'portal_download',False) and errors:
        # Download mode must not mutate a queue after any source parse/binding error.
        return result('fail',{'input':len(notices),'failed':errors},'PORTAL_NOTICE_UNREADABLE'),1
    loader = lambda: load_approval(args.approval_file)  # read-only allowlist
    try:
        loader()
    except PortalError as error:
        # Fail closed: an allowlist the engine cannot load enrolls nothing. Never edited here.
        code = {"approval_expired": "PORTAL_ALLOWLIST_EXPIRED",
                "approval_invalid": "PORTAL_ALLOWLIST_INVALID"}.get(str(error), "PORTAL_ALLOWLIST_UNSAFE")
        return result("fail", {"input": len(notices), "skipped": len(notices), "failed": errors}, code,
                      needs_g=needs((code, "blocking", 1))), 1
    queue = None
    preserve_pending = 0
    try:
        queue = Queue(str(portal))
        totals = {"enrolled": 0, "refused": 0, "skipped": 0}
        for start in range(0, len(notices), 200):
            outcome = intake_notices(queue, notices=notices[start:start + 200], approval_loader=loader)
            for key in totals:
                totals[key] += outcome[key]
        dry = fetch_queue(queue, apply=False, approval_loader=loader)
        if getattr(args,'portal_download',False):
            # Separate explicit opt-in; the default remains the existing dry run.
            from .portal.download import from_stage
            downloaded = from_stage(queue,args)
            preserve_pending = downloaded.get('preserve_pending',0)
            dry = fetch_queue(queue, apply=False)
            dry['download'] = downloaded
        refused_hosts = queue.db.execute("SELECT COUNT(DISTINCT host) FROM portal_refusals").fetchone()[0]
        blocked, http_404 = fetch_blocked(queue, dry.get("items", []))
    except (PortalError, OSError, ValueError, sqlite3.Error):
        return result("fail", {"input": len(notices), "failed": 1}, "PORTAL_INTAKE_FAILED"), 1
    finally:
        if queue is not None:
            queue.close()
    pending = sum(1 for item in dry.get("items", []) if item.get("state") not in ("received", "blocked"))
    applying = getattr(args,'portal_download',False)
    delivery_pending = dry.get('ledger_pending',0) if applying else 0

    counts = {"input": totals["enrolled"] + totals["refused"] + totals["skipped"],
              "output": totals["enrolled"], "skipped": totals["skipped"] + totals["refused"],
              "failed": errors + blocked}
    items = needs(("PORTAL_HTTP_404", "action", http_404),
                  ("PORTAL_FETCH_BLOCKED", "action", blocked - http_404),
                  ("PORTAL_HOST_NOT_ALLOWLISTED", "action", refused_hosts),
                  ("PORTAL_NOTICE_UNREADABLE", "action", errors),
                  ("PORTAL_DOWNLOAD_PENDING" if applying else "PORTAL_FETCH_DRY_RUN_ONLY", "info", pending if applying else pending or totals["enrolled"]),
                  ("PORTAL_LEDGER_PENDING", "action", delivery_pending),
                  ("PORTAL_PRESERVE_PENDING", "action", preserve_pending))
    if applying:
        counts['output'] = dry.get('download',{}).get('ledger_delivered',0)
    if delivery_pending:
        return result('warn',counts,'PORTAL_LEDGER_PENDING',needs_g=items),0
    if blocked:
        # An approved document link that the separate fetch step could not get (blocked, e.g.
        # HTTP 404) is counted on every run until resolved; the run continues (warn).
        return result("warn", counts, "PORTAL_HTTP_404" if http_404 else "PORTAL_FETCH_BLOCKED",
                      needs_g=items), 0
    if preserve_pending:
        return result('warn',counts,'PORTAL_PRESERVE_PENDING',needs_g=items),0
    if totals["refused"] or errors:
        code = "PORTAL_HOST_REFUSED" if totals["refused"] else "PORTAL_NOTICE_UNREADABLE"
        return result("warn", counts, code, needs_g=items), 0
    return result("ok", counts, needs_g=items), 0


# --- extract / digest_gates / outputs ----------------------------------------

def stage_counts(db):
    rows = db.execute("SELECT stage, status, COUNT(*) FROM stage_state GROUP BY stage, status").fetchall()
    counts = {}
    for stage, status, n in rows:
        counts.setdefault(stage, {})[status] = n
    return counts


def _ocr_pipeline_kwargs(ocr):
    """The Pipeline OCR arguments ``native_extract.run`` uses, so a catalog pipeline has the same profile."""
    ocr = ocr or {}
    return {"ocr_tools": ocr.get("tools"), "ocr_tool_signature": ocr.get("tool_signature"),
            "ocr_vision": ocr.get("vision"), "ocr_page_timeout": ocr.get("page_timeout"),
            "ocr_vision_timeout": ocr.get("vision_timeout")}


def stage_extract(args):
    """Phase 1 native-text extraction; see ``native_extract`` for the per-document codes."""
    try:
        from . import native_extract as ne
        from .run import RunError
    except (ImportError, SyntaxError) as error:
        # An engine/runtime mismatch (a module or package the image lacks) is a coded failure.
        return result("fail", {"failed": 1}, "EXTRACT_IMPORT_FAILED", internal=internal_error(error)), 1

    _, processing, _ = paths(args.project)
    deadline = time.monotonic() + args.timeout - ne.DEADLINE_MARGIN
    policy = None
    if args.workbook_policy:
        # Operator stage plan only (never a record-chosen path). The loader admits the exact
        # pinned read-only component bytes; any other file fails the stage, with no fallback.
        from .workbook_policy import load_native_workbook_policy
        try:
            policy = load_native_workbook_policy(args.workbook_policy)
        except (ValueError, OSError):
            return result("fail", {"failed": 1}, "EXTRACT_WORKBOOK_POLICY_INVALID"), 1
    ocr = None
    if args.ocr:
        # Phase 2 (T6): operator stage plan only. Missing tools or a bad vision config fail the
        # stage visibly; nothing silently falls back to native-only.
        try:
            from .run import local_ocr_tools
            tools, signature = local_ocr_tools()
        except StageTimeout:
            raise  # the container alarm is not an unusable probe; main emits STAGE_CONTAINER_TIMEOUT
        except Exception as error:  # noqa: BLE001 - a probe that raises means the tools are unusable
            return result("fail", {"failed": 1}, "EXTRACT_OCR_UNAVAILABLE", internal=internal_error(error)), 1
        if tools is None:
            return result("fail", {"failed": 1}, "EXTRACT_OCR_UNAVAILABLE"), 1
        vision = None
        if args.ocr_vision_config:
            try:
                from .extract import vision as page_vision
                vision = page_vision.load_config(args.ocr_vision_config)
            except (ImportError, SyntaxError) as error:
                return result("fail", {"failed": 1}, "EXTRACT_IMPORT_FAILED", internal=internal_error(error)), 1
            except ValueError:
                return result("fail", {"failed": 1}, "EXTRACT_OCR_VISION_CONFIG_INVALID"), 1
        ocr = {"tools": tools, "tool_signature": signature, "vision": vision,
               # Operator-pinned per-child limits; the document budget never shortens them.
               "page_timeout": args.ocr_page_timeout or ne.DEFAULT_OCR_PAGE_TIMEOUT,
               "vision_timeout": (args.ocr_vision_timeout or ne.DEFAULT_OCR_VISION_TIMEOUT) if vision else None}
    elif args.ocr_vision_config:
        return result("fail", {"failed": 1}, "STAGE_CONFIG_INVALID"), 1
    try:
        document_timeout = ne.DEFAULT_DOCUMENT_TIMEOUT if args.document_timeout is None else args.document_timeout
        summary = ne.run(processing, run_id=args.run_id, deadline=deadline,
                         max_documents=args.max_documents, document_timeout=document_timeout,
                         native_workbook_policy=policy, ocr=ocr)
    except ne.RootNotInitialized:
        return result("fail", {"failed": 1}, "EXTRACT_ROOT_NOT_INITIALIZED"), 1
    except RunError as error:
        if error.args == ("root_locked",):
            # Another writer (adoption, a manual records run) holds the root: retry next run.
            return result("warn", {"skipped": 1}, "EXTRACT_ROOT_LOCKED",
                          needs_g=needs(("EXTRACT_ROOT_LOCKED", "info", 1))), 0
        return result("fail", {"failed": 1}, "EXTRACT_RUN_FAILED"), 1
    except ne.ManifestWriteError:
        return result("fail", {"failed": 1}, "EXTRACT_FAILURE_MANIFEST_UNWRITABLE"), 1
    except sqlite3.OperationalError as error:
        if ledger_locked(error):
            # An attended writer (holds release, an operator sqlite session) holds the ledger:
            # no outcome list is written for this run; the next slot retries.
            return busy("EXTRACT_LEDGER_BUSY")
        return result("fail", {"failed": 1}, "EXTRACT_LEDGER_UNREADABLE"), 1
    except (sqlite3.Error, ValueError, OSError):
        return result("fail", {"failed": 1}, "EXTRACT_LEDGER_UNREADABLE"), 1
    stage, code = extract_result(summary)
    if "refusals" in summary:
        stage["refusals"] = summary["refusals"]
    if getattr(args, "catalog_new_adoptions", False):
        # Owner decision 2026-11-30 (stage 8): opt-in, operator stage plan only. Catalog only the
        # in-scope documents this run's adoption added, bound to the report run id. Its counts go
        # to the private runs/catalog-new-<run>.json; the extract result line is never changed.
        from . import catalog_new
        try:
            catalog_new.run(processing, run_id=args.run_id, deadline=deadline, clock=time.monotonic,
                            max_documents=args.max_documents,
                            pipeline_kwargs={"native_workbook_policy": policy, **_ocr_pipeline_kwargs(ocr)})
        except StageTimeout:
            raise
        except Exception:  # noqa: BLE001 - catalog never changes the extraction outcome
            pass
    try:
        from .ocr_review import ChainBroken, pending, pages
    except (ImportError, SyntaxError) as error:
        return result('fail', {'failed': 1}, 'EXTRACT_IMPORT_FAILED', internal=internal_error(error)), 1
    try:
        with ledger_ro(processing) as db:
            count = len(pending(db, Path(args.project) / 'ocr-review-v1' / 'reviews.jsonl'))
            rows = pages(db)
            if "awaiting_ocr_images" in summary:
                stage['ocr'] = dict(pages_ocr=len(rows),
                    pages_conf_ge80=sum(r['confidence'] is not None and r['confidence'] >= 80 for r in rows),
                    pages_conf_lt80=sum(r['confidence'] is not None and r['confidence'] < 80 for r in rows),
                    pages_conf_unknown=sum(r['confidence'] is None for r in rows),
                    pages_reviewed=len(rows) - count, awaiting_ocr_images=summary['awaiting_ocr_images'])
        stage['review_required'] = count
    except ChainBroken:
        return result('fail', {'failed': 1}, 'OCR_REVIEW_CHAIN_BROKEN'), 1
    except (LedgerBusy, sqlite3.Error, OSError):
        pass  # Count unavailable; keep the extraction outcome unchanged.
    return stage, code


EXTRACT_NEEDS = (
    # outcome code, needs-G code, severity
    ("AWAITING_OCR", "AWAITING_OCR", "info"),
    ("PARSER_MISSING", "EXTRACT_NATIVE_PARSER_MISSING", "action"),
    ("CORRUPT_DOCUMENT", "EXTRACT_CORRUPT_DOCUMENT", "action"),
    ("EXTRACT_INCOMPLETE", "EXTRACT_INCOMPLETE", "action"),
    ("EXTRACT_TIMEOUT", "EXTRACT_TIMEOUT", "action"),
    ("EXTRACT_NOT_ACCEPTED", "EXTRACT_NOT_ACCEPTED", "action"),
    ("EXTRACT_ERROR", "EXTRACT_ERROR", "action"),
    ("WORKBOOK_POLICY_REQUIRED", "EXTRACT_WORKBOOK_POLICY_REQUIRED", "action"),
    ("DECODER_NEEDED", "EXTRACT_DECODER_NEEDED", "action"),
    ("PRESERVE_PENDING", "EXTRACT_PRESERVE_PENDING", "info"),
    ("DEFERRED_RUN_BUDGET", "EXTRACT_DEFERRED", "info"),
)
SYSTEMIC_MIN_ATTEMPTS = 3


def extract_result(summary):
    from . import native_extract as ne

    outcomes = summary["outcomes"]
    total = sum(outcomes.values())
    extracted = outcomes[ne.EXTRACTED]
    failed = sum(outcomes[code] for code in ne.FAILED)
    counts = {"input": total, "output": extracted, "failed": failed, "skipped": total - extracted - failed}
    items = needs(*((code, severity, outcomes[outcome]) for outcome, code, severity in EXTRACT_NEEDS))
    extra = {"needs_g": items,
             "outcomes": [{"code": code, "count": outcomes[code]} for code in ne.OUTCOMES if outcomes[code]],
             "new_data": {key: value for key, value in (("extracted_units", summary["new_units"]),
                                                       ("pages", summary["new_pages"])) if value} or None}
    attempted = summary["attempted"]
    if (attempted >= SYSTEMIC_MIN_ATTEMPTS and not extracted
            and summary["unexpected_failures"] == attempted):
        # Several documents tried, none extracted, every one refused or errored: the
        # extraction path itself is broken (not a property of one document).
        return result("fail", counts, "EXTRACT_ALL_ATTEMPTS_FAILED", **extra), 1
    if outcomes[ne.PARSER_MISSING]:
        return result("warn", counts, "EXTRACT_NATIVE_PARSER_MISSING", **extra), 0
    if failed:
        return result("warn", counts, "EXTRACT_DOCUMENT_FAILURES", **extra), 0
    if outcomes[ne.DECODER_NEEDED]:
        return result("warn", counts, "EXTRACT_DECODER_NEEDED", **extra), 0
    if outcomes[ne.WORKBOOK_HELD]:
        return result("warn", counts, "EXTRACT_WORKBOOK_POLICY_REQUIRED", **extra), 0
    if outcomes[ne.DEFERRED] or outcomes[ne.PRESERVE_PENDING]:
        return result("warn", counts, "EXTRACT_BACKLOG_DEFERRED", **extra), 0
    # Phase 1: documents awaiting OCR are an expected, counted deferral (info item).
    return result("ok", counts, **extra), 0


def _gate_completions(db, run_id):
    """Count current slots backed by a production transition from THIS invocation.

    Older stores predate the controller. Their inventory remains readable,
    but without immutable transition and authority rows it earns no proof.
    """
    if not isinstance(run_id, str) or not re.fullmatch(r"run_[0-9]{8}T[0-9]{6}Z_[0-9a-f]{8}", run_id):
        return 0
    if db.execute("SELECT count(*) FROM sqlite_master WHERE type='table' AND name IN "
                  "('stage_transitions','stage_validation_authority')").fetchone()[0] != 2:
        return 0
    return db.execute("""
        SELECT count(*) FROM stage_state s
        JOIN stage_transitions t ON t.receipt_sha256=s.receipt_sha256 AND t.stage=s.stage
          AND t.subject_sha256=s.original_sha256 AND t.run_id=s.run_id AND t.status=s.status
        JOIN stage_events e ON e.sequence=t.event_sequence AND e.receipt_sha256=t.receipt_sha256
          AND e.original_sha256=t.subject_sha256 AND e.stage=t.stage AND e.status=t.status AND e.run_id=t.run_id
        JOIN receipts r ON r.sha256=t.receipt_sha256 AND r.subject_sha256=t.subject_sha256 AND r.stage=t.stage
        JOIN stage_validation_authority a ON a.receipt_sha256=t.receipt_sha256 AND a.run_id=t.run_id
          AND a.validator_id=t.validator_id AND a.test_only=0
        WHERE s.run_id=? AND s.status='done' AND s.stage IN (?,?,?,?,?)
        """, (run_id, *GATED)).fetchone()[0]


def stage_digest_gates(args):
    _, processing, _ = paths(args.project)
    try:
        with ledger_ro(processing) as db:
            counts = stage_counts(db)
            # A G-signed packet proposal (packet_staging) is not a gate output; it never asks the owner again here.
            proposals = db.execute("SELECT COUNT(*) FROM proposals WHERE substr(id,1,9)!='prop_pkt_'").fetchone()[0]
            completed = 0 if proposals else _gate_completions(db, getattr(args, 'run_id', None))
    except LedgerBusy:
        return busy("GATES_LEDGER_BUSY")
    except sqlite3.Error:
        return result("fail", {"failed": 1}, "GATES_LEDGER_UNREADABLE"), 1
    pending = sum(counts.get(stage, {}).get("pending", 0) for stage in GATED)
    blocked = sum(counts.get(stage, {}).get("blocked", 0) for stage in GATED)
    done = sum(counts.get(stage, {}).get("done", 0) for stage in GATED)
    out = {"input": pending + blocked + done, "output": done, "failed": blocked, "skipped": pending}
    # Every proposal past privacy needs the owner: review-required, never accepted here.
    items = needs(("GATE_BLOCKED", "action", blocked))
    if proposals or blocked:
        return result("warn", out, "GATE_REVIEW_REQUIRED", review_required=proposals, needs_g=items), 0
    line = result("ok", out, needs_g=items)
    if 0 < completed <= done:
        line['gate_event_run'] = args.run_id
        line['outcomes'] = [{'code': 'GATE_COMPLETED_THIS_RUN', 'count': completed}]
        if out['input'] > completed:
            line['outcomes'].append({'code': 'GATE_OTHER', 'count': out['input'] - completed})
    return line, 0


CAMPAIGN_ROOT_POINTER = ".campaign-root"


def next_steps_campaign_root(args):
    """The campaign root for next steps: --campaign-root, else a one-line pointer file in the project."""
    if getattr(args, "campaign_root", None):
        return args.campaign_root
    try:
        with open(os.path.join(args.project, CAMPAIGN_ROOT_POINTER), encoding="utf-8") as handle:
            text = handle.readline(4096).strip()
    except OSError:
        return None
    return text if os.path.isabs(text) else None


def stage_outputs(args):
    # Per-run outcome files share run-outputs/<run>/: agency fact sheets,
    # policy comparison and request register each own (and verify) only their
    # own file pair there. F-043 in-process digest seam: F-046 owns
    # plan/CLI/handoff composition. Validate all enabled digest inputs/roots
    # BEFORE snapshot reads or any output write.
    prepared_digest = None
    digest_context = getattr(args, "digest_context", None)
    if digest_context is not None:
        from .understanding import digest as usage_digest
        try:
            usage_digest.need(type(digest_context) is dict, "digest_context_shape")
            if usage_digest.enabled(digest_context.get("plan")):
                usage_digest.need(digest_context.get("run_id") == args.run_id,
                                  "digest_run_mismatch")
                usage_digest.need(str(digest_context.get("admitted_root")) == str(args.project),
                                  "digest_project_root_mismatch")
                output = usage_digest.validate_roots(digest_context.get("admitted_root"),
                                                    digest_context.get("output_root"))
                usage_digest.need(output.name not in {"run-outputs", "processing-v1",
                                                      "portal-queue-v1", "mail"},
                                  "digest_reserved_project_entry")
                # Existing snapshot IO also stays inside the synthetic project.
                for relative in ("processing-v1/ledger.sqlite", "portal-queue-v1/portal.sqlite",
                                 "run-outputs", f"run-outputs/{args.run_id}.json",
                                 f"run-outputs/.{args.run_id}.json.tmp"):
                    usage_digest._root(str(Path(args.project) / relative))
            prepared_digest = usage_digest.prepare_digest(**digest_context)
        except (usage_digest.DigestRefused, TypeError, ValueError):
            return result("fail", {"failed": 1}, "OUTPUTS_DIGEST_REFUSED"), 1
    mail, processing, portal = paths(args.project)
    try:
        with ledger_ro(processing) as db:
            snapshot = {"snapshot_version": 1, "run_id": args.run_id,
                        "stage_state": stage_counts(db),
                        "mail_messages": db.execute("SELECT COUNT(*) FROM mail_messages").fetchone()[0],
                        "originals": db.execute("SELECT COUNT(*) FROM originals").fetchone()[0]}
        with snapshot_ro(portal / "portal.sqlite") as pdb:
            snapshot["portal_items"] = pdb.execute("SELECT COUNT(*) FROM portal_items").fetchone()[0]
            tables = {row[0] for row in pdb.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            snapshot["portal_refusals"] = (pdb.execute("SELECT COUNT(*) FROM portal_refusals").fetchone()[0]
                                           if "portal_refusals" in tables else 0)
    except LedgerBusy:
        return busy("OUTPUTS_LEDGER_BUSY")
    except sqlite3.Error:
        return result("fail", {"failed": 1}, "OUTPUTS_LEDGER_UNREADABLE"), 1
    directory = Path(args.project) / "run-outputs"
    old = os.umask(0o077)
    try:
        directory.mkdir(mode=0o700, exist_ok=True)
        name = "".join(ch for ch in args.run_id if ch.isalnum() or ch in "-_.") or "run"
        target = directory / f"{name}.json"
        temporary = directory / f".{name}.json.tmp"
        # Fact sheets first: a refused or failed sheet keeps the prior snapshot.
        from .outcomes.factsheets import write_run_factsheets
        write_run_factsheets(processing, directory / name, args.run_id)
        temporary.write_text(json.dumps(snapshot, sort_keys=True) + "\n", encoding="utf-8")
        os.replace(temporary, target)
        from .outcomes.comparison import write_run_comparison
        write_run_comparison(args.project, args.run_id)
        from .outcomes.received_items import write_run_received_items
        write_run_received_items(args.project, args.run_id)
        from .outcomes.release_links import write_run_release_links
        write_run_release_links(args.project, args.run_id)
    except OSError:
        return result("fail", {"input": 1, "failed": 1}, "OUTPUTS_WRITE_FAILED"), 1
    finally:
        os.umask(old)
    warnings = []  # Ordered fixed codes of every failed sub-step, the first included.
    draft_counts = dict.fromkeys(DRAFT_QUEUE_PRODUCERS)  # Newly queued drafts per producer; None = unknown, never 0.
    # Cited reply drafts for this run's received items go to the private review queue; nothing is sent.
    try:
        from .approval_queue import queue_received_items
        draft_counts["received_items"] = known_count(queue_received_items(
            args.project, args.run_id, directory / name / "outcomes" / "received-items.json"), "created")
    except StageTimeout:
        raise
    except Exception as error:  # noqa: BLE001 - content-free additive warning; never expose private exception text
        from .approval_queue import ApprovalQueueError
        unwritable = isinstance(error, ApprovalQueueError) and error.code == "queue_unwritable"
        warnings.append("OUTPUTS_APPROVAL_QUEUE_UNWRITABLE" if unwritable else "OUTPUTS_APPROVAL_QUEUE_UNAVAILABLE")
    # Untied received messages become 'tie to a request' decisions (DFGL-04): own try, own code; earlier outputs stay.
    try:
        from .outcomes.unmatched import write_run_unmatched
        draft_counts["message_links"] = known_count(
            {"created": write_run_unmatched(args.project, args.run_id, include_created=True)[1]}, "created")
    except StageTimeout:
        raise
    except Exception:  # noqa: BLE001 - content-free additive warning; never expose private exception text
        warnings.append("OUTPUTS_UNMATCHED_UNAVAILABLE")
    # Shadow-only model advice (REC-H2O-1): off unless the campaign enables it; never changes another output.
    try:
        from .model_advice import write_run_model_advice
        write_run_model_advice(args.project, args.run_id)
    except StageTimeout:
        raise
    except Exception:  # noqa: BLE001 - content-free additive warning; never expose private exception text
        warnings.append("OUTPUTS_MODEL_ADVICE_UNAVAILABLE")
    # The additive register must never suppress the counts snapshot or the digest.
    try:
        from .outcomes.register import write_for_run
        write_for_run(args.project, args.run_id)
    except StageTimeout:
        raise  # Preserve the run's hard deadline, not a recoverable register warning.
    except Exception:  # noqa: BLE001 - isolate register errors; never expose private exception text
        warnings.append("OUTPUTS_REGISTER_UNAVAILABLE")
        register_ok = False
    else:
        register_ok = True
    # No-response follow-up drafts (REC-AUTO-7): need this run's register; own try, own codes; nothing is sent.
    held_for_answer = 0
    if register_ok:
        try:
            from .followup_clock import queue_followups
            queued = queue_followups(args.project, args.run_id)
            held_for_answer = int(queued.get("skipped_answer_unrecorded", 0))
            if queued.get("settings_invalid"):
                warnings.append("OUTPUTS_FOLLOWUP_SETTINGS_INVALID")
            elif not queued.get("register_missing"):
                draft_counts["followup_clock"] = known_count(queued, "created")
        except StageTimeout:
            raise
        except Exception:  # noqa: BLE001 - content-free additive warning; never expose private exception text
            warnings.append("OUTPUTS_FOLLOWUP_CLOCK_UNAVAILABLE")
    # Private gap/misuse proposals (REC-AUTO-9): own try, own code; never suppresses earlier outputs.
    try:
        from .outcomes.gap_proposals import write_run_gap_proposals
        write_run_gap_proposals(args.project, args.run_id)
    except StageTimeout:
        raise
    except Exception:  # noqa: BLE001 - isolate proposal errors; never expose private exception text
        warnings.append("OUTPUTS_GAP_PROPOSALS_UNAVAILABLE")
    # Recommended next steps (REC-AUTO-11): queue the social, site and probe drafts from this run's proposals so the
    # Next Steps page fills without a manual command. Needs the campaign root; nothing is sent or published.
    try:
        campaign_root = next_steps_campaign_root(args)
        if campaign_root:
            from .next_steps import queue_run_next_steps
            queued = queue_run_next_steps(args.project, args.run_id, campaign_root=campaign_root)
            if queued.get("skipped") in ("content_invalid", "proposals_invalid", "proposals_stale"):
                warnings.append("OUTPUTS_NEXT_STEPS_UNAVAILABLE")
            if not queued.get("skipped"):
                draft_counts["next_steps"] = known_count(queued, "queued")
    except StageTimeout:
        raise
    except Exception:  # noqa: BLE001 - isolate next-step errors; never expose private exception text
        warnings.append("OUTPUTS_NEXT_STEPS_UNAVAILABLE")
    # Additive per-record text state (DOC-2): its own code; never suppresses the snapshot, register or digest.
    try:
        from .outcomes.textstate import write_run_textstate
        write_run_textstate(args.project, args.run_id)
    except StageTimeout:
        raise
    except Exception:  # noqa: BLE001 - isolate text-state errors; never expose private exception text
        warnings.append("OUTPUTS_TEXTSTATE_UNAVAILABLE")
    # Per-asked-item response ratings need the register and the received items written above.
    try:
        from .outcomes.response_items import write_run_response_items
        write_run_response_items(args.project, args.run_id)
    except StageTimeout:
        raise
    except Exception:  # noqa: BLE001 - isolate rating errors; never expose private exception text
        warnings.append("OUTPUTS_RESPONSE_ITEMS_UNAVAILABLE")
    try:  # Per-run request timeline (REC-TL-1): own code; reads the files written above.
        from .outcomes.timeline import write_run_timeline
        write_run_timeline(args.project, args.run_id)
    except StageTimeout:
        raise
    except Exception:  # noqa: BLE001 - isolate timeline errors; never expose private exception text
        warnings.append("OUTPUTS_TIMELINE_UNAVAILABLE")
    try:  # Engine-owned follow-up drafts (FLK-REC-1): needs received-item drafts, response items and timeline above.
        from .followup_engine import run as run_followup_engine
        # The engine keeps its own autonomy/identity gates.
        draft_counts["followup_engine"] = known_count(
            run_followup_engine(args.project, args.run_id, apply=True), "queued")
    except StageTimeout:
        raise
    except Exception:  # noqa: BLE001 - content-free additive warning; never expose private exception text
        warnings.append("OUTPUTS_FOLLOWUP_ENGINE_UNAVAILABLE")
    try:  # Analysis-ready manifest (DFGL-05): last, own code; reads the files written above; starts nothing.
        from .outcomes.analysis_ready import write_run_analysis_ready
        write_run_analysis_ready(args.project, args.run_id)
    except StageTimeout:
        raise
    except Exception:  # noqa: BLE001 - isolate manifest errors; never expose private exception text
        warnings.append("OUTPUTS_ANALYSIS_READY_UNAVAILABLE")
    produced = 1
    # Every failed sub-step is one operator-action item (codes only); error_code stays the first warning.
    items = needs(*((code, "action", 1) for code in dict.fromkeys(warnings)))
    if prepared_digest is not None:
        try:
            digest_outcome = usage_digest.commit_digest(prepared_digest)
        except (OSError, usage_digest.DigestRefused):
            return result("fail", {"input": 1, "output": 1, "failed": 1},
                          "OUTPUTS_DIGEST_WRITE_FAILED", needs_g=items, draft_queue_counts=draft_counts), 1
        produced = 3
        if digest_outcome["status"] == "unresolved":
            items = items + needs(("OUTPUTS_DIGEST_UNRESOLVED", "action", 1))
            warnings = ["OUTPUTS_DIGEST_UNRESOLVED"]  # Overrides only the primary code, not the item list.
    if warnings:
        return result("warn", {"input": 1, "output": produced, "skipped": held_for_answer}, warnings[0], needs_g=items,
                      draft_queue_counts=draft_counts), 0
    return result("ok", {"input": 1, "output": produced, "skipped": held_for_answer},
                  draft_queue_counts=draft_counts), 0


HANDLERS = {"sync": stage_sync, "delta": stage_delta, "adoption": stage_adoption,
            "portal": stage_portal, "extract": stage_extract,
            "digest_gates": stage_digest_gates, "outputs": stage_outputs}


def arrival_run():
    """True only for an arrival-triggered run (the orchestrator exports its validated trigger)."""
    return os.environ.get("RECORDS_RUN_TRIGGER") == "arrival"


def arrival_baseline(args):
    """REC-AUTO-6: first thing in sync, before any intake: remember which originals already exist."""
    if not arrival_run():
        return
    from . import arrival_summary
    try:
        arrival_summary.capture_baseline(args.project, args.run_id)
    except StageTimeout:
        raise
    except Exception:  # noqa: BLE001 - the run goes on; counts then read as unavailable
        pass


def arrival_projection(args, line):
    """REC-AUTO-6: attach the metadata-only arrival summary to a finished outputs result."""
    if not arrival_run() or line.get("status") not in ("ok", "warn"):
        return line
    from . import arrival_summary
    try:
        line["arrival_summary"] = arrival_summary.summarize(args.project, args.run_id)
    except StageTimeout:
        raise
    except Exception:  # noqa: BLE001 - a summary failure never changes the stage outcome
        pass
    return line


def parser():
    p = argparse.ArgumentParser(prog="run_stages", description="Records run stage adapter (one JSON result line).")
    p.add_argument("stage", choices=STAGES)
    p.add_argument("--project", required=True, help="records project directory")
    p.add_argument("--timeout", type=int, default=600, help="container-side stage deadline (seconds)")
    p.add_argument("--run-id", default="run")
    p.add_argument("--sync-script", help="sync: existing mail sync script to run first (live only)")
    p.add_argument("--config", help="adoption: owner-only mail-history-adoption-v1 config")
    p.add_argument("--mark-seen-config",
                   help="adoption: owner-only IMAP config; marks saved inbox mail read (operator stage plan only)")
    p.add_argument("--approval-file", help="portal: root-owned allowlist (read only)")
    p.add_argument('--portal-download',action='store_true',help='portal: explicit byte retrieval, no stage promotions')
    p.add_argument('--portal-egress-file',help='portal: independent root-owned egress policy, read only')
    p.add_argument('--portal-max-bytes',type=int,default=25*1024*1024)
    p.add_argument('--portal-total-bytes',type=int,default=256*1024*1024)
    p.add_argument('--portal-max-items',type=int,default=60)
    p.add_argument('--portal-request-timeout',type=float,default=25)
    p.add_argument("--max-documents", type=int, default=200,
                   help="extract: documents attempted per run; the rest are counted as deferred")
    p.add_argument("--document-timeout", type=int, default=None,
                   help="extract: per-document wall-clock budget in seconds (10..1400, at most "
                        "--timeout minus the 15 s deadline margin; default 120, clamped to the stage time left)")
    p.add_argument("--workbook-policy",
                   help="extract: pinned native workbook policy component (operator stage plan only)")
    p.add_argument("--ocr", action="store_true",
                   help="extract: Phase 2 per-page Tesseract OCR for image-only PDF pages (operator stage plan only)")
    p.add_argument("--ocr-vision-config",
                   help="extract: with --ocr, owner-only local-vision-config-v1 for empty/low-confidence pages")
    p.add_argument("--ocr-page-timeout", type=int, default=None,
                   help="extract: with --ocr, timeout of each pdftoppm and tesseract child (10..600, default 180)")
    p.add_argument("--ocr-vision-timeout", type=int, default=None,
                   help="extract: with --ocr-vision-config, timeout of each vision child (10..600, default 300)")
    p.add_argument("--campaign-root", help="outputs: campaign root; queues next-step drafts (nothing is sent)")
    p.add_argument("--catalog-new-adoptions", action="store_true",
                   help="extract: also catalog the in-scope documents this run's adoption added, bound to "
                        "--run-id (operator stage plan only; default off; see catalog_new)")
    p.add_argument("--require-sandbox", action="store_true",
                   help="refuse unless PROJECT holds the .t12-sandbox-v1 marker (TEST plans)")
    return p


def sandbox_refusal(project):
    """Error code when PROJECT lacks a safe owner-only sandbox marker, else None."""
    try:
        info = os.lstat(os.path.join(project, SANDBOX_MARKER))
    except OSError:
        return "SANDBOX_MARKER_MISSING"
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
            or info.st_mode & 0o077):
        return "SANDBOX_MARKER_UNSAFE"
    return None


def config_invalid(args):
    """True when the limits are out of bounds or contradict each other (STAGE_CONFIG_INVALID)."""
    from . import native_extract as ne

    if args.portal_download:
        if args.stage != 'portal' or not args.portal_egress_file or args.timeout <= 5:
            return True
        from .portal.engine import Limits
        try:
            Limits(max_bytes=args.portal_max_bytes,max_total_bytes=args.portal_total_bytes,
                   max_items=args.portal_max_items,timeout=args.portal_request_timeout,
                   run_timeout=min(args.timeout-5,1200))
        except (ValueError,TypeError):
            return True

    if not 1 <= args.timeout <= 2700 or not 1 <= args.max_documents <= 5000:
        return True
    if args.catalog_new_adoptions and args.stage != "extract":
        return True
    if args.mark_seen_config and args.stage != "adoption":
        return True
    if args.document_timeout is not None and (
            not 10 <= args.document_timeout <= ne.MAX_DOCUMENT_TIMEOUT
            # an operator-pinned budget the stage deadline can never honour; unpinned, the
            # default budget is clamped to the stage time left by native_extract.run
            or args.document_timeout > args.timeout - ne.DEADLINE_MARGIN):
        return True
    if args.ocr_page_timeout is not None and (not args.ocr or not 10 <= args.ocr_page_timeout <= 600):
        return True
    return args.ocr_vision_timeout is not None and (
        not args.ocr_vision_config or not 10 <= args.ocr_vision_timeout <= 600)


def main(argv=None):
    os.umask(0o077)
    args = parser().parse_args(argv)
    # Worker-side writer lease (WP-19-1 slice 4, wired by DF-1618): opt-in via RECORDS_WRITER_LEASE, forwarded by the
    # orchestrator. Taken SHARED before any stage work and held until this process exits, so a backup window
    # (exclusive) is refused while this stage runs, and this stage is refused while a window is open.
    from .writer_lease import EXIT_HELD, EXIT_INVALID, HELD, LeaseError, worker_admission
    try:
        lease = worker_admission()  # noqa: F841 - the open descriptor IS the lease
    except LeaseError as error:
        print(json.dumps(result("fail", {"failed": 1}, error.code)))
        return EXIT_HELD if error.code == HELD else EXIT_INVALID
    if config_invalid(args):
        print(json.dumps(result("fail", {"failed": 1}, "STAGE_CONFIG_INVALID")))
        return 1
    if args.stage == "portal" and not args.approval_file:
        print(json.dumps(result("fail", {"failed": 1}, "PORTAL_ALLOWLIST_MISSING")))
        return 1
    args.project = os.path.abspath(args.project)
    sandbox_code = sandbox_refusal(args.project) if args.require_sandbox else None
    if sandbox_code:
        print(json.dumps(result("fail", {"failed": 1}, sandbox_code), sort_keys=True))
        return 1
    # Children get the remaining budget minus a small margin; the alarm is the hard stop.
    args.child_timeout = max(1, args.timeout - 5)

    def on_alarm(signum, frame):
        raise StageTimeout()

    signal.signal(signal.SIGALRM, on_alarm)
    signal.alarm(args.timeout)
    try:
        if args.stage == "sync":
            arrival_baseline(args)
        line, code = HANDLERS[args.stage](args)
        if args.stage == "outputs":
            line = arrival_projection(args, line)
    except StageTimeout:
        line, code = result("fail", {"failed": 1}, "STAGE_CONTAINER_TIMEOUT"), 1
    except Exception as error:  # noqa: BLE001 - class and function only, never exception text
        line, code = result("fail", {"failed": 1}, "STAGE_INTERNAL_ERROR", internal=internal_error(error)), 1
    finally:
        signal.alarm(0)
    print(json.dumps(line, sort_keys=True))
    return code


if __name__ == "__main__":
    sys.exit(main())
