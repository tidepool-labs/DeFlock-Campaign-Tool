"""Read-only automation overview: sanitized run metadata, user units and open alarm codes.

No ledger, records, credentials, network or health writers are consulted. The report
is the explicitly configured --run-report, not a guessed project file. A completed
run is historical evidence, never proof that its outputs were accepted or installed.
"""
import json
import os
import re
import stat
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import console_codes as codes, console_jobs as jobs, console_layout, console_page_runs as runs, pipeline_health
from . import console_runs_model, run_report
from .outcomes.reading import esc

# Include missing pilot companion units: absence must remain visible, not all-clear.
COMPANIONS = ("deflockslo-daily-mail.timer", "flock-daily.timer", "inbox-watch.timer",
              "deflock-analysis-cards.timer", "deflock-console-health.timer")
SERVICES = ("records-run.service", "records-console.service", "deflock-console-hosted.service",
            "deflock-admin-tunnel.service")
UNREPORTED = ("Arrival", "OCR", "Facts", "Policy comparison", "Gap proposals", "Follow-up drafts",
              "Findings lane", "Packets", "Console export", "Decisions apply")
CODE = re.compile(r"[a-z][a-z_]{0,63}")
STALE_HOURS = pipeline_health.LIMITS["run_max_hours"]
# Plain words (AGE-3184): what G reads first. Unit names, codes and the full tables stay under Technical details.
PURPOSE = "Whether the jobs that run on their own are working. Nothing here starts, stops or sends anything."
TIMER_PROBLEM = {"failed": "failed last time", "skipped": "was skipped last time because another run was still going",
                 "disabled": "is turned off, so it will not run on its own", "never": "has not run yet",
                 "not_installed": "is not set up", "unknown": "could not be confirmed as working"}
# AGE-3184 (12-15 census): when several jobs share one problem, one line names them all, led by these words (the page
# listed 17 "<job> could not be confirmed as working." lines in a row). One job alone keeps its own sentence.
TIMER_GROUP = {"failed": "Failed last time", "skipped": "Skipped last time because another run was still going",
               "disabled": "Turned off, so they will not run on their own", "never": "Not run yet",
               "unknown": "Could not be confirmed as working"}
SERVICE_STATE = {"RUNNING": "Running", "FAILED": "Stopped with an error", "NOT INSTALLED": "Not set up",
                 "UNKNOWN": "Not known", "INACTIVE": "Not running"}
SERVICE_PROBLEM = {"FAILED": "stopped with an error", "NOT INSTALLED": "is not set up",
                   "UNKNOWN": "could not be checked"}
SERVICE_GROUP = {"FAILED": "Stopped with an error", "UNKNOWN": "Could not be checked", "STOPPED": "Not running"}
REPORT_PROBLEM = {"run_report_not_configured": "This console is not set up to read the last update's report.",
                  "run_report_missing_invalid_or_future": "The last update's report could not be read, so what it did "
                                                          "is not known."}
ALARMS = {"arrival_not_consumed": "New mail has waited more than %d minutes to be processed."
                                  % pipeline_health.LIMITS["arrival_max_minutes"],
          "mail_poll_stale": "Mail has not been fetched recently.",
          "run_report_invalid": "The last update's report is not valid.",
          "run_report_future": "The last update's report has a time in the future.",
          "no_recent_run": "No update has finished in the last %d hours." % STALE_HOURS,
          "repeated_failures": "Several updates in a row have failed.", "latest_run_failed": "The last update failed.",
          "outputs_degraded": "Recent updates could not refresh some lists and pages.",
          "notify_failed": "The summary message could not be sent.",
          "missed_slot": "A scheduled update did not happen.", "schedule_missed": "A scheduled update did not happen.",
          "schedule_gaps": "Some scheduled updates finished with problems.",
          "analysis_stale": "Document analysis has stopped checking in.",
          "analysis_error": "Document analysis reported an error.",
          "console_export_stale": "The data on this console is out of date.",
          "release_links_expired": "Some agency download links have expired.",
          "release_links_expiring": "Some agency download links expire soon.",
          "disk_critical": "The disk is almost full.", "disk_low": "Disk space is running low."}
STYLE = """
.problems{padding-left:1.1rem}.problems li{margin:.45rem 0}.jobs{padding-left:1.1rem}.jobs li{margin:.45rem 0}
.jobs span{color:var(--muted)}.roster{margin:1rem 0}.tech{font-size:.9rem;color:var(--muted)}
"""


