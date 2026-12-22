"""Read-only Jobs screen (``/jobs``) for the private loopback console.

Lists every scheduled job the deploy/ unit files define, with what systemd reports about it. Only
``systemctl --user show`` is run; nothing is started, stopped, enabled or changed. Missing, skipped,
held or unknown is never shown as passed: only an installed, enabled timer-driven unit whose service has a
recorded completed execution (``ExecMainExitTimestamp``) reporting ``Result=success`` with exit status 0 is "ok".
Path (arrival) units are never "ok": the wrapper exits 0 both when work ran and when the overlap lock was held
and the arrival was only queued, so exit 0 does not prove it was processed.

The job list is discovered from ``deploy/**/*.timer|*.path`` (``.in`` templates included), so another
geography that ships its own units needs no code change. Extra units may be added with the console's
``--timer-unit`` option. Schedules are read from systemd at run time, never from this module.

The optional GitHub Actions section needs a read-only token from ``DEFLOCK_GITHUB_READ_TOKEN`` or an
owner-only file named by ``DEFLOCK_GITHUB_READ_TOKEN_FILE``, and the repository slug from
``DEFLOCK_GITHUB_REPO`` (``owner/name``). Without them it says "not configured". The token is never shown.
"""
import json
import os
import re
import stat
import subprocess
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from . import console_layout
from .console_page_runs import ZONE, listed, when
from .outcomes.reading import esc

DEPLOY_ROOT = Path(__file__).resolve().parents[2] / "deploy"
UNIT_SUFFIXES = (".timer", ".path")
UNIT_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.@-]{0,100}\.(timer|path)")
SERVICE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.@-]{0,100}\.service")
PROPS = ("LoadState", "UnitFileState", "ActiveState", "Unit", "LastTriggerUSec", "NextElapseUSecRealtime",
         "NextElapseUSecMonotonic")
SERVICE_PROPS = ("LoadState", "ActiveState", "Result", "ExecMainStatus", "ExecMainExitTimestamp")
ENABLED_OK = frozenset({"enabled", "enabled-runtime", "static", "generated", "alias"})
TOKEN_ENV, TOKEN_FILE_ENV, REPO_ENV, FLOWS_ENV = (
    "DEFLOCK_GITHUB_READ_TOKEN", "DEFLOCK_GITHUB_READ_TOKEN_FILE", "DEFLOCK_GITHUB_REPO",
    "DEFLOCK_GITHUB_WORKFLOWS")
DEFAULT_WORKFLOWS = ("check", "camera-source-review", "production")
REPO_SLUG = re.compile(r"[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}")
MAX_TOKEN = 4096
SHOWN = {"ok": "ok", "failed": "FAILED", "skipped": "SKIPPED (not a pass)", "disabled": "DISABLED",
         "never": "installed, never run", "not_installed": "NOT INSTALLED", "unknown": "UNKNOWN (not a pass)",
         "found": "ran; found problems (see the saved health alarms)", "running": "RUNNING NOW (not a pass)"}
# Plain words (AGE-3184), shared with /automation: a plain name per unit, a state in words, a time as G reads it.
NAMES = {"records-run.timer": "Scheduled update", "records-run.service": "Update job",
         "records-arrival.path": "New mail trigger", "records-analysis.timer": "Document analysis",
         "records-health.timer": "System health check", "records-console-check.timer": "Console health check",
         "records-backup-check.timer": "Records backup", "records-console.service": "This console",
         "deflock-console-hosted.service": "Online console", "deflock-admin-tunnel.service": "Online console connection",
         "deflock-backup.timer": "Daily backup", "deflock-deadlines.timer": "Deadline check",
         "deflock-reconcile.timer": "Matching records to requests", "deflock-run-report-review.timer": "Update review",
         "deflock-site-build.timer": "Website build", "deflock-stale-check.timer": "Old data check",
         "deflockslo-daily-mail.timer": "Mail check", "flock-daily.timer": "Daily campaign tasks",
         "inbox-watch.timer": "Inbox watch", "deflock-analysis-cards.timer": "Analysis summaries",
         "deflock-console-health.timer": "Online console health check"}
