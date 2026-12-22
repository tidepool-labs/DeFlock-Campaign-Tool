"""GET /health: read-only pipeline evidence for the private console."""
import io
import json
import math
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import console_automation as automation, console_data_age, console_layout, console_runs_model, daily_backup
from . import pipeline_health as health
from .outcomes.reading import esc

PATHS = ("/health",)
NAV = None
STATES = ("stop", "warn", "unknown", "ok")
TOKEN = re.compile(r"[a-z_]{1,64}")
ROLES = {"runtime": "Runtime", "records_root": "Records root"}
REASONS = {
    "agency_mail_late_intake": "Mail filed in the last day took at least an hour to reach intake.",
    "agency_mail_old_snapshot": "The last exported inbox check is at least an hour old. Check for newer mail.",
    "agency_mail_overdue": "Agency mail has been off the timeline for at least an hour.",
    "agency_mail_waiting": "Recent incoming mail still needs a timeline.",
    "agency_mail_filed": "All known incoming agency mail appears on a timeline.",
    "agency_mail_unavailable": "The inbox and timeline could not be compared.",
    "arrival_unreadable": "The waiting arrivals could not be read.",
    "none_waiting": "No arrivals are waiting to be processed.",
    "waiting_within_limit": "Arrivals are waiting but are not overdue.",
    "arrival_not_consumed": "Arrivals have been waiting too long for a run.",
    "mail_poll_not_configured": "No mail poll source is configured here.",
    "mail_poll_never": "No mail poll has been recorded.",
    "mail_poll_unreadable": "The last mail poll could not be read.",
    "mail_poll_stale": "No mail poll has been recorded recently enough.",
    "mail_poll_recent": "Mail was checked recently.",
    "run_report_invalid": "The latest run report is unreadable or invalid.",
    "run_report_missing": "No usable run report was found.",
    "run_report_future": "The latest run report says it finished in the future.",
    "no_recent_run": "No run has finished recently and at least two scheduled slots have passed.",
    "run_recent": "A run finished within the expected window.",
    "repeated_failures": "Several runs in a row failed.",
    "latest_run_failed": "The last reported run failed.",
    "runs_succeeding": "The last reported run did not fail.",
    "notify_ok": "No pending notification failure was found.",
    "notify_failed": "A notification attempt failed and no later success was found.",
    "schedule_unreadable": "The run schedule status could not be read.",
    "schedule_ok": "The run schedule is on track.",
    "schedule_late": "The scheduled slot is still within its grace window.",
    "schedule_degraded": "Scheduled processing is degraded.",
    "schedule_missed": "A scheduled run did not start.",
    "missed_slot": "A scheduled run did not start.",
    "schedule_failed": "A scheduled run failed.",
    "schedule_stalled": "A scheduled run has not finished in time.",
    "schedule_gaps": "There are gaps in scheduled processing.",
    "schedule_held": "Scheduled processing is on hold.",
    "schedule_never": "No scheduled run has been recorded.",
    "analysis_not_configured": "No analysis source is configured here.",
    "lane_off": "The analysis lane is switched off.",
    "analysis_stale": "The analysis lane has not recorded a recent cycle.",
    "analysis_error": "Analysis recorded an error or work still waiting to sync.",
    "analysis_unreadable": "The analysis status could not be read.",
    "analysis_ticking": "The analysis lane recorded a recent cycle.",
    "console_export_not_configured": "No console export is configured here.",
    "console_export_no_run": "No latest run report is available for comparison.",
    "console_export_unreadable": "The console export metadata could not be read.",
    "console_export_current": "The export matches the latest run report.",
    "console_export_stale": "The export is behind the latest run report.",
    "console_export_pending": "The latest run is still within its export grace window.",
    "disk_critical": "A filesystem is critically low on free space.",
    "disk_low": "A filesystem is low on free space.",
    "disk_ok": "The checked filesystems have enough free space.",
    "disk_unreadable": "Free space could not be read for a filesystem.",
}


def _token(value):
    return value if isinstance(value, str) and TOKEN.fullmatch(value) else None

