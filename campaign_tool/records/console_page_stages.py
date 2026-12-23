"""GET /stages: read-only proof from archived run reports."""
import os
import re
from datetime import datetime
from urllib.parse import parse_qs, quote
from zoneinfo import ZoneInfo

from . import console_layout, console_runs_model as model, golive_stages, run_report
from .console_page_golive import NAMES
from .console_page_runs import UNAVAILABLE
from .outcomes.reading import esc

PATHS = ("/stages",)
NAV = None
COLUMNS = (
    ("stage", "Stage"), ("name", "Name"), ("state", "State"),
    ("last_proven_run", "Last proven run"), ("runs_since_last_proof", "Runs since proof"),
    ("first_warning", "First warning code"), ("last_warning", "Last warning code"),
    ("masked_by", "Masked by"),
)
INTRO = ("<p>Read-only. Proven means the run report metadata qualifies; "
         "it is machine-valid evidence, not semantic acceptance. External stages are not provable from run reports.</p>"
         '<p>Archived run-report proof only. Open the <a href="/golive">Go-live ledger</a> '
         'for combined evidence (qualified rehearsals, attended gates and live records) and the pipeline live count.</p>')
# The CLI includes the directory on archive errors. Only allow named report errors with a basename.
REPORT_ERROR = re.compile(r'''(['"])[^/\\\r\n]+\.json\1: (?:invalid report|unreadable report|duplicate run ID \w+)''')


def _status(text, diagnostic=False):
    style = ' class="diag"' if diagnostic else ''
    return f'<p role="status"{style}>{esc(text)}</p>'


def _unavailable(code):
    return _status(f"Run history: unavailable ({code}): {UNAVAILABLE[code]}.", diagnostic=True)


def _cell(key, value):
    if value is None:
        return "—"
    if key == "last_proven_run":
        return '<a href="/run?id=%s">%s</a>' % (esc(quote(value, safe="")), esc(value))
    return esc(value)


def _table(rows):
    columns = COLUMNS + (("basis", "Basis"),) if any("basis" in row for row in rows) else COLUMNS
    headings = "".join(f'<th scope="col">{esc(label)}</th>' for _, label in columns)
    body = "".join("<tr>" + "".join(f"<td>{_cell(key, row.get(key))}</td>" for key, _ in columns) + "</tr>"
                   for row in rows)
    return ('<div class="scroll" role="region" tabindex="0" aria-label="Stage evidence">'
            '<table style="min-width:60rem"><caption>Stage evidence</caption>'
            f'<thead><tr>{headings}</tr></thead><tbody>{body}</tbody></table></div>')


def _evidence(run_report_path, since_values):
    from .console_oversight import _target  # same resolution as load_history; defer until after registry import

    target = _target(run_report_path)
    if target is None:
        return None, _status("Run history: not configured on this console."), OFF, None
    directory = str(target / "reports")
    fd = model._open_dir(directory)
    if isinstance(fd, str):
        return None, _unavailable(fd), UNREAD, None
    try:
        # The strict reader considers all .json files, not just canonical run filenames.
        try:
            with os.scandir(fd) as entries:
                for count, _ in enumerate((e for e in entries if e.name.endswith(".json")), 1):
                    if count > model.FILE_LIMIT:
                        return None, _unavailable("history_limit"), UNREAD, None
        except OSError:
            return None, _unavailable("reports_unreadable"), UNREAD, None
        # Keep the limit check and strict loader on the same directory, even if its pathname changes.
        reports = golive_stages.load_reports(f"/proc/self/fd/{fd}/.")
    except ValueError as exc:
        message = str(exc)
        if message.endswith(": reports directory unreadable"):
            return None, _unavailable("reports_unreadable"), UNREAD, None
        return None, _status("golive_stages: " + (message if REPORT_ERROR.fullmatch(message) else "invalid report"),
                             diagnostic=True), UNREAD, None
    except OSError:
        return None, _status("golive_stages: bundled run-report schema unreadable", diagnostic=True), UNREAD, None
    finally:
        os.close(fd)

    since = since_values[0] if since_values else None
    if len(since_values) > 1 or (since is not None and since not in {r["run_id"] for r in reports}):
        return None, _status("unknown run"), UNKNOWN, None
    summary = golive_stages.summarize(reports, since)
    window = _status("Warning codes after " + since + "." if since is not None else "Warning codes from all eligible runs.")
    # summarize reads every state from the last real update (test and stub runs never count); name that one by its
    # time, so a newer test run is never taken for it.
    latest = next((report for report in reports if report["run_id"] == summary.get("latest_run")), None)
    return summary["stages"], window + _table(summary["stages"]), None, _when(latest["finished_at"]) if latest else None


