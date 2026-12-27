"""Silent-stop watch for the records pipeline: one content-free "Run health" line.

``records.schedule`` knows the configured run calendar (weekdays twice a day by
default). This module adds what it cannot
see: mail that arrived but no run consumed, a mail poll that stopped, repeated
failed runs, a failed notify, a run report that went stale, an outputs stage that keeps repeating one failure code and
(when their roots
are given) an analysis lane that stopped ticking or a console export left behind
the newest run. ``assess`` only
reads existing state files. Recording only writes one small alert
file per open problem under ``<runtime>/<target>/alerts``. Nothing here runs,
retries, restarts, notifies, clears a hold or writes the ledger, and no timer is
installed by this module. Reports and the status line carry fixed codes and
counts only: never a path, id, address or record text.
"""
import argparse
import fcntl
import json
import os
import re
import stat
import sys
import tempfile
from contextlib import ExitStack, contextmanager, nullcontext
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from . import arrival, run_report, schedule, schedule_snapshot

SCHEMA = "records-health-v1"
ALERT_SCHEMA = "records-health-alert-v1"
# Written last by a --record-alerts run (after its alarms and status line): proof that this process finished and which
# exit code it returned, so a reader can tell "found a warning" (exit 1) from a crash (also exit 1). AGE-3184.
# One entry per finished run, keyed by its process id, newest last: a by-hand check adds its own entry and never
# replaces the service run's (RETURN c378428f). Only the newest RUN_MARK_KEEP entries are kept.
RUN_MARK, RUN_MARK_SCHEMA, RUN_MARK_KEEP = "health-last-run.json", "records-health-runs-v2", 32
LIMITS = {"arrival_max_minutes": 30, "mail_poll_warn_hours": 6, "mail_poll_stop_hours": 24, "run_max_hours": 26,
          "failure_streak": 3, "report_window": 20, "analysis_max_minutes": 60, "export_grace_minutes": 15,
          "disk_warn_gib": 100, "disk_stop_gib": 30, "outputs_streak": 3}
GIB = 1024 ** 3
RELEASE_LINKS_SCHEMA = "records-release-links-v1"  # outcomes/release_links.py: schema, 16 MiB file and 20,000-link bounds
RELEASE_LINKS_MAX_BYTES = 16 * 1024 * 1024
RELEASE_LINKS_MAX = 20000
RELEASE_WARN_DAYS, RELEASE_EXPIRED_DAYS = 7, 30
RUN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
EXPIRY_STATES = frozenset({"stated", "none_stated", "ambiguous", "unresolved"})
RETRIEVAL_STATES = frozenset({"retrieved", "pending", "refused", "not_in_portal", "unknown"})
DISK_GIB_RANGE = (1, 10000)
OUTPUTS_STREAK_RANGE = (2, 10)
REPORT_NAME_RE = re.compile(r"^run_[0-9TZ]{16}_[0-9a-f]{8}\.json$")
OUTPUTS_CODE_RE = re.compile(r"^OUTPUTS_[A-Z0-9_]{1,57}$")  # report codes are 3..64 characters, uppercase, digits, _
DISK_RANK = {"ok": 0, "unknown": 1, "warn": 2, "stop": 3}
# An optional check whose root was not given reports unknown but never moves the overall state or the line.
NOT_CONFIGURED = frozenset({"analysis_not_configured", "console_export_not_configured"})
# analysis_bridge.FINAL: any other logged sync outcome (PROFILE_MISSING, TEXT_CONFLICT, CONFIG_INVALID) leaves the pair pending.
SYNC_FINAL = frozenset({"SYNCED", "UNCHANGED", "NO_AGENCIES", "ANALYSIS_READY_MISSING"})
# Receive outcomes that refused an export; "ERROR LOCKED" is a busy review lock, retried next tick, and never alarms.
ANALYSIS_ERRORS = frozenset({"EXPORT_INVALID", "EXPORT_CONFLICT"})
EXIT = {"ok": 0, "warn": 1, "unknown": 2, "stop": 3}
TARGET_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
ALERT_RE = re.compile(r"^health-([a-z_]+)-([a-z_]+)\.json$")
MAX_JSON_BYTES = 1024 * 1024
LINE_MAX = 199
WORD = {"ok": "ok", "warn": "WARNING", "unknown": "UNKNOWN", "stop": "STOPPED"}
SCHEDULE_STATE = {"ok": "ok", "late": "ok", "degraded": "warn", "missed": "stop", "failed": "stop",
                  "stalled": "stop", "gaps": "warn", "held": "stop", "never": "unknown"}
PORTAL_DOCUMENT_GAPS = ("PORTAL_FETCH_BLOCKED", "PORTAL_HTTP_404")
# Written by the operator in the target folder (docs/RECORDS-RUNTIME.md). Health only reads it.
ACCEPTED_GAPS_NAME = "accepted-gaps.json"
ACCEPTED_GAPS_SCHEMA = "records-accepted-gaps-v1"
# The only needs_g items an operator may accept: named gaps of single messages and documents.
ACCEPTABLE_GAPS = frozenset({
    ("adoption", "ADOPTION_CODED_GAPS"), ("delta", "ADOPTION_CODED_GAPS"), ("extract", "EXTRACT_PRESERVE_PENDING"),
    *(("portal", code) for code in PORTAL_DOCUMENT_GAPS),
    *(("extract", "EXTRACT_" + code)
      for code in ("CORRUPT_DOCUMENT", "NOT_ACCEPTED", "ERROR", "INCOMPLETE", "TIMEOUT", "DECODER_NEEDED"))})
