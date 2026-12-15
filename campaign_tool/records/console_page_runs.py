"""GET /runs: the newest completed pipeline runs, their trigger and stage outcomes (DFCON17-02).

Read-only. Shows codes and counts from validated run reports, never paths, record ids or report text. A run
report is machine-valid evidence, not semantic acceptance of its outputs. Plain words first (AGE-3184): one line per
update with when, why it started, how it went and which steps had problems; run ids, stage codes and the full table sit
under Technical details."""
import urllib.parse
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from . import console_layout, console_runs_model as model
from .outcomes.reading import esc

PATHS = ("/runs",)
NAV = ("Run history", 10)
SHOWN = 30
ZONE = ZoneInfo("America/Los_Angeles")
HEADERS = ("Started (Pacific)", "Trigger", "State", "Duration", "Stages", "Error codes", "Run")
CHIP = ' style="display:inline-block;border:1px solid #888;border-radius:.5rem;padding:0 .4rem;margin:.1rem"'
UNAVAILABLE = {"reports_missing": "the reports directory does not exist", "reports_unreadable": "the reports directory cannot be read",
               "history_limit": "there are more than %d archived reports" % model.FILE_LIMIT}
PURPOSE = "Each time the system checked for new records and processed them. Open one to see what happened."
TRIGGER_WORDS = {"scheduled": "On schedule", "arrival": "New mail arrived", "manual": "Started by hand"}
STEP_WORDS = {"sync": "fetching mail and files", "delta": "finding what is new", "adoption": "adding new records",
              "portal": "checking records portals", "extract": "reading documents", "digest_gates": "checking summaries",
              "outputs": "updating lists and pages", "notify": "sending the summary"}
STYLE = """
.runs{padding-left:1.1rem}.runs li{margin:.55rem 0}.runs span{color:var(--muted)}.tech{font-size:.9rem;color:var(--muted)}
"""


def _duration(seconds):
    seconds = int(round(seconds))
    return "%dm %ds" % divmod(seconds, 60) if seconds >= 60 else "%ds" % seconds


