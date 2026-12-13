"""GET /stages: read-only proof from archived run reports."""
import os
import re
from urllib.parse import parse_qs, quote

from . import console_layout, console_runs_model as model, golive_stages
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
        return None, _status("Run history: not configured on this console."), OFF
    directory = str(target / "reports")
    fd = model._open_dir(directory)
    if isinstance(fd, str):
        return None, _unavailable(fd), UNREAD
    try:
        # The strict reader considers all .json files, not just canonical run filenames.
        try:
            with os.scandir(fd) as entries:
                for count, _ in enumerate((e for e in entries if e.name.endswith(".json")), 1):
                    if count > model.FILE_LIMIT:
                        return None, _unavailable("history_limit"), UNREAD
        except OSError:
            return None, _unavailable("reports_unreadable"), UNREAD
        # Keep the limit check and strict loader on the same directory, even if its pathname changes.
        reports = golive_stages.load_reports(f"/proc/self/fd/{fd}/.")
    except ValueError as exc:
        message = str(exc)
        if message.endswith(": reports directory unreadable"):
            return None, _unavailable("reports_unreadable"), UNREAD
        return None, _status("golive_stages: " + (message if REPORT_ERROR.fullmatch(message) else "invalid report"),
                             diagnostic=True), UNREAD
    except OSError:
        return None, _status("golive_stages: bundled run-report schema unreadable", diagnostic=True), UNREAD
    finally:
        os.close(fd)

    since = since_values[0] if since_values else None
    if len(since_values) > 1 or (since is not None and since not in {r["run_id"] for r in reports}):
        return None, _status("unknown run"), UNKNOWN
    summary = golive_stages.summarize(reports, since)
    window = _status("Warning codes after " + since + "." if since is not None else "Warning codes from all eligible runs.")
    return summary["stages"], window + _table(summary["stages"]), None


# Plain words (AGE-3184): which steps the newest update proved, and why the others are not proven, in words. Stage
# numbers, proof states, run ids and warning codes stay in the old table under Technical details.
PURPOSE = "Which records steps the newest update proved work. This page only shows proof; it starts nothing."
OFF = ("Not set up", "Updates are not recorded on this console.")
UNREAD = ("We cannot tell", "We could not read the updates. This does not mean that nothing works.")
UNKNOWN = ("Update not found", "We could not find the update in this link. Open the page without it to see the newest.")
WHY = {"not proven": "The newest update did not prove it works.",
       "masked": "An earlier problem in the same update hid it.",
       "not reported": "No update has reported on it yet.",
       golive_stages.NO_RECEIPT: "Updates cannot prove this step yet.",
       golive_stages.HISTORICAL_OCR: "Only old page counts, so the newest update did not prove it."}
STYLE = """
.steps{list-style:none;padding:0;margin:.25rem 0}.steps li{padding:.45rem 0;border-bottom:1px solid var(--line)}
.steps span{display:block;color:var(--muted);font-size:.95rem}.tech{font-size:.9rem;color:var(--muted)}
"""


def _box(head, text, button=""):
    return '<section class="task"><h2>%s</h2><p>%s</p>%s</section>' % (esc(head), esc(text), button)


def _name(row):
    return NAMES.get(row.get("stage"), "Another step")


def _why(row):
    text = WHY.get(row.get("state"), "It is not proven.")
    after = row.get("runs_since_last_proof")
    if row.get("last_proven_run") and type(after) is int and after > 0:
        text += " Last proved %d update%s ago." % (after, "" if after == 1 else "s")
    return text


def _plain(rows, problem):
    """One task box (how many checkable steps the newest update proved), then the others, each in one sentence."""
    if rows is None:
        return _box(*problem)
    checked = [row for row in rows if row.get("state") != golive_stages.EXTERNAL]
    proven = [row for row in checked if row.get("state") == "proven"]
    others = [row for row in checked if row.get("state") != "proven"]
    outside = [row for row in rows if row.get("state") == golive_stages.EXTERNAL]
    if not checked:
        out = [_box("Nothing to check", "No step can be checked from updates.")]
    elif others:
        out = [_box("%d of %d proved" % (len(proven), len(checked)),
                    "The newest update proved %d of the %d steps it can check. The team looks at the rest."
                    % (len(proven), len(checked)), '<a class="task-primary" href="#unproven">See which are not proven</a>'),
               '<section id="unproven"><h2>Not proven</h2><ul class="steps">%s</ul></section>' % "".join(
                   "<li><strong>%s</strong><span>%s</span></li>" % (esc(_name(row)), esc(_why(row))) for row in others)]
    else:
        out = [_box("All proved", "The newest update proved every step it can check.")]
    for title, group in (("Proved", proven), ("Checked outside updates", outside)):
        if group:
            out.append('<details><summary>%s\u00a0·\u00a0%d</summary><ul class="steps">%s</ul></details>' % (
                title, len(group), "".join("<li>%s</li>" % esc(_name(row)) for row in group)))
    return "".join(out)


def serve(handler):
    path, _, query = handler.path.partition("?")
    if path not in PATHS:
        return False
    since = parse_qs(query, keep_blank_values=True).get("since", ())
    rows, tech, problem = _evidence(handler.options.get("run_report_path"), since)
    body = ('<h1>Go-live stages</h1><p class="purpose">%s</p>%s<p><a href="/golive">All go-live progress</a></p>'
            '<details class="tech"><summary>Technical details</summary>%s</details>'
            % (esc(PURPOSE), _plain(rows, problem), INTRO + tech))
    handler._send(200, console_layout.start("Go-live stages", page_style=STYLE, task=True) + body +
                  console_layout.run_details("<p>Proof is read when this page opens.</p>") + console_layout.END + "\n")
    return True