# Skipped or waiting, not failed: these cover no failure.
NOT_FAILURES = ("EXTRACT_DECODER_NEEDED", "EXTRACT_PRESERVE_PENDING")
# A backlog that moves: accepted only at exactly its count, so a smaller one cannot make room for new documents.
EXACT_COUNTS = ("EXTRACT_PRESERVE_PENDING",)
# Info items that record finished work. Every other item, info or not, is a gap: unlisted, it keeps the warning.
DONE_NOTES = frozenset({("adoption", "ADOPT_BACKUP_SKIPPED"), ("adoption", "MAIL_MARKED_READ")})


class HealthError(Exception):
    """Carries a fixed code only."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


def _target_dir(runtime_dir, target):
    if not isinstance(target, str) or not TARGET_RE.match(target) or target in (".", ".."):
        raise HealthError("target_invalid")
    root = Path(runtime_dir)
    if not root.is_absolute():
        raise HealthError("runtime_invalid")
    return root / target


def _read_json(path):
    """Parsed JSON object, ``None`` when the file is absent; ValueError when unreadable."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except FileNotFoundError:
        return None
    except OSError:
        raise ValueError("unreadable") from None
    with os.fdopen(fd, "rb") as handle:
        raw = handle.read(MAX_JSON_BYTES + 1)
    if len(raw) > MAX_JSON_BYTES:
        raise ValueError("too large")
    data = json.loads(raw.decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError("not an object")
    return data


def _finished(report):
    return datetime.strptime(report["finished_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


def _future(report, now):
    """True when an already schema-valid report finished strictly after the aware assessment clock."""
    return _finished(report) > now.astimezone(timezone.utc)


def _check(name, state, reason, since=None, **extra):
    item = {"check": name, "state": state, "reason_code": reason, "since": since.isoformat() if since else None}
    item.update(extra)
    return item


def _ago(delta):
    minutes = max(0, int(delta.total_seconds() // 60))
    if minutes < 120:
        return f"{minutes} min"
    return f"{minutes // 60}h" if minutes < 48 * 60 else f"{minutes // 1440}d"


# ----- checks ---------------------------------------------------------------------------------

def _arrival_backlog(runtime_dir, now, limits):
    try:
        stamps = arrival.pending(runtime_dir)
        seen = [arrival.parse_seen_at(item["seen_at"]) for item in stamps]
    except (arrival.ArrivalError, ValueError, OSError):
        return _check("arrival_backlog", "unknown", "arrival_unreadable"), 0, None
    if not seen:
        return _check("arrival_backlog", "ok", "none_waiting"), 0, None
    oldest = min(seen)
    age = now - oldest
    stale = age > timedelta(minutes=limits["arrival_max_minutes"])
    state, reason = ("stop", "arrival_not_consumed") if stale else ("ok", "waiting_within_limit")
    return _check("arrival_backlog", state, reason, oldest), len(seen), age


def _mail_poll(mail_store, now, limits):
    if mail_store is None:
        return _check("mail_poll", "unknown", "mail_poll_not_configured")
    try:
        state = _read_json(Path(mail_store) / "mail-poll" / "state.json")
        if state is None:
            return _check("mail_poll", "unknown", "mail_poll_never")
        updated = datetime.fromisoformat(str(state["updated_at"]).replace("Z", "+00:00"))
        if updated.tzinfo is None:
            updated = updated.replace(tzinfo=timezone.utc)
    except (ValueError, KeyError, OSError):
        return _check("mail_poll", "unknown", "mail_poll_unreadable")
    return _poll_age(updated, now, limits)


def _poll_age(updated, now, limits):
    age = now - updated
    if age > timedelta(hours=limits["mail_poll_stop_hours"]):
        return _check("mail_poll", "stop", "mail_poll_stale", updated)
    if age > timedelta(hours=limits["mail_poll_warn_hours"]):
        return _check("mail_poll", "warn", "mail_poll_stale", updated)
    return _check("mail_poll", "ok", "mail_poll_recent", updated)


def _daily_poll(runtime_dir, now):
    """Read only the time written by mail_arrival.write_state. Use the daily health unit's limits."""
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC
    try:
        with ExitStack() as stack:
            root = os.open(runtime_dir, flags | os.O_DIRECTORY)
            stack.callback(os.close, root)
            try:
                folder = os.open("mail-poll", flags | os.O_DIRECTORY, dir_fd=root)
            except FileNotFoundError:
                return _check("mail_poll", "unknown", "mail_poll_not_configured")
            stack.callback(os.close, folder)
            for directory in (root, folder):
                info = os.fstat(directory)
                if info.st_uid != os.getuid() or info.st_mode & 0o077:
                    raise ValueError
            try:
                fd = os.open("state.json", flags | os.O_NONBLOCK, dir_fd=folder)
            except FileNotFoundError:
                return _check("mail_poll", "unknown", "mail_poll_never")
            stack.callback(os.close, fd)
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 512
                    or info.st_uid != os.getuid() or info.st_mode & 0o077):
                raise ValueError
            raw = os.read(fd, 513)
            if len(raw) != info.st_size:
                raise ValueError
            # Require exactly one property, including in the presence of duplicate JSON keys.
            pairs = json.loads(raw, object_pairs_hook=tuple)
            if not isinstance(pairs, tuple) or len(pairs) != 1 or pairs[0][0] != "updated_at":
                raise ValueError
            updated = datetime.fromisoformat(pairs[0][1])
            if updated.utcoffset() != timedelta(0) or updated > now:
                raise ValueError
    except (OSError, ValueError, TypeError, OverflowError, RecursionError):
        return _check("mail_poll", "unknown", "mail_poll_unreadable")
    return _poll_age(updated, now, dict(mail_poll_warn_hours=26, mail_poll_stop_hours=50))


def _valid_report(data):
    try:
        run_report.validate_run_report(data)
    except (ValueError, KeyError, TypeError):
        return False
    return True


def _recent_reports(target_dir, limits, *, now):
    """Newest ``report_window`` valid reports (oldest first) and the count of invalid or future ones skipped.

    A report that finished after ``now`` is not evidence of completed processing and is never returned."""
    directory = target_dir / "reports"
    try:
        names = sorted(name for name in os.listdir(directory) if REPORT_NAME_RE.match(name))
    except OSError:
        return [], 0
    valid, bad = [], 0
    for name in names[-limits["report_window"]:]:
        try:
            data = _read_json(directory / name)
        except (ValueError, OSError):
            bad += 1
            continue
        if data is not None and _valid_report(data) and not _future(data, now):
            valid.append(data)
        else:
            bad += 1
    return valid, bad


def _last_run(target_dir, now, limits, spec):
    try:
        latest = _read_json(target_dir / "run-report.json")
    except (ValueError, OSError):
        return _check("last_run", "stop", "run_report_invalid"), None
    if latest is None:
        return _check("last_run", "unknown", "run_report_missing"), None
    if not _valid_report(latest):
        return _check("last_run", "stop", "run_report_invalid"), None
    if _future(latest, now):
        return _check("last_run", "stop", "run_report_future"), None
    finished = _finished(latest)
    # A run is only overdue once the hours limit has passed AND two calendar slots have come and gone
    # since it finished. Without the second test a weekend (no slots) would read as "no recent run".
    previous = schedule.due_slots(now, 2, spec)
    skipped_two = len(previous) == 2 and finished < previous[1].astimezone(timezone.utc)
    if now - finished > timedelta(hours=limits["run_max_hours"]) and skipped_two:
        return _check("last_run", "stop", "no_recent_run", finished), latest
    return _check("last_run", "ok", "run_recent", finished), latest


def _run_failures(target_dir, latest, limits, now):
    series, _ = _recent_reports(target_dir, limits, now=now)
    if not series and latest is not None:
        series = [latest]
    if not series:
        return _check("run_failures", "unknown", "run_report_missing")
    streak = limits["failure_streak"]
    tail = series[-streak:]
    if len(tail) == streak and all(item["overall_status"] == "fail" for item in tail):
        return _check("run_failures", "stop", "repeated_failures", _finished(tail[0]))
    if series[-1]["overall_status"] == "fail":
        return _check("run_failures", "warn", "latest_run_failed", _finished(series[-1]))
    return _check("run_failures", "ok", "runs_succeeding")


def _newest_valid_reports(target_dir, count, now):
    """The newest ``count`` valid, non-future reports (oldest first), or fewer when the history runs out.

    Unlike ``_recent_reports`` this walks the filenames newest first until it has enough: a damaged or future file is
    neither a run nor a streak break, and the ``run-report.json`` pointer is never an extra entry."""
    directory = target_dir / "reports"
    try:
        names = sorted((name for name in os.listdir(directory) if REPORT_NAME_RE.match(name)), reverse=True)
    except OSError:
        return []
    found = []
    for name in names:
        try:
            data = _read_json(directory / name)
        except (ValueError, OSError):
            continue
        if data is not None and _valid_report(data) and not _future(data, now):
            found.append(data)
            if len(found) == count:
                break
    return found[::-1]


def _outputs_codes(report):
    """Bounded ``OUTPUTS_*`` codes of one report: the outputs stage's error_code and its needs_g items. Nothing else."""
    codes = set()
    for stage in report["stages"]:
        if stage["name"] == "outputs":
            codes.add(stage["error_code"])
    for item in report["needs_g"]:
        if item["stage"] == "outputs":
            codes.add(item["code"])
    return {code for code in codes if isinstance(code, str) and OUTPUTS_CODE_RE.match(code)}


def _outputs(target_dir, limits, now):
    """Warn when the newest N valid reports all carry the same outputs failure code (a warn-level stage is otherwise
    fine to every other check). Fewer than N valid reports is unknown, never ok."""
    streak = limits.get("outputs_streak", LIMITS["outputs_streak"])
    series = _newest_valid_reports(target_dir, streak, now)
    if len(series) < streak:
        return _check("outputs", "unknown", "outputs_history_short")
    common = set.intersection(*(_outputs_codes(item) for item in series))
    if not common:
        return _check("outputs", "ok", "outputs_ok")
    return _check("outputs", "warn", "outputs_degraded", _finished(series[0]), code=min(common), streak=streak)


def _notify(target_dir, limits, now):
    alerts = target_dir / "alerts"
    try:
        failed = [name for name in os.listdir(alerts) if re.match(r"^notify-failed-.*\.json$", name)]
    except OSError:
        failed = []
    if not failed:
        return _check("notify", "ok", "notify_ok")
    series, _ = _recent_reports(target_dir, limits, now=now)
    good = [item for item in series if item["overall_status"] != "fail" and not item["notify_failed"]]
    cutoff = _finished(good[-1]).timestamp() if good else None
    newest = 0.0
    for name in failed:
        try:
            newest = max(newest, os.lstat(alerts / name).st_mtime)
        except OSError:
            continue
    if cutoff is None or newest > cutoff:
        return _check("notify", "warn", "notify_failed",
                      datetime.fromtimestamp(newest, timezone.utc) if newest else None)
    return _check("notify", "ok", "notify_ok")


def _coded_document_gaps(result, report, *, snapshot):
    # A partial run also maps to 'gaps'. Never downgrade it, or use an unrelated report. An arrival-triggered run in
    # the slot's window is the slot's newest run (schedule.classify_slot), so its own report decides like a scheduled one.
    run = result["last_run"]
    if (not report or report["mode"] not in ("scheduled", "arrival") or report["overall_status"] != "warn"
            or run["status"] != "completed_with_gaps" or result["slots"][0]["run_id"] != run["run_id"]
            or (run["started_at"], run["ended_at"]) != (report["started_at"], report["finished_at"])):
        return False
    expected = schedule_snapshot.fingerprint(report["run_id"]) if snapshot else report["run_id"]
    if run["run_id"] != expected:
        return False
    gaps = {(s["name"], s["status"], s["error_code"]) for s in report["stages"] if s["status"] != "ok"}
    # A blocked (e.g. expired) or 404 portal document link is counted on every run until resolved and the run
    # continues (run_stages portal): a named per-document hold like an extraction failure. Any other portal action
    # still stops, even when a blocked link is the stage's headline code.
    portal = {n.get("code") for n in report.get("needs_g") or ()
              if isinstance(n, dict) and n.get("stage") == "portal" and n.get("severity") == "action"}
    return bool(gaps) and portal <= set(PORTAL_DOCUMENT_GAPS) and gaps <= {
        ("adoption", "warn", "ADOPTION_CODED_GAPS"), ("extract", "warn", "EXTRACT_DOCUMENT_FAILURES"),
        *(("portal", "warn", code) for code in PORTAL_DOCUMENT_GAPS)}


def _accepted_gaps(path, report):
    """True when a coded-gap report holds nothing beyond what was counted and accepted before. Every item except
    ``DONE_NOTES`` must be a named gap, not blocking, listed and no larger (``EXACT_COUNTS``: the same); the counts
    of each warning stage must cover its failures."""
    try:
        data = _read_json(path)
        if not data or data.get("schema") != ACCEPTED_GAPS_SCHEMA:
            return False
        # Checked from the file's side: a count of zero has no item.
        if any(data["accepted"][code] != sum(item["count"] for item in report["needs_g"] if item["code"] == code)
               for code in EXACT_COUNTS if code in data["accepted"]):
            return False
        counted = []
        for item in report["needs_g"]:
            gap = (item["stage"], item["code"])
            if item["severity"] == "info" and gap in DONE_NOTES:
                continue
            limit = data["accepted"].get(item["code"])
            if (item["severity"] == "blocking" or gap not in ACCEPTABLE_GAPS
                    or type(limit) is not int or item["count"] > limit):
                return False
            counted.append(item)
        for stage in report["stages"]:
            if stage["status"] != "ok":
                own = [item for item in counted if item["stage"] == stage["name"]]
                covered = sum(item["count"] for item in own if item["code"] not in NOT_FAILURES)
                if not own or stage["counts"]["failed"] > covered:
                    return False
    except (ValueError, OSError, KeyError, TypeError, AttributeError):  # damaged or wrong shape: keep the warning
        return False
    return True


def _schedule(records_root, now, spec, snapshot=None, latest=None, accepted=None):
    try:
        result = (schedule_snapshot.health(_read_json(snapshot), now, spec) if snapshot is not None
                  else schedule.health(records_root, now=now, spec=spec))
        state, reason = SCHEDULE_STATE[result["status"]], "schedule_" + result["status"]
        if result["status"] == "gaps":
            if not _coded_document_gaps(result, latest, snapshot=snapshot is not None):
                state = "stop"
            elif accepted is not None and _accepted_gaps(accepted, latest):
                state, reason = "ok", "schedule_gaps_accepted"
    except Exception:  # fail closed: an unreadable ledger is never ok
        return _check("schedule", "unknown", "schedule_unreadable")
    return _check("schedule", state, "missed_slot" if snapshot is not None and result["status"] == "missed"
                  else reason)


def _ledger_error(path):
    """True when the newest entry of any tick agency, packet, received run or run x agency pair failed or left its sync
    pending. The whole ledger is read (analysis-sync does too): a pending sync outcome is logged once, not every cycle."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except FileNotFoundError:
        return False
    newest = {}
    with os.fdopen(fd, "rb") as handle:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("not a regular file")
        for line in filter(bytes.strip, handle):
            entry = json.loads(line.decode("utf-8"))
            if not isinstance(entry, dict) or not isinstance(entry.get("outcome"), str):
                raise ValueError("not a ledger entry")
            newest[tuple(str(entry.get(key)) for key in ("kind", "agency", "run_id", "agency_id"))] = entry["outcome"]
    return any((o.startswith("ERROR") and o != "ERROR LOCKED") or o in ANALYSIS_ERRORS or (k[0] == "sync" and o not in SYNC_FINAL)
               for k, o in newest.items())


def _analysis(analysis_root, now, limits):
    """The records-analysis lane: off, ticking (run-analysis.sh appends to .analysis/cycle.log every cycle), stale or erroring."""
    if analysis_root is None:
        return _check("analysis", "unknown", "analysis_not_configured")
    base = Path(analysis_root) / ".analysis"
    try:
        if not Path(analysis_root).is_absolute() or not stat.S_ISDIR(os.lstat(analysis_root).st_mode):
            raise ValueError("analysis root")
        if not os.path.exists(base / "LANE-ON"):
            return _check("analysis", "ok", "lane_off")
        try:  # a lane switched on that never completed a cycle counts from the LANE-ON switch
            info = os.lstat(base / "cycle.log")
            if not stat.S_ISREG(info.st_mode):
                raise ValueError("cycle log")
        except FileNotFoundError:
            info = os.stat(base / "LANE-ON")
        tick = datetime.fromtimestamp(info.st_mtime, timezone.utc)
        if now - tick > timedelta(minutes=limits["analysis_max_minutes"]):
            return _check("analysis", "stop", "analysis_stale", tick)
        if _ledger_error(base / "analysis-ledger.jsonl"):
            return _check("analysis", "warn", "analysis_error")
    except (ValueError, OSError):
        return _check("analysis", "unknown", "analysis_unreadable")
    return _check("analysis", "ok", "analysis_ticking", tick)


def _console_export(export_root, latest, now, limits, *, pinned_run_id=None):
    """Compare the request's pin or the configured export to the latest run, allowing a post-step grace."""
    if export_root is None and pinned_run_id is None:
        return _check("console_export", "unknown", "console_export_not_configured")
    if latest is None:
        return _check("console_export", "unknown", "console_export_no_run")
    exported = pinned_run_id
    if exported is None and export_root is not None:
        try:
            if not Path(export_root).is_absolute():
                raise ValueError("export root")
            manifest = _read_json(Path(export_root) / "current" / "EXPORT.json")
            if manifest is not None:
                exported = manifest.get("run_id")
                # Arrival batches use the same engine run ID as the run-report schema.
                if not isinstance(exported, str) or not arrival.RUN_ID_RE.fullmatch(exported):
                    raise ValueError("export run id")
        except (ValueError, OSError):
            return _check("console_export", "unknown", "console_export_unreadable")
    if exported == latest["run_id"]:
        return _check("console_export", "ok", "console_export_current")
    finished = _finished(latest)
    if now - finished > timedelta(minutes=limits["export_grace_minutes"]):
        return _check("console_export", "stop", "console_export_stale", finished)
    return _check("console_export", "ok", "console_export_pending", finished)


def _release_register(project, run_id, export_root=None):
    """The newest run's release-links.json, read without following links; ValueError when absent or unsafe."""
    fds = []
    try:
        project = Path(project).absolute()  # preserve lexical components; resolve() would follow symlinks
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
        fd = os.open(project.anchor, flags)
        fds.append(fd)
        for part in (*project.parts[1:], "run-outputs", run_id, "outcomes"):
            fd = os.open(part, flags, dir_fd=fd)
            fds.append(fd)
        fd = os.open("release-links.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=fd)
        fds.append(fd)
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > RELEASE_LINKS_MAX_BYTES:
            raise ValueError("register_file")
        with os.fdopen(os.dup(fd), "rb") as handle:
            raw = handle.read(RELEASE_LINKS_MAX_BYTES + 1)
    except PermissionError:
        if export_root is None:
            raise ValueError("register_unreadable") from None
        # A separate service owns the source. Use only the certified member of
        # the ordinary export; do not relax its permissions or scan the ledger.
        from .console_snapshot import sealed_release_register
        raw = sealed_release_register(export_root, run_id, RELEASE_LINKS_MAX_BYTES)
    except OSError:
        raise ValueError("register_unreadable") from None
    finally:
        for fd in fds:
            os.close(fd)
    if len(raw) > RELEASE_LINKS_MAX_BYTES:
        raise ValueError("register_file")
    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError):
        raise ValueError("register_json") from None
    if (type(data) is not dict or data.get("schema") != RELEASE_LINKS_SCHEMA or data.get("run_id") != run_id
            or type(data.get("links")) is not list or len(data["links"]) > RELEASE_LINKS_MAX):
        raise ValueError("register_invalid")
    return data["links"]


def _release_row(link):
    """(retrieval state, stated expiry date or None) of one validated row; ValueError when a field we use is bad."""
    if type(link) is not dict or link.get("expiry_state") not in EXPIRY_STATES:
        raise ValueError("row")
    retrieval = link["retrieval"] if "retrieval" in link else {"state": "unknown"}
    if type(retrieval) is not dict or retrieval.get("state") not in RETRIEVAL_STATES:
        raise ValueError("retrieval")
    stated = None
    if link["expiry_state"] == "stated":
        expiry = link.get("expiry")
        text = expiry.get("date") if type(expiry) is dict else None
        if type(text) is not str or not DATE_RE.match(text):
            raise ValueError("date")
        stated = date.fromisoformat(text)  # ValueError for an impossible day
        if stated.isoformat() != text:
            raise ValueError("date")
    return retrieval["state"], stated


def _release_links(records_root, latest, now, export_root=None):
    """Warn or stop on links whose records are not retrieved and whose stated expiry is near or just past.

    Reads only the newest run's register; any missing, unsafe, invalid or other-run evidence is unknown, never ok.
    Reports counts and the earliest stated date only: no URL, path, id or row."""
    unavailable = _check("release_links", "unknown", "release_links_unavailable")
    if latest is None or not isinstance(latest.get("run_id"), str) or not RUN_ID_RE.match(latest["run_id"]):
        return unavailable
    root = Path(records_root)
    project = root.parent if root.name == "processing-v1" else root
    try:
        rows = [_release_row(link) for link in _release_register(project, latest["run_id"], export_root)]
    except (ValueError, TypeError, OSError):
        return unavailable
    today = now.astimezone(timezone.utc).date()
    open_rows = [(state, when) for state, when in rows if state != "retrieved"]
    offsets = [(when - today).days for _, when in open_rows if when is not None]
    expiring = sum(0 <= days <= RELEASE_WARN_DAYS for days in offsets)
    expired = sum(-RELEASE_EXPIRED_DAYS <= days < 0 for days in offsets)
    dates = [when for _, when in open_rows if when is not None]
    extra = {"expiring": expiring, "expired": expired, "expiry_unknown": sum(when is None for _, when in open_rows),
             "retrieval_unknown": sum(state == "unknown" for state, _ in open_rows),
             "earliest_date": min(dates).isoformat() if dates else None}
    state, reason = (("stop", "release_links_expired") if expired else ("warn", "release_links_expiring") if expiring
                     else ("ok", "release_links_ok"))
    return _check("release_links", state, reason, **extra)


def _disk(runtime_dir, records_root, limits):
    """Free space (``f_bavail * f_frsize``, what a non-root writer can use) of the runtime and records volumes.

    Each distinct device (``st_dev``) is read once, runtime first. The worst state wins (stop, warn, unknown, ok), then
    the least free space; an unreadable volume never hides a known low one. Only a role and a size are reported."""
    warn = limits.get("disk_warn_gib", LIMITS["disk_warn_gib"]) * GIB
    stop = limits.get("disk_stop_gib", LIMITS["disk_stop_gib"]) * GIB
    seen, found = set(), []
    for role, path in (("runtime", runtime_dir), ("records_root", records_root)):
        try:
            device = os.stat(path).st_dev
            if device in seen:
                continue
            seen.add(device)
            info = os.statvfs(path)
            free = info.f_bavail * info.f_frsize
        except (OSError, OverflowError):
            found.append(("unknown", None, role))
            continue
        state = "stop" if free < stop else "warn" if free < warn else "ok"
        found.append((state, free, role))
    state, free, role = min(found, key=lambda item: (-DISK_RANK[item[0]], float("inf") if item[1] is None else item[1]))
    reason = {"stop": "disk_critical", "warn": "disk_low", "ok": "disk_ok", "unknown": "disk_unreadable"}[state]
    return _check("disk", state, reason, free_gib=None if free is None else round(free / GIB, 1), path_role=role)


# ----- assessment and line ----------------------------------------------------------------------

def assess(*, runtime_dir, target, records_root, mail_store=None, now=None, limits=LIMITS,
           spec=None, analysis_root=None, console_export_root=None, schedule_snapshot_path=None,
           pinned_export_run_id=None, check_disk=True, console_daily_poll=False):
    """Read-only health report; unknown is never reported as ok."""
    spec = spec or schedule.configured()
    now = (now or datetime.now(timezone.utc))
    if now.tzinfo is None:
        raise HealthError("now_naive")
    now = now.astimezone(timezone.utc)
    target_dir = _target_dir(runtime_dir, target)
    if console_daily_poll and schedule_snapshot_path is None:
        # The console judges the schedule from the host snapshot that records-health reads: its exported ledger
        # copy does not list the timer's runs, so it showed a missed update while the health check did not.
        snapshot = target_dir / "schedule-snapshot-v2.json"
        if os.path.lexists(snapshot):
            schedule_snapshot_path = snapshot
    backlog, waiting, age = _arrival_backlog(runtime_dir, now, limits)
    last_run, latest = _last_run(target_dir, now, limits, spec)
    poll = _daily_poll(runtime_dir, now) if console_daily_poll else _mail_poll(mail_store, now, limits)
    checks = [backlog, poll, last_run, _run_failures(target_dir, latest, limits, now),
              _outputs(target_dir, limits, now), _notify(target_dir, limits, now), _schedule(records_root, now, spec, schedule_snapshot_path, latest, target_dir / ACCEPTED_GAPS_NAME),
              _analysis(analysis_root, now, limits),
              _console_export(console_export_root, latest, now, limits, pinned_run_id=pinned_export_run_id),
              _release_links(records_root, latest, now, console_export_root)]
    from . import mail_coverage
    mail = mail_coverage.assess(Path(records_root).parent, pinned_export_run_id or (latest or {}).get("run_id"),
                                now, export_root=console_export_root,
                                mail_store=None if console_daily_poll else mail_store)
    if mail is not None:
        checks.append(mail)
    if check_disk:
        checks.append(_disk(runtime_dir, records_root, limits))
    states = {item["state"] for item in checks if item["reason_code"] not in NOT_CONFIGURED}
    overall = next(state for state in ("stop", "warn", "unknown", "ok") if state in states)
    report = {"schema": SCHEMA, "now": now.isoformat(), "state": overall, "exit_code": EXIT[overall],
              "waiting": waiting, "oldest_waiting_minutes": None if age is None else int(age.total_seconds() // 60),
              "last_run_finished_at": latest["finished_at"] if latest else None, "checks": checks}
    return report


def status_line(report):
    """``Run health: <state> - <reason>``: single line, fixed words, relative times, under 200 characters."""
    state = report["state"]
    now = datetime.fromisoformat(report["now"])
    if state == "ok":
        finished = report.get("last_run_finished_at")
        ago = _ago(now - datetime.strptime(finished, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)) if finished else "?"
        text = f"Run health: ok - last run {ago} ago, {report['waiting']} waiting"
    else:
        reasons, outputs = [], None
        for item in report["checks"]:
            if item["check"] == "outputs" and item["reason_code"] == "outputs_degraded":
                # Named whatever the overall state, and given its room below, so a competing stop never hides it.
                outputs = f"outputs_degraded ({item['code']}, {item['streak']} runs)"
                continue
            if item["state"] != state or item["reason_code"] in NOT_CONFIGURED:
                continue
            reason = item["reason_code"]
            if reason == "arrival_not_consumed":
                reason += f" ({report['waiting']} waiting, oldest {report['oldest_waiting_minutes']} min)"
            elif reason in ("disk_low", "disk_critical"):
                reason += f" ({item['path_role']}, {item['free_gib']} GiB free)"
            reasons.append(reason)
        text = f"Run health: {WORD[state]} - " + "; ".join(reasons)
        if outputs:
            tail = (("; " if reasons else "") + outputs)
            text = text[:LINE_MAX - len(tail)] + tail
    from . import mail_coverage
    mail = next((item for item in report.get("checks", []) if item["check"] == "agency_mail"), None)
    if mail:
        counts = mail_coverage.status(mail)
        prefix, _, reason = text.partition(" - ")
        if state != "ok" and outputs:
            # Preserve both the output failure and the mail count, even when other reasons fill the line.
            reason = outputs + "; " + "; ".join(reasons)
        text = f"{prefix} - {counts}; {reason}"
    return text[:LINE_MAX]


# ----- alerts (the only write) ------------------------------------------------------------------

@contextmanager
def _alert_lock(path):
    """Hold the private directory across assessment, snapshot, refresh and clear."""
    try:
        path.mkdir(mode=0o700, exist_ok=True)
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError:
        raise HealthError("alerts_unsafe") from None
    try:
        try:
            info = os.fstat(fd)
            if info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise HealthError("alerts_unsafe")
            fcntl.flock(fd, fcntl.LOCK_EX)
            current = os.lstat(path)
            if not os.path.samestat(info, current) or current.st_uid != os.getuid() or current.st_mode & 0o077:
                raise HealthError("alerts_unsafe")
        except OSError:
            raise HealthError("alerts_unsafe") from None
        yield
    finally:
        os.close(fd)


def _safe_file(path):
    """Existing alert JSON object, or ``None`` when absent; refuses links, foreign owners and loose modes."""
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return None
    except OSError:
        raise HealthError("alerts_unsafe") from None
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077 or info.st_nlink != 1:
        raise HealthError("alerts_unsafe")
    try:
        data = _read_json(path)
    except (ValueError, OSError):
        raise HealthError("alerts_unsafe") from None
    return data


def _put(directory, name, data):
    payload = (json.dumps(data, sort_keys=True) + "\n").encode("ascii")
    # A fresh exclusive private file per call: an old predictable staging name is never opened or reused.
    fd, tmp = tempfile.mkstemp(prefix="." + name + ".", suffix=".tmp", dir=directory)
    try:
        try:
            os.fchmod(fd, 0o600)
            view = memoryview(payload)
            while view:
                view = view[os.write(fd, view):]
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, directory / name)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def write_alerts(report, alerts_dir):
    """Write/refresh one alert file per open problem; mark resolved ones cleared. Returns files written."""
    alerts_dir = Path(alerts_dir)
    with _alert_lock(alerts_dir):
        return _write_alerts_locked(report, alerts_dir)


def _write_alerts_locked(report, alerts_dir):
    stamp = report["now"]
    states = {item["check"]: item for item in report["checks"]}
    # Validate every health file first so an unsafe one writes nothing at all.
    existing = {}
    for name in sorted(os.listdir(alerts_dir)):
        match = ALERT_RE.match(name)
        if match:
            existing[name] = (match.group(1), match.group(2), _safe_file(alerts_dir / name))
    for item in report["checks"]:
        if item["state"] in ("stop", "warn"):
            name = f"health-{item['check']}-{item['reason_code']}.json"
            if name not in existing:
                _safe_file(alerts_dir / name)
    written = 0
    for item in report["checks"]:
        if item["state"] not in ("stop", "warn"):
            continue
        name = f"health-{item['check']}-{item['reason_code']}.json"
        prior = existing.get(name, (None, None, None))[2]
        first = prior.get("first_seen", stamp) if prior else stamp
        count = (prior.get("count", 0) if prior else 0) + 1
        payload = {"schema": ALERT_SCHEMA, "check": item["check"], "state": item["state"],
                   "reason_code": item["reason_code"], "first_seen": first, "last_seen": stamp, "count": count}
        if item["check"] == "agency_mail":
            for field in ("unhandled", "overdue", "oldest_minutes", "late_intake"):
                if type(item.get(field)) is int:
                    payload[field] = item[field]
            if item.get("escalate_at"):
                payload["escalate_at"] = item["escalate_at"]
        if item["reason_code"] == "outputs_degraded":  # a bounded code and a count; never report text
            if OUTPUTS_CODE_RE.match(str(item.get("code"))) and isinstance(item.get("streak"), int):
                payload.update(code=item["code"], streak=item["streak"])
        _put(alerts_dir, name, payload)
        written += 1
    for name, (check, reason, data) in existing.items():
        current = states.get(check)
        if current is None or current["state"] == "unknown":
            continue
        if current["state"] in ("stop", "warn") and current["reason_code"] == reason:
            continue
        cleared = dict(data or {}, state="cleared", cleared_at=stamp)
        _put(alerts_dir, name[:-len(".json")] + ".cleared.json", cleared)
        os.unlink(alerts_dir / name)
    return written


# ----- CLI --------------------------------------------------------------------------------------

def main(argv=None):
    parser = argparse.ArgumentParser(prog="records pipeline-health", description="Print one Run health line.")
    parser.add_argument("--runtime-dir", required=True)
    parser.add_argument("--target", required=True)
    parser.add_argument("--root", required=True, help="records root holding ledger.sqlite")
    parser.add_argument("--schedule-snapshot", help="host-readable schedule metadata; no ledger fallback if unreadable")
    parser.add_argument("--mail-store")
    parser.add_argument("--mail-poll-warn-hours", type=int, default=LIMITS["mail_poll_warn_hours"])
    parser.add_argument("--mail-poll-stop-hours", type=int, default=LIMITS["mail_poll_stop_hours"])
    parser.add_argument("--now", help="ISO-8601 clock override for tests and reviews")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--record-alerts", action="store_true")
    parser.add_argument("--analysis-root", help="analysis root of records-analysis (run-analysis.sh ANALYSIS_ROOT)")
    parser.add_argument("--analysis-max-minutes", type=int, default=LIMITS["analysis_max_minutes"])
    parser.add_argument("--console-export-root", help="console export directory (run-records.sh CONSOLE_EXPORT_DIR)")
    parser.add_argument("--disk-warn-gib", type=int, default=LIMITS["disk_warn_gib"],
                        help="warn when a volume has less free space than this (GiB)")
    parser.add_argument("--disk-stop-gib", type=int, default=LIMITS["disk_stop_gib"],
                        help="stop when a volume has less free space than this (GiB; below warn)")
    parser.add_argument("--outputs-streak", type=int, default=LIMITS["outputs_streak"],
                        help="warn when this many newest valid runs (2 to 10) all carry the same OUTPUTS_* code")
    schedule._add_calendar_flags(parser)
    args = parser.parse_args(argv)
    spec = schedule._spec_from(parser, args)
    low, high = DISK_GIB_RANGE
    if not (low <= args.disk_stop_gib < args.disk_warn_gib <= high):
        parser.error(f"--disk-warn-gib and --disk-stop-gib: expected {low} <= stop < warn <= {high}")
    if not OUTPUTS_STREAK_RANGE[0] <= args.outputs_streak <= OUTPUTS_STREAK_RANGE[1]:
        parser.error("--outputs-streak: expected a whole number from %d to %d" % OUTPUTS_STREAK_RANGE)
    if args.analysis_max_minutes < 1:
        parser.error("--analysis-max-minutes: expected a positive number of minutes")
    if not 0 < args.mail_poll_warn_hours < args.mail_poll_stop_hours:
        parser.error("--mail-poll-warn-hours and --mail-poll-stop-hours: expected 0 < warn < stop")
    try:
        now = datetime.fromisoformat(args.now.replace("Z", "+00:00")) if args.now else None
        if now is not None and now.tzinfo is None:
            raise HealthError("now_naive")
        alerts = _target_dir(args.runtime_dir, args.target) / "alerts"
        # A delayed recovery must never unlink a newer overdue alert. Take the
        # real clock and read the inputs only once this recorder has its turn.
        with _alert_lock(alerts) if args.record_alerts else nullcontext():
            report = assess(runtime_dir=args.runtime_dir, target=args.target, records_root=args.root,
                            mail_store=args.mail_store, now=now, spec=spec, analysis_root=args.analysis_root,
                            console_export_root=args.console_export_root, schedule_snapshot_path=args.schedule_snapshot,
                            limits=dict(LIMITS, analysis_max_minutes=args.analysis_max_minutes,
                                        mail_poll_warn_hours=args.mail_poll_warn_hours,
                                        mail_poll_stop_hours=args.mail_poll_stop_hours,
                                        disk_warn_gib=args.disk_warn_gib, disk_stop_gib=args.disk_stop_gib,
                                        outputs_streak=args.outputs_streak))
            if args.record_alerts:
                try:
                    report["alerts_written"] = _write_alerts_locked(report, alerts)
                except OSError:
                    raise HealthError("alerts_unsafe") from None
    except (HealthError, ValueError) as error:
        print("records pipeline-health: refused " + (error.code if isinstance(error, HealthError) else "now_invalid"),
              file=sys.stderr)
        return 2
    print(json.dumps(report, sort_keys=True) if args.json else status_line(report))
    if args.record_alerts:
        try:
            record_run(alerts, {"pid": os.getpid(), "now": report["now"], "exit_code": report["exit_code"]})
        except (OSError, HealthError):
            pass  # no proof of completion: readers keep treating a non-zero exit as a failure
    return report["exit_code"]


def record_run(alerts_dir, entry):
    """Add this finished run to the run mark beside the alerts directory, under the same lock as the alarms, so two
    recorders (the service and a by-hand check) each keep their own entry whatever order they finish in."""
    alerts_dir = Path(alerts_dir)
    with _alert_lock(alerts_dir):
        old = _safe_file(alerts_dir.parent / RUN_MARK)
        runs = old.get("runs") if isinstance(old, dict) and old.get("schema") == RUN_MARK_SCHEMA else None
        runs = [run for run in runs if isinstance(run, dict) and run.get("pid") != entry["pid"]] if isinstance(
            runs, list) else []
        _put(alerts_dir.parent, RUN_MARK, {"schema": RUN_MARK_SCHEMA, "runs": (runs + [entry])[-RUN_MARK_KEEP:]})


if __name__ == "__main__":
    sys.exit(main())