def _label(check):
    return (_token(check) or "unrecognized_check").replace("_", " ").capitalize()

def _reason(code):
    code = _token(code) or "unrecognized"
    return REASONS.get(code) or f"No description is available for this reason ({code})."

def _time(value):
    try:
        stamp = datetime.fromisoformat(value)
        if stamp.tzinfo is not None:
            return stamp.astimezone(timezone.utc)
    except (TypeError, ValueError, OverflowError):
        pass
    return None

def _pacific(stamp):
    try:
        return stamp.astimezone(console_data_age.PACIFIC).strftime("%Y-%m-%d %H:%M %Z") if stamp else "unknown"
    except OverflowError:
        return "unknown"

def read_open_alerts(directory) -> dict:
    """Return state, projected rows and ignored entry count."""
    try:
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        try:
            rows, ignored = [], 0
            for name in sorted(os.listdir(fd)):
                match = health.ALERT_RE.fullmatch(name)
                if match:
                    try:
                        data = console_runs_model._read_at(fd, name)
                        first, last = (_time(data.get(key)) for key in ("first_seen", "last_seen"))
                        if (data.get("schema") == health.ALERT_SCHEMA and data.get("state") in ("warn", "stop")
                                and (data.get("check"), data.get("reason_code")) == match.groups()
                                and first is not None and last is not None and first <= last):
                            rows.append(dict(check=match[1], reason_code=match[2], state=data["state"],
                                             first_seen=first, last_seen=last))
                            continue
                    except (OSError, ValueError):
                        pass
                ignored += 1
        finally:
            os.close(fd)
    except OSError:
        return dict(state="unavailable", rows=[], ignored=None)
    return dict(state="ok", rows=rows, ignored=ignored)

def _state(check):
    return check.get("state") if check.get("state") in STATES else "unknown"

def _details(check, report, roles):
    details = ["Since: " + _pacific(_time(check.get("since")))]
    if check.get("check") == "arrival_backlog":
        for key, label, unit in (("waiting", "Waiting arrivals", ""), ("oldest_waiting_minutes", "Oldest arrival", " min")):
            value = report.get(key)
            if type(value) is int:
                details.append(f"{label}: {value}{unit}")
    value = check.get("free_gib")
    if type(value) in (int, float) and math.isfinite(value):
        details.append(f"Free: {value:.1f} GiB")
    role = roles.get(_token(check.get("path_role")) or "")
    if role:
        details.append("Filesystem: " + role)
    return "; ".join(details)

def _alerts(target):
    if target is None:
        return "<p>Open alerts: unavailable: no runtime target is configured.</p>"
    result = read_open_alerts(target / "alerts")
    if result["state"] != "ok":
        return "<p>Open alerts: unavailable: the alerts directory cannot be read safely.</p>"
    rows = [f"<li><strong>{_label(r['check'])}: {r['state']}</strong> — {_reason(r['reason_code'])}<br>"
            f"First seen: {_pacific(r['first_seen'])}; Last seen: {_pacific(r['last_seen'])}</li>" for r in result["rows"]]
    ignored = result["ignored"]
    return (("<ul>" + "".join(rows) + "</ul>" if rows else "<p>No validated open alerts found.</p>")
            + (f"<p>{ignored} entries not shown (not open alerts or could not be validated).</p>" if ignored else ""))

def _disk(label, path):
    from . import admin_panel

    if path is None:
        return f"<li>{label}: unavailable: no runtime is configured.</li>"
    usage = admin_panel._load_system(path, timers=())["disk"]  # dashboard's disk reader, with no timer probes
    if usage is None:
        return f"<li>{label}: unavailable: free space could not be read.</li>"
    return f"<li>{label}: {usage['free'] / health.GIB:.1f} GiB free of {usage['total'] / health.GIB:.1f} GiB</li>"