def _read(path):
    """Bounded, nonblocking, no-follow metadata read; never open a FIFO or device."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    with os.fdopen(fd, "rb") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise ValueError("not_regular")
        raw = handle.read(pipeline_health.MAX_JSON_BYTES + 1)
    if len(raw) > pipeline_health.MAX_JSON_BYTES:
        raise ValueError("too_large")
    try:
        data = json.loads(raw)
    except RecursionError as exc:  # nesting inside the byte cap can still exhaust the parser
        raise ValueError("metadata_json_depth") from exc
    if not isinstance(data, dict):
        raise ValueError("not_object")
    return data


def report(path, now):
    if not path:
        return {"state": "unknown", "code": "run_report_not_configured", "data": None}
    try:
        data = _read(path)
        run_report.validate_run_report(data)
        finished = pipeline_health._finished(data)
        if finished > now:
            raise ValueError("future")
    except (OSError, ValueError, KeyError, TypeError, OverflowError):
        return {"state": "unknown", "code": "run_report_missing_invalid_or_future", "data": None}
    stale = now - finished > timedelta(hours=STALE_HOURS)
    return {"state": "stale" if stale else "reported", "code": "old_report" if stale else "run_report_valid",
            "data": data}


def alarms(path):
    """Read existing health alarms; missing monitoring is unknown, not zero alarms.

    Cleared health files are excluded. Notify failures have no clearing schema, so
    count their markers separately without claiming they are unresolved health alarms.
    Only a complete scan can supply rows or a marker count.
    """
    result = {"state": "unknown", "rows": [], "notify_markers": 0}
    if not path or Path(path).name != "run-report.json":
        return result
    directory = Path(path).parent / "alerts"
    rows, notify_markers = [], 0
    try:
        if not stat.S_ISDIR(directory.lstat().st_mode):
            return result
        with os.scandir(directory) as entries:
            for index, entry in enumerate(entries):
                if index >= 1000:
                    return result
                if re.fullmatch(r"notify-failed-.*\.json", entry.name):
                    notify_markers += 1
                if not pipeline_health.ALERT_RE.fullmatch(entry.name):
                    continue
                data = _read(entry.path)
                if (data.get("schema") != pipeline_health.ALERT_SCHEMA or data.get("state") not in ("warn", "stop")
                        or not all(isinstance(data.get(k), str) and CODE.fullmatch(data[k])
                                   for k in ("check", "reason_code"))):
                    raise ValueError("invalid_alert")
                if entry.name != "health-%s-%s.json" % (data["check"], data["reason_code"]):
                    raise ValueError("mismatched_alert")
                rows.append((data["check"], data["reason_code"], data["state"]))
    except (OSError, ValueError, TypeError):
        return result
    return {"state": "read", "rows": sorted(rows), "notify_markers": notify_markers}


def _systemd_time(value):
    """A systemd time ("Thu 2026-12-17 14:00:12 PST") as an aware time, or None. Only the console's own zone and UTC
    are read; any other zone is not guessed."""
    found = re.search(r"(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}) ([A-Z]{2,5})$", value or "")
    if not found or found.group(2) not in ("UTC", "PST", "PDT"):
        return None
    zone = timezone.utc if found.group(2) == "UTC" else runs.ZONE
    return datetime.strptime(found.group(1), "%Y-%m-%d %H:%M:%S").replace(tzinfo=zone)


def _health_found(alarm, runner, path):
    """Whether the system health check's "failed" last run only means it found problems (AGE-3184 live 12-17: "System
    health check failed last time." beside the warning it had found). pipeline-health exits 1 for a warning and 3 for
    a stop, and systemd calls that a failure; but a crash also exits 1. So it counts only with proof that this very
    service run finished: the run mark pipeline-health writes last (after its alarms), naming the service's main
    process, the same exit code and a time inside the run, and a saved alarm of that level to show."""
    props = jobs._show(runner, "records-health.service", ("LoadState", "Result", "ExecMainStatus", "ExecMainPID",
                                                         "ExecMainStartTimestamp", "ExecMainExitTimestamp"))
    level = {"1": "warn", "3": "stop"}.get((props or {}).get("ExecMainStatus", ""))
    if not props or props.get("Result") != "exit-code" or level is None or alarm["state"] != "read" or not path:
        return False
    if not any(state == level for _check, _reason, state in alarm["rows"]):
        return False
    start, end = _systemd_time(props.get("ExecMainStartTimestamp")), _systemd_time(props.get("ExecMainExitTimestamp"))
    try:
        mark = _read(Path(path).parent / pipeline_health.RUN_MARK)
    except (OSError, ValueError):
        return False
    runs = mark.get("runs") if isinstance(mark, dict) and mark.get("schema") == pipeline_health.RUN_MARK_SCHEMA else None
    if not isinstance(runs, list) or start is None or end is None:
        return False
    for run in runs:  # the service run's own entry; a by-hand check's entry beside it changes nothing (RETURN c378428f)
        if not (isinstance(run, dict) and type(run.get("pid")) is int and str(run["pid"]) == props.get("ExecMainPID")
                and type(run.get("exit_code")) is int and str(run["exit_code"]) == props["ExecMainStatus"]):
            continue
        try:
            when = datetime.fromisoformat(str(run.get("now")).replace("Z", "+00:00"))
        except ValueError:
            continue
        if when.tzinfo is not None and start <= when < end + timedelta(seconds=1):
            return True
    return False


def _service(unit, runner):
    props = jobs._show(runner, unit, jobs.SERVICE_PROPS + ("UnitFileState", "ActiveEnterTimestamp"))
    row = {"unit": unit, "state": "UNKNOWN", "last": "unknown", "next": "not scheduled (service)",
           "detail": "service state unavailable"}
    if props is None:
        return row
    if props["LoadState"] == "not-found":
        return dict(row, state="NOT INSTALLED", detail="service is missing")
    if props["LoadState"] != "loaded":
        return row
    active = props.get("ActiveState", "unknown")
    result, status = props.get("Result", "unknown"), props.get("ExecMainStatus", "unknown")
    state = "RUNNING" if active == "active" else "FAILED" if active == "failed" else active.upper()
    return dict(row, state=state,
                last=jobs._stamp(props.get("ExecMainExitTimestamp") or props.get("ActiveEnterTimestamp") or ""),
                detail="enabled=%s; result=%s exit=%s; running is not an accepted run" % (
                    props.get("UnitFileState", "unknown"), result, status))


def _archived(path, data, now):
    """Whether /run can open this report: it reads only the reports archive, never run-report.json itself."""
    if not data:
        return False
    history = console_runs_model.load_history(path, now)
    return history["state"] == "ok" and any(r["run_id"] == data["run_id"] for r in history["reports"])


def load(path=None, *, units=None, runner=jobs.system_runner, now=None):
    now = now or datetime.now(timezone.utc)
    units = sorted(set(jobs.discover(extra=COMPANIONS) if units is None else units))
    timers = [jobs.inspect(unit, runner) for unit in units]
    for row in timers:
        if row["state"] == "ok" and row["active"] != "active":
            row.update(state="unknown", detail="last service succeeded but the trigger is not active")
    current = report(path, now)
    alarm = alarms(path)
    settle_health(timers, alarm, runner, path)
    return {"now": now.isoformat(), "report": current, "archived": _archived(path, current["data"], now),
            "alarms": alarm, "timers": timers, "services": [_service(unit, runner) for unit in SERVICES]}


def settle_health(timers, alarm, runner, path):
    """A "failed" System health check that provably finished and saved the warning (or stop) it exited for reads
    "found"."""
    for row in timers:
        if row["unit"] == "records-health.timer" and row["state"] == "failed" and _health_found(alarm, runner, path):
            row.update(state="found", detail="the check ran; its exit code reports the health alarms it saved")


def _table(caption, headers, rows):
    width = ' style="min-width:48rem"' if len(headers) > 3 else ''
    column = ' style="min-width:10rem"' if width else ''
    return ('<div class="scroll" role="region" tabindex="0" aria-label="%s"><table%s><caption>%s</caption>'
            '<thead><tr>%s</tr></thead><tbody>%s</tbody></table></div>') % (
                esc(caption), width, esc(caption), "".join('<th scope="col"%s>%s</th>' % (column, esc(h)) for h in headers),
                "".join("<tr>%s</tr>" % "".join("<td>%s</td>" % esc(v) for v in row) for row in rows))


def _service_line(row):
    update = row["unit"] == "records-run.service"
    idle = update and row["state"] == "INACTIVE"  # it only runs during an update
    # A started update reads "activating" until it ends (one-shot job); it was shown as "Not running" (AGE-3184 12-17).
    state = ("Waits for the next update" if idle else "Running now" if update and row["state"] == "ACTIVATING"
             else SERVICE_STATE.get(row["state"], "Not running"))
    return "<li><strong>%s</strong> · %s</li>" % (esc(jobs.name(row["unit"])), esc(state))


def _service_problem(row):
    if row["state"] in ("UNKNOWN", "FAILED", "NOT INSTALLED"):
        return "%s %s." % (jobs.name(row["unit"]), SERVICE_PROBLEM[row["state"]])
    if row["unit"] != "records-run.service" and row["state"] != "RUNNING":  # the update job is idle between runs
        return "%s is not running." % jobs.name(row["unit"])
    return None


def _service_kind(row):
    """Which shared line a service's problem joins (SERVICE_GROUP), or None: running, idle update job, or not set up
    (that has its own "Not set up" sentence)."""
    if row["state"] == "NOT INSTALLED" or _service_problem(row) is None:
        return None
    return row["state"] if row["state"] in ("UNKNOWN", "FAILED") else "STOPPED"


def _grouped(rows, kind, single, lead):
    """One sentence per problem kind, in the order first seen: a kind one row has keeps that row's own sentence;
    a kind several rows share is one "<lead>: A, B and C." line."""
    groups = {}
    for row in rows:
        key = kind(row)
        if key is not None:
            groups.setdefault(key, []).append(row)
    return [single(group[0]) if len(group) == 1 else "%s: %s." % (lead[key], _and([jobs.name(r["unit"]) for r in group]))
            for key, group in groups.items()]


def _alarm(check, reason, state):
    text = ALARMS.get(reason) or ("A health check about %s %s." % (
        console_layout.words(check).lower(), "stopped the system" if state == "stop" else "raised a warning"))
    return text + (" This stops the system until it is fixed." if state == "stop" and reason in ALARMS else "")


def _and(names):
    return names[0] if len(names) == 1 else "%s and %s" % (", ".join(names[:-1]), names[-1])


def problems(model):
    """Each thing that is not working, one plain sentence each, in the order the old table listed them. Jobs and
    services that are not set up share one "Not set up: ..." sentence after the other job problems (the live page gave
    each of 10 its own line); jobs or services that share any other problem share one line too (12-15: 17 jobs each
    "could not be confirmed as working"); a warning that the same step's "waiting for you" line already explains is said
    once, by that line."""
    rep, alarm = model["report"], model["alarms"]
    data = rep["data"]
    out = []
    if rep["state"] == "unknown":
        out.append(REPORT_PROBLEM.get(rep["code"], REPORT_PROBLEM["run_report_missing_invalid_or_future"]))
    elif rep["state"] == "stale":
        out.append("No update has finished in the last %d hours." % STALE_HOURS)
    missing = [jobs.name(r["unit"]) for r in model["timers"] if r["state"] == "not_installed"]
    missing += [jobs.name(r["unit"]) for r in model["services"] if r["state"] == "NOT INSTALLED"]
    out += _grouped(model["timers"],
                    lambda r: r["state"] if r["state"] not in ("ok", "not_installed", "found", "running") else None,
                    lambda r: "%s %s." % (jobs.name(r["unit"]), TIMER_PROBLEM[r["state"]]), TIMER_GROUP)
    out += _grouped(model["services"], _service_kind, _service_problem, SERVICE_GROUP)
    if missing:
        out.append("%s is not set up." % missing[0] if len(missing) == 1 else "Not set up: %s." % _and(missing))
    if data:
        upstream = 0
        # Only action and blocking notes wait for G, as on the update page (console_page_run); an information note
        # ("No backup was needed ...") is not a thing to do and does not replace its step's warning line. A note with no
        # severity (the schema requires one) is kept as waiting, as before.
        todo = [item for item in data["needs_g"] if item.get("severity", "action") in ("action", "blocking")]
        waiting = {(item["stage"], item["code"]) for item in todo}
        for stage in data["stages"]:
            if stage["status"] == "warn" and (stage["name"], stage["error_code"]) in waiting:
                continue  # its "N waiting for you in ..." line below gives the same reason with the count
            if stage["status"] in ("fail", "warn"):
                out.append("In the last update, %s %s: %s" % (
                    runs.step(stage["name"]), "failed" if stage["status"] == "fail" else "had a warning",
                    codes.plain(stage["error_code"]) if stage["error_code"] else "no reason was given."))
            elif stage["status"] == "skipped" and stage["error_code"] == "UPSTREAM_FAILED":
                upstream += 1  # only skips caused by an earlier failure fold into one line
            elif stage["status"] == "skipped":
                out.append("In the last update, %s was skipped: %s" % (
                    runs.step(stage["name"]), codes.plain(stage["error_code"]) if stage["error_code"]
                    else "no reason was given."))
        if upstream:
            out.append("In the last update, %d later step%s did not run." % (upstream, "" if upstream == 1 else "s"))
        # AGE-3184 live 12-15: "121 waiting for you in finding what is new: Some emails could not be added to our
        # records." and the same line again for adding new records. The same count and reason in several steps is
        # one line naming each step, in the order first seen.
        same = {}
        for item in todo:
            steps = same.setdefault((item["count"], item["code"]), [])
            if runs.step(item["stage"]) not in steps:
                steps.append(runs.step(item["stage"]))
        for (count, code), steps in same.items():
            out.append("%s waiting for you in %s: %s" % (count, _and(steps), codes.plain(code)))
    if alarm["state"] != "read":
        out.append("Saved health warnings could not be read, so some problems may not show here.")
    out += [_alarm(*row) for row in alarm["rows"]]
    if alarm["notify_markers"]:
        count = alarm["notify_markers"]
        out.append("The summary message could not be sent %s before. It may be fixed now." % (
            "once" if count == 1 else "%d times" % count))
    return out


def _task(model, found):
    data = model["report"]["data"]
    title = "Everything is working" if not found else "%d thing%s need%s a look" % (
        len(found), "" if len(found) == 1 else "s", "s" if len(found) == 1 else "")
    checked = "Checked %s." % runs.when(datetime.fromisoformat(model["now"]).astimezone(runs.ZONE))
    if data:
        line = "Last update: %s · %s" % (runs.when(runs.start_time(data)), runs.summary(data))
        # /run reads only the saved list of updates; a link to a report not in it would lead nowhere.
        button = ('<a class="task-primary" href="%s">See the last update</a>' % runs._url(data) if model.get("archived")
                  else "<p>The full details of this update are not saved on this console yet.</p>")
    else:
        line, button = "The last update could not be read.", '<a class="task-primary" href="/runs">See all updates</a>'
    return '<section class="task"><h2>%s</h2><p>%s</p><p>%s</p>%s</section>' % (
        esc(title), esc(line), esc(checked), button)


def render(model):
    found = problems(model)
    body = ["<h1>Automation</h1>", '<p class="purpose">%s</p>' % esc(PURPOSE), _task(model, found)]
    if found:
        body.append('<h2>What needs a look</h2><ul class="problems">%s</ul>' % "".join(
            "<li>%s</li>" % esc(text) for text in found))
    else:
        body.append("<p>Nothing wrong was found in what could be checked.</p>")
    body.append('<details class="roster"><summary>All automatic jobs (%d)</summary><ul class="jobs">%s</ul>'
                '<h2>Services that stay on</h2><ul class="jobs">%s</ul></details>' % (
                    len(model["timers"]), "".join(map(jobs.job_line, sorted(model["timers"], key=lambda r: jobs.name(r["unit"])))),
                    "".join(map(_service_line, model["services"]))))
    body.append('<details class="tech"><summary>Technical details</summary>%s</details>' % "\n".join(_technical(model)))
    return (console_layout.start("Automation", "Automation", page_style=STYLE, task=True) + "\n".join(body) + "\n" +
            console_layout.run_details("") + console_layout.END + "\n")


def _technical(model):
    """The full evidence as the page showed it before AGE-3184: codes, unit names, tables and caveats."""
    rep, alarm = model["report"], model["alarms"]
    data = rep["data"]
    out = ['<p>Read-only. Nothing here runs, retries, starts, stops, sends or publishes. '
           'Reported success is machine-valid and review-required, not semantic acceptance.</p>',
           '<p>Checked %s. Run metadata and systemd are separate sources; an export may be older.</p>' % esc(model["now"])]
    out.append('<h2>Open alarms and gaps</h2>')
    problems = [("Run report", rep["code"])] if rep["state"] != "reported" else []
    for row in model["timers"]:
        if row["state"] != "ok":
            problems.append((row["unit"], jobs.SHOWN[row["state"]] + ": " + row["detail"]))
    for row in model["services"]:
        if (row["state"] in ("UNKNOWN", "FAILED", "NOT INSTALLED")
                or row["unit"] != "records-run.service" and row["state"] != "RUNNING"):
            problems.append((row["unit"], row["state"]))
    if data:
        problems += [(s["name"], s["error_code"] or s["status"]) for s in data["stages"] if s["status"] != "ok"]
        problems += [(g["stage"], "%s (needs G); count=%s" % (g["code"], g["count"])) for g in data["needs_g"]]
    out.append('<p>Saved health alarms: %s. This is not an all-clear: a stopped monitor cannot refresh alarms.</p>' %
               (str(len(alarm["rows"])) if alarm["state"] == "read" else "UNKNOWN (missing or unreadable)"))
    problems += [(check, reason + " (" + state + ")") for check, reason, state in alarm["rows"]]
    if alarm["notify_markers"]:
        problems.append(("Notify failure markers", str(alarm["notify_markers"]) + " (historical; resolution unknown)"))
    out.append(_table("Alarm codes and evidence gaps", ("Source", "Problem"), problems) if problems else
               '<p>No problems in the available sources. This does not prove all automation is running.</p>')
    out.append('<h2>Stages</h2><p>Wide tables scroll sideways inside their labelled regions (touch or keyboard).</p>')
    if data:
        out.append('<p>Configured report: run %s; overall %s; finished %s. %s</p>' % (
            esc(data["run_id"]), esc(data["overall_status"]), esc(data["finished_at"]),
            'STALE: older than %s hours; historical evidence only.' % STALE_HOURS if rep["state"] == "stale" else
            'Report age is within %s hours; this is not a schedule guarantee.' % STALE_HOURS))
    else:
        out.append('<p>Run report unavailable. Stage results and last run are UNKNOWN.</p>')
    pipeline_timer = next((r for r in model["timers"] if r["unit"] == "records-run.timer"), None)
    next_run = (pipeline_timer["next_run"] if pipeline_timer and pipeline_timer["enabled"] in jobs.ENABLED_OK
                and pipeline_timer["active"] == "active" else "unknown")
    out.append('<p>Stage last run means the containing run finished at that time; individual stage timestamps are not '
               'recorded. Next run is the next pipeline opportunity, not a promise that a held or skipped stage will run.</p>')
    stages = {s["name"]: s for s in data["stages"]} if data else {}
    rows = []
    for name in stages or run_report.STAGE_ORDER:  # the report's own list: eight stages or six
        stage = stages.get(name)
        rows.append((name, stage["status"] + (" (historical)" if rep["state"] == "stale" else "") if stage else "UNKNOWN",
                     data["finished_at"] if stage and stage["status"] != "skipped" else "unknown / not run",
                     next_run, stage["error_code"] or "none reported" if stage else "no stage evidence",
                     "; ".join("%s=%s" % item for item in stage["counts"].items()) if stage else "unknown"))
    # Do not turn outputs=ok into invented evidence for unreported substeps.
    rows += [(name, "UNKNOWN (not separately reported)", "unknown", "unknown", "not proved by outputs=ok", "unknown")
             for name in UNREPORTED]
    out.append(_table("Stage evidence", ("Stage", "State", "Last run (UTC)", "Next opportunity", "Code / gap", "Counts"), rows))
    if data and "ocr" in data:
        out.append('<p>OCR counters (not proof of acceptance): %s.</p>' % esc(
            "; ".join("%s=%s" % item for item in sorted(data["ocr"].items()))))
    out.append('<h2>Timers and arrival trigger</h2><p>Unit names include shipped templates and expected pilot companions. '
               'Not installed is a gap, not a pass. Timer success refers only to its last completed service execution.</p>')
    out.append(_table("User units (systemctl --user show)", ("Unit", "State", "Installed / enabled / active", "Last trigger", "Next run", "Result"),
                      [(r["unit"], jobs.SHOWN[r["state"]], r["installed"] + " / " + r["enabled"] + " / " + r["active"],
                        r["last_trigger"], r["next_run"], r["last_result"] + "; " + r["detail"]) for r in model["timers"]]))
    out.append('<h2>Companion services</h2>')
    out.append(_table("Service lifecycle (not stage acceptance)", ("Unit", "State", "Last exit / activation", "Next run", "Detail"),
                      [(r["unit"], r["state"], r["last"], r["next"], r["detail"]) for r in model["services"]]))
    return out


def serve(handler):
    if handler.path != "/automation":
        return False
    options = handler.options
    hooks = getattr(handler.server, "jobs_hooks", {})
    runner = hooks.get("runner") or (jobs.system_runner if options.get("system", True) else jobs._disabled)
    units = jobs.discover(extra=(*COMPANIONS, *options.get("timers", ())))
    handler._send(200, render(load(options.get("run_report_path"), units=units, runner=runner)))
    return True