JOB_STATE = {"ok": "Worked last time", "failed": "Failed last time", "skipped": "Skipped last time",
             "disabled": "Turned off", "never": "Has not run yet", "not_installed": "Not set up",
             "unknown": "Not confirmed", "found": "Worked last time and found something to look at",
             "running": "Running now"}
SYSTEMD_TIME = re.compile(r"(\d{4})-(\d{2})-(\d{2}) (\d{2}):(\d{2})")
PURPOSE = "Each job that runs on its own, and how it went last time. Nothing here starts or stops a job."
STYLE = """
.jobs{padding-left:1.1rem}.jobs li{margin:.45rem 0}.jobs span{color:var(--muted)}.tech{font-size:.9rem;color:var(--muted)}
"""


def discover(deploy_root=DEPLOY_ROOT, extra=()):
    """Sorted unique trigger-unit names from unit files under deploy/, plus any explicit extras."""
    names = set()
    try:
        for path in Path(deploy_root).rglob("*"):
            name = path.name[:-3] if path.name.endswith(".in") else path.name
            if name.endswith(UNIT_SUFFIXES) and UNIT_NAME.fullmatch(name) and path.is_file():
                names.add(name)
    except OSError:
        pass
    names.update(unit for unit in extra if UNIT_NAME.fullmatch(unit))
    return sorted(names)


def system_runner(args):
    """Run a read-only systemctl command; returns (returncode, stdout). Raises OSError if unavailable."""
    done = subprocess.run(["systemctl", "--user", *args], capture_output=True, text=True, timeout=5)
    return done.returncode, done.stdout


def runner_of(handler):
    """How this console asks systemd: a test's stand-in, systemctl, or with --no-system not at all."""
    return getattr(handler.server, "jobs_hooks", {}).get("runner") or (
        system_runner if handler.server.options.get("system", True) else _disabled)


def _show(runner, unit, props):
    """Parsed property dict, or None when systemctl is unavailable or its output is not usable."""
    try:
        code, out = runner(["show", unit, "--no-pager", "--property=" + ",".join(props)])
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    if isinstance(code, bool) or not isinstance(code, int) or code != 0:
        return None  # a failed query's stdout is never trusted
    if not isinstance(out, str):
        return None
    found = {}
    for line in out.splitlines():
        key, sep, value = line.partition("=")
        if sep and key in props:
            found[key] = value.strip()
    return found if "LoadState" in found else None


def _stamp(value):
    return "never" if value in ("", "n/a", "0") else value


def _next_run(props):
    for key in ("NextElapseUSecRealtime", "NextElapseUSecMonotonic"):
        value = props.get(key)
        if value and _stamp(value) != "never":
            return value if key.endswith("Realtime") else "monotonic deadline since boot: " + value
    return "unknown (no next trigger reported)" if "LastTriggerUSec" in props else "n/a (event driven)"