def _export(pin, path, now):
    if pin is None:
        return "<p>Console export: unavailable: this console is serving live project data.</p>"
    prefix = f"<p>Console export: run {esc(pin.run_id)}"
    exported = _time(pin.exported_at)
    if exported is None or exported > now:
        return prefix + "; unavailable: the export time is missing, invalid or in the future.</p>"
    prefix += f", exported {_pacific(exported)} ({(now - exported) // timedelta(hours=1)} h ago).</p>"
    try:
        reports = console_runs_model.load_history(path, now)["reports"]
    except (OSError, ValueError):
        reports = []
    if not reports:
        return prefix + "<p>Run comparison: unavailable: no valid archived run report could be read.</p>"
    newest = reports[0]
    start = next((_time(r["started_at"]) for r in reports if r["run_id"] == pin.run_id), None)
    start = start or console_data_age._run_start(pin.run_id) or exported
    if newest["run_id"] == pin.run_id:
        status = "Current: the export matches that run."
    elif datetime.fromisoformat(newest["started_at"]) > start:
        status = "Stale: a newer run has completed."
    else:
        status = "Run comparison: unavailable: the export does not match and the run order cannot be confirmed."
    return prefix + f"<p>Newest archived run: {esc(newest['run_id'])}, finished {_pacific(_time(newest['finished_at']))}. {status}</p>"

def assessment(options, pin, analysis_root, now):
    """(report, fault): the pipeline assessment this page shows; Home's one-line verdict reads it through here too."""
    from . import console_oversight  # avoid the layout's route discovery cycle

    target = console_oversight._target(options.get("run_report_path"))
    if target is None:
        return {}, "no runtime target is configured."
    try:
        return health.assess(runtime_dir=str(target.parent), target=target.name, console_daily_poll=True,
                             records_root=Path(options["project"]) / "processing-v1", now=now,
                             analysis_root=analysis_root, check_disk=options.get("system", True),
                             pinned_export_run_id=pin.run_id if pin else None), None
    except (health.HealthError, OSError, ValueError, TypeError, KeyError, RecursionError, OverflowError):
        return {}, "the pipeline assessment could not be read."

def verdict(checks):
    """The worst check state, in the page's precedence; no checks is unknown."""
    states = {_state(check) for check in checks}
    return next((state for state in STATES if state in states), "unknown")

# Plain words (AGE-3184): what each check watches and what its result means. The check names, states and reason
# codes, run ids, paths and GiB figures stay under Technical details exactly as before.
PURPOSE = "Whether the records system is running as it should. The team fixes what shows here."
NAMES = {"arrival_backlog": "New documents", "mail_poll": "Checking email", "last_run": "Records updates",
         "run_failures": "Failed updates", "outputs": "Update results", "notify": "Alerts to the team",
         "schedule": "Update schedule", "analysis": "Document analysis", "console_export": "This console's data",
         "release_links": "Agency download links", "disk": "Storage space"}