def start_time(report):
    return datetime.strptime(report["started_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).astimezone(ZONE)


def when(moment):
    """A Pacific time as G reads it: "Nov 2, 9:59 AM"."""
    return "%s %d, %d:%02d %s" % (moment.strftime("%b"), moment.day, moment.hour % 12 or 12, moment.minute,
                                  "AM" if moment.hour < 12 else "PM")


def _trigger(report):
    return report.get("trigger") or (report["mode"] if report["mode"] in ("arrival", "manual") else "unknown")


def took(seconds):
    """A duration as G reads it: "40 sec", "3 min", "1 hr 5 min" (whole minutes from one minute on). The number and
    its unit never wrap apart (no-break space)."""
    seconds = int(round(seconds))
    if seconds < 60:
        return "%d\u00a0sec" % seconds
    hours, minutes = divmod(int(round(seconds / 60)), 60)
    return ("%d\u00a0hr %d\u00a0min" % (hours, minutes) if minutes else "%d\u00a0hr" % hours) if hours else "%d\u00a0min" % minutes


def step(name):
    return STEP_WORDS.get(name) or console_layout.words(name).lower()


def listed(items):
    return items[0] if len(items) == 1 else "%s and %s" % (", ".join(items[:-1]), items[-1])


def summary(report):
    """How the run went in one sentence: "Worked.", "Failed at fetching mail and files.", "Worked, with a warning in
    reading documents." A run marked failed with no failed step still reads "Failed."; a warning is never dropped, and a
    step skipped for any reason but an earlier failure is named, so the run never reads as having fully worked."""
    failed = [step(s["name"]) for s in report["stages"] if s["status"] == "fail"]
    warned = [step(s["name"]) for s in report["stages"] if s["status"] == "warn"]
    skipped = [step(s["name"]) for s in report["stages"]
               if s["status"] == "skipped" and s.get("error_code") != "UPSTREAM_FAILED"]
    state = report["overall_status"]
    if state == "fail":
        text = "Failed at %s." % listed(failed) if failed else "Failed."
        return text + (" Warning in %s." % listed(warned) if warned else "") + _skipped(skipped)
    if warned:
        text = "%s, with a warning in %s." % ("Worked" if state in ("ok", "warn") else "Finished", listed(warned))
        return text + _skipped(skipped)
    if skipped:
        return "%s, but %s %s skipped." % ("Worked" if state in ("ok", "warn") else "Finished", listed(skipped),
                                           "was" if len(skipped) == 1 else "were")
    return {"ok": "Worked.", "warn": "Worked, with warnings."}.get(state, "Finished.")


def _skipped(names):
    return " Skipped %s." % listed(names) if names else ""


def _url(report):
    return "/run?id=%s" % esc(urllib.parse.quote(report["run_id"]))


def _row(report):
    started = start_time(report)
    stages = report["stages"]
    chips = " ".join("<span%s>%s: %s</span>" % (CHIP, esc(s["name"]), esc(s["status"])) for s in stages)
    codes = "<br>".join("%s %s" % (esc(s["name"]), esc(s["error_code"])) for s in stages if s["error_code"])
    cells = (started.strftime("%Y-%m-%d %H:%M %Z"), _trigger(report), report["overall_status"], _duration(report["duration_seconds"]))
    link = '<a href="%s">Details</a>' % _url(report)
    return "<tr>%s</tr>" % "".join("<td>%s</td>" % c for c in (*map(esc, cells), chips, codes or "none", link))


def started_by(report):
    """Why the run started in words, or "" when the report does not say (a legacy scheduled run is not guessed)."""
    return TRIGGER_WORDS.get(_trigger(report), "")


SAME = "Same as above."


def _line(report, above=None):
    """One run. When it worked exactly like the run listed above it (and that was more than "Worked."), it reads
    "Same as above." instead of repeating the same long sentence row after row (live census 12-15: every row read
    "Worked, with a warning in adding new records, checking records portals and reading documents."). A run that
    failed or only finished always says so in full."""
    facts = [f for f in (started_by(report), "took\u00a0" + took(report["duration_seconds"])) if f]
    said = summary(report)
    if (above is not None and report["overall_status"] in ("ok", "warn") and said == summary(above)
            and said != "Worked."):
        said = SAME
    return '<li><a href="%s">%s</a> · <strong>%s</strong><br><span>%s</span></li>' % (
        _url(report), esc(when(start_time(report))), esc(said), esc(" · ".join(facts)))


def _alike(report, head):
    """True when this run went exactly like the run that starts its group: both worked (with or without the same
    warnings) and read the same sentence. A failed or only-finished run is never folded into another."""
    return (report["overall_status"] in ("ok", "warn") and head["overall_status"] in ("ok", "warn")
            and summary(report) == summary(head))


def _list(shown):
    """The listed runs, newest first. Two or more runs in a row that went like the run just above them fold into one
    line, "23 more updates went the same way, between Dec 14, 3:37 PM and Dec 15, 5:04 AM.", with each one (and its
    link) inside a closed box (live census 12-15: 29 of the 30 rows read "Same as above."). One such run alone keeps
    its own "Same as above." row. A failed run always has its own row."""
    items, i = [], 0
    while i < len(shown):
        head, j = shown[i], i + 1
        while j < len(shown) and _alike(shown[j], head):
            j += 1
        items.append(_line(head, shown[i - 1] if i else None))
        alike = shown[i + 1:j]
        if len(alike) == 1:
            items.append(_line(alike[0], head))
        elif alike:
            items.append('<li>%d more updates went the same way, between %s and %s.<details class="same"><summary>'
                         'See each one</summary><ul>%s</ul></details></li>' % (
                             len(alike), _kept(when(start_time(alike[-1]))), _kept(when(start_time(alike[0]))),
                             "".join(_line(r, head) for r in alike)))
        i = j
    return '<ul class="runs">%s</ul>' % "".join(items)


def _kept(moment):
    """A time whose AM/PM never wraps onto a line of its own."""
    return esc(moment).replace(" AM", "\u00a0AM").replace(" PM", "\u00a0PM")


def _task(newest):
    return ('<section class="task"><h2>Last update: %s</h2><p>%s</p><a class="task-primary" href="%s">See what happened'
            "</a></section>" % (esc(when(start_time(newest))), esc(summary(newest)), _url(newest)))


def _tech(rows):
    return '<details class="tech"><summary>Technical details</summary>%s</details>' % "".join(rows)


def render(history):
    body = ["<h1>Run history</h1>", '<p class="purpose">%s</p>' % esc(PURPOSE)]
    state = history["state"]
    if state == "not_configured":
        body.append('<p role="status">This console does not show the update history.</p>')
        body.append(_tech(["<p>Run history: not configured on this console.</p>"]))
    elif state != "ok":
        body.append('<p role="status" class="diag">The update history could not be read. This does not mean nothing ran.</p>')
        body.append(_tech(["<p>Run history: unavailable (%s): %s.</p>" % (
            esc(history["code"]), esc(UNAVAILABLE.get(history["code"], "it could not be read")))]))
    else:
        reports = history["reports"]
        older, skipped = max(0, len(reports) - SHOWN), history["skipped"]
        tech = []
        if reports:
            body.append(_task(reports[0]))
            body.append(_list(reports[:SHOWN]))
            rows = "".join(_row(r) for r in reports[:SHOWN])
            tech.append('<div class="scroll" role="region" tabindex="0" aria-label="Run history"><table style="min-width:60rem">'
                        "<caption>Newest %d completed runs</caption><thead><tr>%s</tr></thead><tbody>%s</tbody></table></div>" % (
                            SHOWN, "".join('<th scope="col">%s</th>' % esc(h) for h in HEADERS), rows))
        elif not skipped:
            body.append("<p>No finished updates yet.</p>")
        notes = ([("%d older update%s not listed." % (older, "" if older == 1 else "s"))] if older else []) + (
            ["%d report%s could not be used and %s not shown." % (skipped, "" if skipped == 1 else "s",
                                                                  "is" if skipped == 1 else "are")] if skipped else [])
        if notes:
            body.append("<p>%s</p>" % esc(" ".join(notes)))
        tech.append('<p role="status">Older valid runs not listed: %d. Reports not shown: %d (invalid or finished in the future).</p>' % (
            older, skipped))
        body.append(_tech(tech))
    return (console_layout.start("Run history", NAV[0], page_style=STYLE, task=True) + "\n".join(body) + "\n" +
            console_layout.run_details("") + console_layout.END + "\n")


def serve(handler):
    if handler.path != "/runs":  # a query is not part of this page
        return False
    handler._send(200, render(model.load_history(handler.options.get("run_report_path"))))
    return True