def inspect(unit, runner=system_runner):
    """One job row. ``state`` is a key of SHOWN; only ``ok`` may be rendered as passing."""
    row = {"unit": unit, "state": "unknown", "installed": "unknown", "enabled": "unknown", "last_trigger": "unknown",
           "last_result": "unknown", "next_run": "unknown", "active": "unknown",
           "detail": "systemctl unavailable or output not understood"}
    props = _show(runner, unit, PROPS)
    if props is None:
        return row
    if props["LoadState"] == "not-found":
        return dict(row, state="not_installed", installed="no", enabled="no", last_trigger="n/a", last_result="n/a",
                    next_run="n/a", detail="unit file is not installed for this user")
    if props["LoadState"] != "loaded":
        return dict(row, detail="load state %s" % props["LoadState"][:40])
    row.update(installed="yes", enabled=props.get("UnitFileState") or "unknown", active=props.get("ActiveState") or "unknown",
               last_trigger=_stamp(props["LastTriggerUSec"]) if "LastTriggerUSec" in props else "n/a (path unit)",
               next_run=_next_run(props))
    service = props.get("Unit") or ""
    if not SERVICE_NAME.fullmatch(service):
        service = unit.rsplit(".", 1)[0] + ".service"
    svc = _show(runner, service, SERVICE_PROPS)
    if svc is None or svc["LoadState"] != "loaded":
        return dict(row, detail="triggered service state not readable")
    result, status = svc.get("Result", ""), svc.get("ExecMainStatus", "")
    row["last_result"] = "result=%s exit=%s" % (result or "unknown", status or "unknown")
    if row["enabled"] not in ENABLED_OK:
        return dict(row, state="disabled", detail="installed but not enabled; it will not run on its own")
    if status == "73":
        return dict(row, state="skipped", detail="exit 73: a held lock skipped the slot")
    if "failed" in (props.get("ActiveState"), svc.get("ActiveState")) or result not in ("", "success"):
        return dict(row, state="failed", detail="last run failed (result %s, exit %s)" % (result[:40] or "unknown", status[:10] or "unknown"))
    # AGE-3184 live 12-17 14:24: while an update ran, systemd had cleared its finish time, so the job read "Has not
    # run yet" (and Automation listed it as a problem). A started one-shot job reads "activating" until it ends.
    if svc.get("ActiveState") == "activating":
        if props.get("ActiveState") != "active":  # started by hand while its timer is stopped: not a working schedule
            return dict(row, detail="running now, but the timer is not active, so it will not start on its own")
        return dict(row, state="running", detail="running now; it has not finished yet")
    if "ExecMainExitTimestamp" not in svc:
        return dict(row, detail="no completed-execution evidence reported")
    if _stamp(svc["ExecMainExitTimestamp"]) == "never":
        return dict(row, state="never", detail="no completed run recorded yet")
    if result != "success" or status != "0":
        return dict(row, detail="no complete result recorded")
    if "LastTriggerUSec" not in props:
        return dict(row, detail="exit 0 does not prove the arrival was processed: a held overlap lock queues it "
                                "and also exits 0")
    if row["last_trigger"] == "never":
        return dict(row, state="never", detail="no run recorded yet")
    return dict(row, state="ok", detail="last run succeeded")


def name(unit):
    return NAMES.get(unit) or console_layout.words(unit.rsplit(".", 1)[0])


def moment(value):
    """A systemd time ("Sat 2026-11-07 03:00:12 PST", the host's own clock) as G reads it; "" when there is none."""
    found = SYSTEMD_TIME.search(value or "")
    if found:
        year, month, day, hour, minute = map(int, found.groups())
        return when(datetime(year, month, day, hour, minute))
    return "never" if value == "never" else ""


def job_line(row):
    """One job as G reads it: its plain name, its state in words, and when it last ran and runs next."""
    facts = []
    if row["last_trigger"] == "n/a (path unit)":
        facts.append("Runs when something arrives")
    else:
        last, upcoming = moment(row["last_trigger"]), moment(row["next_run"])
        facts += (["Last ran " + last] if last else []) + (["Next " + upcoming] if upcoming else [])
    return "<li><strong>%s</strong> · %s%s</li>" % (
        esc(name(row["unit"])), esc(JOB_STATE[row["state"]]),
        "<br><span>%s</span>" % esc(" · ".join(facts)) if facts else "")


def load_token(environ=None):
    """(token or None, reason). The token is never rendered."""
    environ = os.environ if environ is None else environ
    token = environ.get(TOKEN_ENV, "").strip()
    if token:
        return token, ""
    path = environ.get(TOKEN_FILE_ENV, "").strip()
    if not path:
        return None, "not configured"
    try:
        info = os.lstat(path)
        if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077 or info.st_size > MAX_TOKEN:
            return None, "not configured (token file must be a regular owner-only file)"
        with open(path, encoding="utf-8") as handle:
            token = handle.read(MAX_TOKEN).strip()
    except (OSError, UnicodeError):
        return None, "not configured (token file unreadable)"
    return (token, "") if token else (None, "not configured (token file empty)")