SAYS = {
    "arrival_unreadable": "We could not read the list of new documents.",
    "none_waiting": "No new documents are waiting.",
    "waiting_within_limit": "New documents are waiting, but not for too long.",
    "arrival_not_consumed": "New documents have waited too long to be processed.",
    "mail_poll_not_configured": "So we cannot tell whether new email is being picked up.",
    "mail_poll_never": "There is no record of a successful mailbox check here.",
    "mail_poll_unreadable": "We could not read when email was last checked.",
    "mail_poll_stale": "Email has not been checked recently.",
    "mail_poll_recent": "Email was checked recently.",
    "run_report_invalid": "The record of the last update could not be read.",
    "run_report_missing": "We found no record of any update.",
    "run_report_future": "The record of the last update has a finish time in the future.",
    "no_recent_run": "No update has finished recently, and two or more planned updates have passed.",
    "run_recent": "An update finished on time.",
    "repeated_failures": "Several updates in a row failed.",
    "latest_run_failed": "The last update failed.",
    "runs_succeeding": "The last update worked.",
    "outputs_history_short": "There are not enough updates yet to compare their results.",
    "outputs_ok": "Recent updates made their results normally.",
    "outputs_degraded": "The last few updates all hit the same problem while making their results.",
    "notify_ok": "Alerts to the team are working.",
    "notify_failed": "An alert to the team failed to send, and none has worked since.",
    "schedule_unreadable": "We could not read the update schedule.",
    "schedule_ok": "Updates are running on schedule.",
    "schedule_late": "A planned update is late, but still within its allowed delay.",
    "schedule_degraded": "Planned updates are only partly working.",
    "schedule_missed": "A planned update did not start.",
    "missed_slot": "A planned update did not start.",
    "schedule_failed": "A planned update failed.",
    "schedule_stalled": "A planned update has not finished in time.",
    "schedule_gaps": "Some planned updates are missing.",
    "schedule_held": "Planned updates are paused.",
    "schedule_never": "No planned update has run yet.",
    "analysis_not_configured": "Document analysis is not set up here.",
    "lane_off": "Document analysis is switched off.",
    "analysis_stale": "Document analysis has not run recently.",
    "analysis_error": "Document analysis hit an error, or has work still waiting to be saved.",
    "analysis_unreadable": "We could not read how document analysis is doing.",
    "analysis_ticking": "Document analysis ran recently.",
    "console_export_not_configured": "Copies of the data for this console are not set up here.",
    "console_export_no_run": "There is no recent update to compare this console's data with.",
    "console_export_unreadable": "We could not read when this console's data was copied.",
    "console_export_current": "This console shows the newest update.",
    "console_export_stale": "This console's data is older than the newest update.",
    "console_export_pending": "The newest update is still being copied to this console.",
    "release_links_unavailable": "We could not read the agency download links.",
    "release_links_ok": "No agency download link is about to expire.",
    "release_links_expiring": "Some agency download links expire soon.",
    "release_links_expired": "Some agency download links expired before the records were saved.",
    "disk_critical": "Storage is almost full.",
    "disk_low": "Storage is getting low.",
    "disk_ok": "There is enough storage space.",
    "disk_unreadable": "We could not read how much storage is free.",
    "backup_ok": "The last backup is whole and was checked.",
    "backup_none": "No daily backup has been made yet.",
    "backup_failed": "The last backup failed.",
    "backup_no_result": "The last backup failed and left no result.",
    "backup_unconfirmed": "The last result is good, but we cannot tell whether a later backup failed.",
    "backup_gaps": "The last backup has gaps: at least one file is missing or damaged.",
    "backup_stale": "The last backup is more than 36 hours old.",
    "backup_log_unreadable": "We could not read how the last backup went.",
    "backup_alerts_not_configured": "So we cannot tell whether our records are backed up.",
    "checks_unreadable": "We could not read the system checks.",
}
NAMES.update(backup="Backups", system_checks="System checks", agency_mail="Agency mail")
# AGE-3184 live 12-17: the Agency mail row copied the engine's reasons ("Mail filed in the last day took at least an
# hour to reach intake.", "... exported inbox check ...", "... off the timeline ..."). The same facts in the words the
# mail line at the top of the page uses (mail_coverage.words): emails, What happened, mail checked.
SAYS.update({
    "agency_mail_late_intake": "In the last day, at least one email reached What happened more than an hour after it "
                               "came in.",
    "agency_mail_old_snapshot": "The copy of the mail check shown here is over an hour old, so newer emails may not "
                                "show yet.",  # RETURN #2590: the copy's age, not when the mailbox was last checked
    "agency_mail_overdue": "At least one email from an agency came in over an hour ago and is not on What happened yet.",
    "agency_mail_waiting": "At least one new email from an agency is not on What happened yet.",
    "agency_mail_filed": "Every email from an agency is on What happened.",  # = mail_coverage.words(), same page
    "agency_mail_unavailable": "We could not check whether every email from an agency is on What happened.",
})
# The backup is read apart from the engine's checks but counts in the summary and the list of problems, so the page never
# says everything is fine without a fresh, whole backup, also when this console was not told where to look.
OFF = health.NOT_CONFIGURED
BACKUP_MAX_AGE = timedelta(hours=36)
NEVER = datetime.fromtimestamp(0, timezone.utc)
SETTLE = timedelta(minutes=1)  # the most between a run's row and its end, or between its timer and its start
BACKUP_CODES = re.compile(r"BACKUP_(?:OK|GAPS|FAILED(?::\w{1,64}){1,2})", re.ASCII)
BACKUP_COUNTS = (("files", "Files"), ("gaps", "Gaps"), ("new_kinds", "New kinds of file"))
UNREAD = dict(check="system_checks", state="unknown", reason_code="checks_unreadable")
STATE_WORDS = {"stop": "Stopped", "warn": "Needs a look", "unknown": "Could not be read"}
PLACES = {"runtime": "System storage", "records_root": "Records storage"}
STYLE = """
.checks{list-style:none;padding:0;margin:.25rem 0}.checks li{padding:.45rem 0;border-bottom:1px solid var(--line)}
.checks span{display:block;color:var(--muted);font-size:.95rem}.tech{font-size:.9rem;color:var(--muted)}
"""