# Plain words (AGE-3184): which steps passed their check in the last real update, and why the others did not, in words.
# A passed check is recorded metadata, not proof that results are right (golive_stages: not semantic acceptance).
# Stage numbers, proof states, run ids and warning codes stay in the old table under Technical details.
PURPOSE = "Which records steps passed their check in the last real update. This page only shows checks; it starts nothing."
MEANS = "Passing means the update reported no problem, not that anyone checked the results."
OFF = ("Not set up", "Updates are not recorded on this console.")
UNREAD = ("We cannot tell", "We could not read the updates. This does not mean that nothing works.")
UNKNOWN = ("Update not found", "We could not find the update in this link. Open the page without it to see the newest.")
WHY = {"masked": "An earlier problem in the same update hid it.",
       "not reported": "No real update has checked it yet.",
       golive_stages.NO_RECEIPT: "Updates cannot check this step yet.",
       golive_stages.HISTORICAL_OCR: "Updates only show old page counts, so they cannot check this step."}
PACIFIC = ZoneInfo("America/Los_Angeles")


def _when(stamp):
    """'Jan 1 at 10:07 PM' in Pacific time, for the last real update."""
    try:
        local = datetime.fromisoformat(stamp.replace("Z", "+00:00")).astimezone(PACIFIC)
    except (AttributeError, TypeError, ValueError):
        return None
    return "%s %d at %d:%02d %s" % (local.strftime("%b"), local.day, local.hour % 12 or 12, local.minute,
                                     "AM" if local.hour < 12 else "PM")
STYLE = """
.steps{list-style:none;padding:0;margin:.25rem 0}.steps li{padding:.45rem 0;border-bottom:1px solid var(--line)}
.steps span{display:block;color:var(--muted);font-size:.95rem}.tech{font-size:.9rem;color:var(--muted)}
"""


def _box(head, text, button=""):
    return '<section class="task"><h2>%s</h2><p>%s</p>%s</section>' % (esc(head), esc(text), button)


def _name(row):
    return NAMES.get(row.get("stage"), "Another step")


def _why(row):
    """One sentence under the step's name in the 'Did not pass' list. A step that failed its check in the last real
    update does not say so again under that heading: it says when it last passed, or that it never has."""
    after = row.get("runs_since_last_proof")
    last = " Last passed %d real update%s ago." % (after, "" if after == 1 else "s") if (
        row.get("last_proven_run") and type(after) is int and after > 0) else ""
    if row.get("state") == "not proven":
        return last.strip() or "It has not passed in any real update yet."
    rule = golive_stages.STAGES.get(row.get("stage"))
    if row.get("state") == "not reported" and rule and rule.source in run_report.STAGE_ORDER:  # the last update ran without it
        return "The last real update did not check it." + (last or " It has not passed in any real update yet.")
    return WHY.get(row.get("state"), "It did not pass its check.") + last


def _plain(rows, problem, when=None):
    """One task box (how many checkable steps passed in the last real update, and when that was), then the others,
    each in one sentence. ``when`` names the last real update: a newer test or stub run never counts."""
    if rows is None:
        return _box(*problem)
    checked = [row for row in rows if row.get("state") != golive_stages.EXTERNAL]
    passed = [row for row in checked if row.get("state") == "proven"]
    others = [row for row in checked if row.get("state") != "proven"]
    outside = [row for row in rows if row.get("state") == golive_stages.EXTERNAL]
    update = "the last real update, on %s" % when if when else "the last real update"
    if not checked:
        out = [_box("Nothing to check", "No step can be checked from updates.")]
    elif all(row.get("state") == "not reported" for row in checked):
        out = [_box("No real update yet", "Only test runs are recorded, so no step has passed its check.")]
    elif others:
        out = [_box("%d of %d passed" % (len(passed), len(checked)),
                    "In %s, %d of %d steps passed their check. %s The team looks at the rest."
                    % (update, len(passed), len(checked), MEANS),
                    '<a class="task-primary" href="#unproven">See which did not pass</a>'),
               '<section id="unproven"><h2>Did not pass</h2><ul class="steps">%s</ul></section>' % "".join(
                   "<li><strong>%s</strong><span>%s</span></li>" % (esc(_name(row)), esc(_why(row))) for row in others)]
    else:
        out = [_box("All passed", "In %s, every step that can be checked passed. %s" % (update, MEANS))]
    for title, group in (("Passed", passed), ("Checked outside updates", outside)):
        if group:
            out.append('<details><summary>%s\u00a0·\u00a0%d</summary><ul class="steps">%s</ul></details>' % (
                title, len(group), "".join("<li>%s</li>" % esc(_name(row)) for row in group)))
    return "".join(out)


def serve(handler):
    path, _, query = handler.path.partition("?")
    if path not in PATHS:
        return False
    since = parse_qs(query, keep_blank_values=True).get("since", ())
    rows, tech, problem, when = _evidence(handler.options.get("run_report_path"), since)
    body = ('<h1>Go-live stages</h1><p class="purpose">%s</p>%s<p><a href="/golive">All go-live progress</a></p>'
            '<details class="tech"><summary>Technical details</summary>%s</details>'
            % (esc(PURPOSE), _plain(rows, problem, when), INTRO + tech))
    handler._send(200, console_layout.start("Go-live stages", page_style=STYLE, task=True) + body +
                  console_layout.run_details("<p>Proof is read when this page opens.</p>") + console_layout.END + "\n")
    return True