def default_fetch(repo, token):
    """Latest workflow runs as parsed JSON. The only network call; tests inject a fake."""
    request = urllib.request.Request(
        "https://api.github.com/repos/%s/actions/runs?per_page=50" % repo,
        headers={"Authorization": "Bearer " + token, "Accept": "application/vnd.github+json",
                 "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "deflock-console-jobs"})
    with urllib.request.urlopen(request, timeout=5) as response:
        return json.loads(response.read(2 * 1024 * 1024))


def github_runs(environ=None, fetch=default_fetch):
    """{'state': 'not_configured'|'unavailable'|'ok', 'reason': str, 'rows': [...]}."""
    environ = os.environ if environ is None else environ
    token, reason = load_token(environ)
    repo = environ.get(REPO_ENV, "").strip()
    if token is None:
        return {"state": "not_configured", "rows": [], "reason": reason}
    if not REPO_SLUG.fullmatch(repo):
        return {"state": "not_configured", "rows": [], "reason": "not configured (set %s to owner/name)" % REPO_ENV}
    flows = tuple(w.strip() for w in environ.get(FLOWS_ENV, "").split(",") if w.strip()) or DEFAULT_WORKFLOWS
    try:
        latest = {}
        for run in fetch(repo, token)["workflow_runs"]:
            latest.setdefault(str(run.get("name", "")), run)  # newest first
    except Exception:  # network, auth, shape: a category only, never the detail
        return {"state": "unavailable", "rows": [], "reason": "GitHub unavailable or response not understood"}
    rows = []
    for flow in flows:
        run = latest.get(flow)
        if run is None:
            rows.append({"workflow": flow, "state": "unknown", "text": "no run found", "when": ""})
            continue
        concluded = str(run.get("conclusion") or run.get("status") or "unknown")
        rows.append({"workflow": flow, "state": "ok" if concluded == "success" else
                     "failed" if concluded == "failure" else "unknown",
                     "text": concluded, "when": str(run.get("updated_at") or "unknown")})
    return {"state": "ok", "rows": rows, "reason": ""}


def _check_line(row):
    state = {"ok": "Passed", "failed": "Failed"}.get(row["state"], "Not known")
    stamp = ""
    try:
        stamp = "Last checked " + when(datetime.strptime(row["when"], "%Y-%m-%dT%H:%M:%SZ")
                                       .replace(tzinfo=timezone.utc).astimezone(ZONE))
    except ValueError:
        stamp = "No check found" if row["text"] == "no run found" else ""
    return "<li><strong>%s</strong> · %s%s</li>" % (
        esc(console_layout.words(row["workflow"])), esc(state), "<br><span>%s</span>" % esc(stamp) if stamp else "")


def render(units, runner=system_runner, github=None, run_report_path=None):
    rows = [inspect(unit, runner) for unit in units]
    if run_report_path:  # the same health alarms /automation reads (imported here: that module imports this one)
        from . import console_automation
        console_automation.settle_health(rows, console_automation.alarms(run_report_path), runner, run_report_path)
    github = github or {"state": "not_configured", "rows": [], "reason": "not configured"}
    # AGE-3184 live census 12-15: six of the eight lines that needed a look read "... · Not set up", one line each.
    # Two or more jobs that are not set up share one line and count as one thing to look at; one keeps its own line.
    # A job running now under an active timer is not a thing to look at (12-17), and it is never shown as passed.
    # A health check that found a problem worked; the problem itself is on Automation.
    settled = ("ok", "running", "found")
    missing = [row for row in rows if row["state"] == "not_installed"]
    grouped = len(missing) > 1
    problems = sum(row["state"] not in settled for row in rows) - (len(missing) - 1 if grouped else 0) + (
        sum(row["state"] != "ok" for row in github["rows"]) if github["state"] == "ok" else github["state"] != "not_configured")
    running = sum(row["state"] == "running" for row in rows)
    if not units:
        title = "The job list could not be found"
    elif not problems and running:  # RETURN 3acd3f6d: a running job has not finished, so it never reads as worked
        title = "Nothing needs you. %s running now." % ("One job is" if running == 1 else "%d jobs are" % running)
    elif not problems:
        title = "Every job worked last time"
    else:
        title = "%d thing%s need%s a look" % (problems, "" if problems == 1 else "s", "s" if problems == 1 else "")
    body = ["<h1>Jobs</h1>", '<p class="purpose">%s</p>' % esc(PURPOSE),
            '<section class="task"><h2>%s</h2>%s</section>' % (esc(title), "<p>Jobs that need a look are listed first.</p>"
                                                                if any(row["state"] not in settled for row in rows) else "")]
    if units:
        ordered = sorted(rows, key=lambda row: (row["state"] in settled, name(row["unit"])))  # problems first
        lines = [job_line(row) for row in ordered if not (grouped and row["state"] == "not_installed")]
        if grouped:  # after the other problems, before the jobs that worked
            lines.insert(sum(row["state"] not in settled + ("not_installed",) for row in rows),
                         "<li><strong>Not set up</strong> · %s</li>" % esc(listed(sorted(name(r["unit"]) for r in missing))))
        body.append('<ul class="jobs">%s</ul>' % "".join(lines))
    body.append("<h2>Website and code checks</h2>")
    if github["state"] == "ok":
        body.append('<ul class="jobs">%s</ul>' % "".join(map(_check_line, github["rows"])))
    else:
        body.append("<p>%s</p>" % ("Not set up on this console." if github["state"] == "not_configured" else
                                   "These could not be checked right now."))
    body.append('<details class="tech"><summary>Technical details</summary>%s</details>' % "\n".join(_technical(rows, units, github)))
    return (console_layout.start("Jobs", None, page_style=STYLE, task=True) + "\n".join(body) + "\n" +
            console_layout.run_details("") + console_layout.END + "\n")


def _technical(rows, units, github):
    """The page as it read before AGE-3184: unit names, systemd states and details, the online checks table."""
    out = ["<p>Read-only. Shows what systemd reports for each scheduled job; nothing here starts, "
           "stops or changes a job. Missing, skipped, held or unknown is never shown as passed.</p>"]
    if not units:
        out.append('<p class="diag" role="status">No unit files found under deploy/: job list unknown.</p>')
    else:
        out.append('<div class="scroll" role="region" tabindex="0" aria-label="Jobs"><table style="min-width:48rem">'
                   "<thead><tr><th>Job</th><th>State</th><th>Installed</th><th>Enabled</th>"
                   "<th>Last trigger</th><th>Last result</th><th>Next run</th></tr></thead><tbody>")
        for row in rows:
            cls = "" if row["state"] == "ok" else ' class="overdue"' if row["state"] == "failed" else ' class="muted"'
            out.append("<tr><td><code>%s</code></td><td%s>%s<br><small>%s</small></td><td>%s</td><td>%s</td>"
                       "<td>%s</td><td>%s</td><td>%s</td></tr>" % (
                           esc(row["unit"]), cls, esc(SHOWN[row["state"]]), esc(row["detail"]), esc(row["installed"]),
                           esc(row["enabled"]), esc(row["last_trigger"]), esc(row["last_result"]), esc(row["next_run"])))
        out.append("</tbody></table></div>")
    out.append("<h2>GitHub Actions</h2>")
    if github["state"] != "ok":
        out.append("<p>GitHub Actions: %s.</p>" % esc(github["reason"]))
    else:
        out.append("<table><thead><tr><th>Workflow</th><th>Latest run</th><th>Updated</th></tr></thead><tbody>")
        for row in github["rows"]:
            text = "passed" if row["state"] == "ok" else ("FAILED" if row["state"] == "failed" else
                                                          "UNKNOWN (not a pass): " + row["text"])
            out.append("<tr><td>%s</td><td>%s</td><td>%s</td></tr>" % (esc(row["workflow"]), esc(text), esc(row["when"])))
        out.append("</tbody></table>")
    return out


def _disabled(args):
    raise OSError("system checks disabled")


def serve(handler):
    if handler.path != "/jobs":
        return False
    hooks = getattr(handler.server, "jobs_hooks", {})
    options = handler.server.options
    github = github_runs(hooks.get("environ"), hooks.get("github_fetch", default_fetch))
    handler._send(200, render(discover(extra=options.get("timers", ())), runner_of(handler), github, options.get("run_report_path")))
    return True