def _when(stamp):
    """A Pacific time in words ("Nov 4, 2:30 PM"); None when unknown."""
    try:
        local = stamp.astimezone(console_data_age.PACIFIC) if stamp else None
    except OverflowError:
        return None
    return local and "%s %d, %d:%02d %s" % (local.strftime("%b"), local.day, (local.hour % 12) or 12, local.minute,
                                            "AM" if local.hour < 12 else "PM")


def _says(check):
    code = _token(check.get("reason_code"))
    if code == "mail_poll_recent" and (stamp := _when(_time(check.get("since")))):
        return "The mailbox check last succeeded on %s Pacific time." % stamp.replace(", ", " at ")
    return SAYS.get(code, "We do not have a plain description of this result yet; Technical details has its code.")


def _name(check):
    return NAMES.get(_token(check.get("check")) or "", "Another check")


def _state_words(check):
    """A check the engine counts but that is not set up here reads "Not set up", never "Could not be read"."""
    if _state(check) == "unknown" and (_token(check.get("reason_code")) or "").endswith("_not_configured"):
        return "Not set up"
    return STATE_WORDS[_state(check)]


def _problem(check, extra=None):
    since = _when(_time(check.get("since")))
    head = _state_words(check) + (" since " + since if since else "")
    if check.get("check") == "agency_mail" and since:
        head = "Oldest unfiled message arrived " + since
        if threshold := _when(_time(check.get("escalate_at"))):
            head += ". The red alert starts " + threshold
    return "<li><strong>%s</strong><span>%s. %s</span></li>" % (
        esc(_name(check)), esc(head), esc(_says(check) if extra is None else _with(check, extra)))


def _task_box(checks):
    """The one thing to know: is everything working, and if not, one button to what is not."""
    states = [_state(c) for c in checks if c.get("reason_code") not in OFF]
    off = [_name(c) for c in checks if c.get("reason_code") in OFF]
    stops, warns, unread = (states.count(s) for s in ("stop", "warn", "unknown"))
    button = '<a class="task-primary" href="#problems">See what is wrong</a>'
    if _cannot_tell(checks):
        return ('<section class="task"><h2>We cannot tell</h2><p>We could not read the system checks. This does not '
                "mean everything is fine.</p></section>")
    if stops:
        head, text = "Something has stopped", "%s stopped: %s. The team fixes %s." % (
            _things(stops), _names(checks, "stop"), "it" if stops == 1 else "them")
    elif warns:
        head, text = "Needs a look", "%s %s a look from the team: %s." % (
            _things(warns), "needs" if warns == 1 else "need", _names(checks, "warn"))
    elif unread:
        head, text = "Some checks could not be read", "%s could not be read. This does not mean %s fine." % (
            _things(unread, "check", "checks"), "it is" if unread == 1 else "they are")
    elif off:  # an unconfigured check is never read as working (the page keeps the engine's optional checks visible)
        return ('<section class="task"><h2>Working, but not everything is set up</h2><p>Every check that is set up is '
                "fine. Not set up here: %s.</p></section>" % esc(", ".join(off).lower()))
    else:
        return '<section class="task"><h2>Everything is working</h2><p>Every check is fine.</p></section>'
    # Every row under "What is wrong" is in the box, so "2 things" never sits above three problems (live 12-13).
    if stops and warns:
        text += " %s also %s a look: %s." % (_things(warns), "needs" if warns == 1 else "need", _names(checks, "warn"))
    if (stops or warns) and unread:
        text += " We cannot tell how %d more %s doing: %s." % (
            unread, "thing is" if unread == 1 else "things are", _names(checks, "unknown"))
    return '<section class="task"><h2>%s</h2><p>%s</p>%s</section>' % (esc(head), esc(text), button)


def _things(n, one="thing", many="things"):
    return "%d %s" % (n, one if n == 1 else many)


def _cannot_tell(checks):
    """The system checks could not be read and nothing else has stopped or needs a look: the box says so."""
    return not checks or (any(c is UNREAD for c in checks) and not any(
        _state(c) in ("stop", "warn") for c in checks if c.get("reason_code") not in OFF))


def _names(checks, state):
    """The plain names of the checks in one state, lower case and joined ("a, b and c")."""
    names = [_name(c).lower() for c in checks if _state(c) == state and c.get("reason_code") not in OFF]
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


def _plain_checks(checks, more=()):
    """``more``: (name, words) lines the engine's checks do not give. A working check with the same name says its own
    sentence and then those words once (AGE-3184 live 12-17: "Storage space" and "This console's data" were each
    listed twice, under Working and again under Other checks); the rest stay under Other checks."""
    order = {"stop": 0, "warn": 1, "unknown": 2}
    # When the box already says the system checks could not be read, the list does not say it again (census 12-16).
    said = UNREAD if _cannot_tell(checks) else None
    wrong = sorted((c for c in checks if _state(c) != "ok" and c.get("reason_code") not in OFF and c is not said),
                   key=lambda c: order[_state(c)])  # stable: the engine's order within one state
    fine = [c for c in checks if _state(c) == "ok"]
    off = [c for c in checks if c.get("reason_code") in OFF]
    extra = {name: words for name, words in more if words}
    out = []
    if wrong:
        out.append('<section id="problems"><h2>What is wrong</h2><ul class="checks">%s</ul></section>'
                   % "".join(_problem(c, extra) for c in wrong))
    if fine or off:
        lines = ["<li><strong>%s</strong><span>%s</span></li>" % (esc(_name(c)), esc(_with(c, extra))) for c in fine + off]
        out.append('<details><summary>Working or not set up\u00a0·\u00a0%d</summary><ul class="checks">%s</ul></details>'
                   % (len(fine) + len(off), "".join(lines)))
    if extra:
        out.append("<h2>Other checks</h2><ul class=\"checks\">%s</ul>" % "".join(
            "<li><strong>%s</strong><span>%s</span></li>" % (esc(k), esc(v)) for k, v in extra.items()))
    return "".join(out)


def _with(check, extra):
    """A check's sentence, then the same-named extra line (taken out of ``extra``). Only when the check found this
    console on the newest update and the extra line says that same fact does the extra line replace the short
    sentence; any other result (still being copied, could not compare) keeps the check's own sentence first."""
    words = extra.pop(_name(check), None)
    if words is None:
        return _says(check)
    if check.get("reason_code") == "console_export_current" and (words == LIVE or words.endswith(NEWEST)):
        return words
    return "%s %s" % (_says(check), words)


def _backup_runs(runner):
    """(a run is going, when the last one started, when the last one that ended did, when the timer last fired), or None when
    systemd cannot tell. A restart of the machine leaves NEVER for all but the timer."""
    # The timer first, so that a run that starts between the two questions is seen as going.
    timer = automation.jobs._show(runner, "records-backup-check.timer", ("LoadState", "LastTriggerUSec"))
    service = automation.jobs._show(runner, "records-backup-check.service", (
        "LoadState", "ActiveState", "InactiveExitTimestamp", "InactiveEnterTimestamp"))
    if not service or not timer or service["LoadState"] != "loaded":
        return None
    times = [NEVER if automation.jobs._stamp(text) == "never" else automation._systemd_time(text) for text in (
        service.get("InactiveExitTimestamp"), service.get("InactiveEnterTimestamp"), timer.get("LastTriggerUSec", ""))]
    return None if None in times else (service.get("ActiveState") not in ("inactive", "failed"), *times)


def _left_no_row(runs, at):
    """Did a run fail after the last row, ``at``, without one of its own (Docker did not start, systemd ended it)? None: not
    known. A run's own row is later than its start, whatever systemd says of its end. While the next one is going, only the end
    of the one before is left to compare. The timer alone proves that a run was due, not how it went."""
    if runs is None:
        return None
    going, started, ended, due = runs
    if (ended - SETTLE if going else started) > at:
        return True
    return None if due > at and not (going and due > started - SETTLE) else False


def _backup(directory, now, runner):
    """(check, its age in words, details) from the last daily row in the log of `records backup-daily`. The age is counted
    here, so a job that never ran is a problem too. Only a fresh BACKUP_OK is good, and only when systemd knows of no later run
    without a row. Rows of the one-time import are passed over. A line that is no row hides how a later run went, so an older
    row is never shown in its place."""
    def answer(state, reason, words=None, details=""):
        return dict(check="backup", state=state, reason_code=reason), words, details

    if directory is None:
        return answer("unknown", "backup_alerts_not_configured")
    runs, log = _backup_runs(runner), io.BytesIO()  # systemd first: a run that has ended by now has its row in the log
    try:
        daily_backup.digest(os.path.join(directory, daily_backup.DIGESTS), log)
        for line in reversed(log.getvalue().splitlines()):
            row = json.loads(line)
            if not row.get("imported") and row["code"] != "BACKUP_IMPORTED":
                break
        else:
            return answer("stop", "backup_none")
        code, at = row["code"], _time(row["at"])
        if not BACKUP_CODES.fullmatch(code) or at > now:
            raise ValueError
        words = "%s Pacific time (%s)." % (_when(at).replace(", ", " at "), console_data_age._ago(now - at))
        details = [f"Code: {code}", "Ended: " + _pacific(at)]
        details += [f"{label}: {row[key]}" for key, label in BACKUP_COUNTS if type(row.get(key)) is int]
        if type(left := row.get("skipped", {}).get("outside")) is int:
            details.append(f"Folders left out on purpose: {left}")
        if re.fullmatch("[0-9a-f]{64}", digest := row.get("manifest_sha256", "")):
            details.append("Digest: " + digest[:12])
    except (daily_backup.Unreadable, ValueError, KeyError, TypeError, AttributeError, RecursionError) as error:
        return answer("stop", "backup_none") if str(error) == "missing" else answer("unknown", "backup_log_unreadable")
    lost, details = _left_no_row(runs, at), "; ".join(details)
    reason = ("backup_no_result" if lost else "backup_failed" if code.startswith("BACKUP_FAILED")
              else "backup_gaps" if code == "BACKUP_GAPS" else "backup_stale" if now - at > BACKUP_MAX_AGE
              else "backup_unconfirmed" if lost is None else "backup_ok")
    if reason in ("backup_no_result", "backup_unconfirmed"):  # the row is not known to be that of the last run
        return answer("stop" if lost else "unknown", reason, "The last result is from " + words, "Last row: " + details)
    return answer("ok" if reason == "backup_ok" else "stop", reason, "It ended on " + words, details)


def _plain_space(system, places):
    from . import admin_panel

    if not system:
        return "Storage is not checked on this console."
    parts = []
    for label, path in places:
        usage = admin_panel._load_system(path, timers=())["disk"] if path is not None else None
        parts.append("%s: %s." % (label, "%d%% free" % round(100 * usage["free"] / usage["total"])
                                  if usage and usage.get("total") else "could not be read"))
    return " ".join(parts)


LIVE = "This console shows live data."
NEWEST = " It is the newest update."


def _plain_data(pin, path, now):
    if pin is None:
        return LIVE
    exported = _time(pin.exported_at)
    if exported is None or exported > now:
        return "We could not tell when this console's data was copied."
    # AGE-3184 census 12-16: "(0 hours ago)" here while the page header said "(less than an hour ago)"; both now
    # use the header's words (and whole days after 48 hours).
    text = "This console shows data copied %s (%s)." % (_when(exported), console_data_age._ago(now - exported))
    try:
        reports = console_runs_model.load_history(path, now)["reports"]
    except (OSError, ValueError):
        reports = []
    if not reports:
        return text + " We could not compare it with the newest update."
    start = next((_time(r["started_at"]) for r in reports if r["run_id"] == pin.run_id), None)
    start = start or console_data_age._run_start(pin.run_id) or exported
    if reports[0]["run_id"] == pin.run_id:
        return text + NEWEST
    if datetime.fromisoformat(reports[0]["started_at"]) > start:
        return text + " A newer update has finished since."
    return text + " We could not compare it with the newest update."


def serve(handler):
    if handler.path != "/health":
        return False
    from . import admin_panel, console_oversight  # avoid the layout's route discovery cycle

    options, pin = handler.options, handler.pin
    path = options.get("run_report_path")
    target = console_oversight._target(path)
    runtime = target.parent if target is not None else None
    now = admin_panel.parse_as_of(options.get("as_of"))[0]
    root = Path(options["project"]) / "processing-v1"
    system = options.get("system", True)
    roles = dict(ROLES, records_root="Mounted export") if pin else ROLES
    places = dict(PLACES, records_root="This console's copy") if pin else PLACES
    report, fault = assessment(options, pin, handler.server.analysis_root, now)
    checks = report.get("checks", [])
    backup, ended, details = _backup(handler.server.backup_alerts_dir, now, automation.jobs.runner_of(handler))
    rolled = list(checks or [UNREAD]) + [backup]
    others = (("Backups", ended),
              ("Storage space", _plain_space(system, ((places["runtime"], runtime), (places["records_root"], root)))),
              ("This console's data", _plain_data(pin, path, now)))
    from . import mail_coverage
    mail = next((c for c in checks if c.get("check") == "agency_mail"), None)
    plain = ["<h1>System health</h1>", '<p class="purpose">%s</p>' % esc(PURPOSE), mail_coverage.banner(mail), _task_box(rolled),
             _plain_checks(rolled, others)]
    body = [f"<p><strong>Verdict: {verdict(checks)}</strong></p><h2>Pipeline checks</h2>"]
    body.extend(f"<h3>{_label(c.get('check'))}: {_state(c)}</h3><p>{_reason(c.get('reason_code'))}<br>"
                f"{_details(c, report, roles)}</p>" for c in checks)
    if not checks:
        body.append(f"<p>Health checks: unavailable: {'no checks were returned.' if report else fault}</p>")
    body.extend(("<h2>Open alerts</h2>", _alerts(target), "<h2>Backups</h2>",
                 f"<p>Backup: {backup['state']} ({backup['reason_code']})<br>{esc(details)}</p>",
                 "<h2>Free disk space</h2>",
                 "<ul>" + _disk(roles["runtime"], runtime) + _disk(roles["records_root"], root) + "</ul>" if system
                 else "<p>Disk readings: unavailable: Disk checks are disabled.</p>",
                 "<h2>Console export freshness</h2>", _export(pin, path, now)))
    plain.append('<details class="tech"><summary>Technical details</summary>%s</details>' % "\n".join(body))
    plain.append('<p><a href="/jobs">Jobs</a> · <a href="/runs">Run history</a></p>')
    handler._send(200, console_layout.start("System health", page_style=STYLE, task=True) + "\n".join(plain) + "\n" +
                  console_layout.run_details("<p>Each check is read when this page opens.</p>") + console_layout.END +
                  "\n")
    return True
